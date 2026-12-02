from __future__ import annotations

from datetime import timedelta
from logging import getLogger
from typing import Literal, Optional
from uuid import UUID

from placeframe_core.reconstruction_manifest import MANIFEST_VERSION, Manifest
from placeframe_core.reconstruction_metrics import ReconstructionMetrics
from placeframe_core.reconstruction_options import ReconstructionOptions
from datamodels.public_tables import Reconstruction, ReconstructionPhase, ReconstructionStatus
from litestar import Request, Response, Router, get, post
from litestar.datastructures import State
from litestar.di import Provide
from litestar.exceptions import HTTPException, NotFoundException
from litestar.openapi.datastructures import ResponseSpec
from litestar.status_codes import HTTP_409_CONFLICT
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

from ..database import SessionLocal, get_session
from ..settings import get_settings

logger = getLogger("lease-server")

MAX_ERROR_ATTEMPTS = 5
TERMINAL_STATUSES = (ReconstructionStatus.SUCCEEDED, ReconstructionStatus.FAILED)
NON_WORKING_STATUSES = (ReconstructionStatus.QUEUED, ReconstructionStatus.PAUSED, *TERMINAL_STATUSES)
RefusalReason = Literal["superseded", "paused"]
# The statuses in_flight excludes, the same set the stale-lease reaper filters on
NON_ACTIVE_STATUSES = (*TERMINAL_STATUSES, ReconstructionStatus.QUEUED, ReconstructionStatus.PAUSED)


class LeaseRefusal(BaseModel):
    reason: RefusalReason


class LeaseRefusalException(HTTPException):
    status_code = HTTP_409_CONFLICT

    def __init__(self, reason: RefusalReason) -> None:
        super().__init__(detail=f"Lease refused: the row is {reason}")
        self.reason = reason


class Lease(BaseModel):
    reconstruction_id: UUID
    capture_session_id: UUID
    options: ReconstructionOptions
    lease_attempt: int
    phase: Optional[ReconstructionPhase] = None
    progress_current: Optional[int] = None
    progress_total: Optional[int] = None


class LeaseResponse(BaseModel):
    lease: Lease | None


class ProgressUpdate(BaseModel):
    phase: ReconstructionPhase
    progress_current: Optional[int] = None
    progress_total: Optional[int] = None
    progress_attempt: Optional[int] = None
    error: Optional[str] = None
    lease_attempt: int


class FailLeaseRequest(BaseModel):
    error: str
    metrics: Optional[ReconstructionMetrics] = None


class ErrorRequest(BaseModel):
    error: str


class PreemptRequest(BaseModel):
    lease_attempt: int


class QueueState(BaseModel):
    queued: int
    in_flight: int
    paused: int


REFUSAL_RESPONSE = ResponseSpec(
    data_container=LeaseRefusal,
    generate_examples=False,
    description=(
        "The write was refused and changed nothing: reason `paused` means an operator paused the job, "
        "reason `superseded` means the row is terminal or owned by a different lease attempt. "
        "The worker abandons the job and leaves all artifacts untouched."
    ),
)


@post("/request")
async def request_lease(session: AsyncSession) -> LeaseResponse:
    # Reap leases whose heartbeat lapsed the timeout, in a separate transaction
    settings = get_settings()
    stale_filter = (
        ~Reconstruction.status.in_(NON_WORKING_STATUSES),
        Reconstruction.lease_heartbeat_at < func.now() - timedelta(seconds=settings.lease_timeout_s),
    )
    async with SessionLocal() as reaper_session, reaper_session.begin():
        # Fail stale rows at the error cap
        await reaper_session.execute(
            update(Reconstruction)
            .where(*stale_filter, Reconstruction.error_count >= MAX_ERROR_ATTEMPTS)
            .values(
                status=ReconstructionStatus.FAILED,
                error=func.coalesce(Reconstruction.error, "lease timed out"),
                progress_current=None,
                progress_total=None,
                progress_attempt=None,
            )
        )

        # Requeue stale rows below the cap and count one error each
        await reaper_session.execute(
            update(Reconstruction)
            .where(*stale_filter, Reconstruction.error_count < MAX_ERROR_ATTEMPTS)
            .values(
                status=ReconstructionStatus.QUEUED,
                error_count=Reconstruction.error_count + 1,
                error="lease timed out",
                progress_current=None,
                progress_total=None,
                progress_attempt=None,
            )
        )

    # Find the oldest queued row, skipping rows another worker is already claiming
    result = await session.execute(
        select(Reconstruction)
        .where(Reconstruction.status == ReconstructionStatus.QUEUED)
        .order_by(Reconstruction.created_at)
        .with_for_update(skip_locked=True)
        .limit(1)
    )
    row = result.scalar_one_or_none()

    # Answer with no lease when the queue is empty
    if not row:
        return LeaseResponse(lease=None)

    # Read the options from the row's manifest
    manifest = Manifest.model_validate(row.manifest)

    # Mark the row working under the next attempt, with a fresh heartbeat
    claim = await session.execute(
        update(Reconstruction)
        .where(Reconstruction.id == row.id)
        .values(
            status=ReconstructionStatus.WORKING,
            lease_attempt=Reconstruction.lease_attempt + 1,
            lease_heartbeat_at=func.now(),
        )
        .returning(Reconstruction.lease_attempt)
    )
    await session.commit()

    # Return the lease with the granted attempt, the options, and the remembered display state
    assert row.capture_session_id is not None
    return LeaseResponse(
        lease=Lease(
            reconstruction_id=row.id,
            capture_session_id=row.capture_session_id,
            options=manifest.options,
            lease_attempt=claim.scalar_one(),
            phase=row.phase,
            progress_current=row.progress_current,
            progress_total=row.progress_total,
        ),
    )


@post("/{id:uuid}/progress", raises=[LeaseRefusalException, NotFoundException], responses={409: REFUSAL_RESPONSE})
async def update_progress(session: AsyncSession, id: UUID, data: ProgressUpdate) -> None:
    # Refuse the write unless the row is working under the echoed lease attempt
    await _fenced_row(session, id, data.lease_attempt)

    # Record the worker's report and refresh the heartbeat
    await session.execute(
        update(Reconstruction)
        .where(
            Reconstruction.id == id,
            Reconstruction.lease_attempt == data.lease_attempt,
            ~Reconstruction.status.in_(NON_WORKING_STATUSES),
        )
        .values(
            status=ReconstructionStatus.WORKING,
            phase=data.phase,
            progress_current=data.progress_current,
            progress_total=data.progress_total,
            progress_attempt=data.progress_attempt,
            error=data.error,
            lease_heartbeat_at=func.now(),
        )
    )
    await session.commit()


@post("/{id:uuid}/succeed", raises=[LeaseRefusalException, NotFoundException], responses={409: REFUSAL_RESPONSE})
async def succeed_lease(session: AsyncSession, id: UUID, data: ReconstructionMetrics, lease_attempt: int) -> None:
    # Refuse the write unless the row is working under the echoed lease attempt
    row = await _fenced_row(session, id, lease_attempt)

    # Mark the row succeeded and clear its worker-reported state
    row.status = ReconstructionStatus.SUCCEEDED
    row.phase = None
    row.error = None
    row.progress_current = None
    row.progress_total = None
    row.progress_attempt = None

    # Record the reported metrics in the row's manifest
    existing = Manifest.model_validate(row.manifest)
    merged = Manifest(options=existing.options, metrics=data)
    row.manifest = merged.model_dump(mode="json")
    row.manifest_version = MANIFEST_VERSION
    await session.flush()
    await session.commit()


@post("/{id:uuid}/fail", raises=[LeaseRefusalException, NotFoundException], responses={409: REFUSAL_RESPONSE})
async def fail_lease(session: AsyncSession, id: UUID, data: FailLeaseRequest, lease_attempt: int) -> None:
    # Refuse the write unless the row is working under the echoed lease attempt
    row = await _fenced_row(session, id, lease_attempt)

    # Mark the row failed with the reported error and clear its display state
    row.status = ReconstructionStatus.FAILED
    row.phase = None
    row.error = data.error
    row.progress_current = None
    row.progress_total = None
    row.progress_attempt = None

    # Record any reported metrics in the row's manifest
    if data.metrics is not None:
        existing = Manifest.model_validate(row.manifest)
        merged = Manifest(options=existing.options, metrics=data.metrics)
        row.manifest = merged.model_dump(mode="json")
        row.manifest_version = MANIFEST_VERSION
    await session.flush()
    await session.commit()


@post("/{id:uuid}/error", raises=[LeaseRefusalException, NotFoundException], responses={409: REFUSAL_RESPONSE})
async def error_lease(session: AsyncSession, id: UUID, data: ErrorRequest, lease_attempt: int) -> None:
    # Refuse the write unless the row is working under the echoed lease attempt
    row = await _fenced_row(session, id, lease_attempt)

    # Record the reported error on the row
    row.error = data.error

    # Fail the row and clear its display state at the error cap
    if row.error_count >= MAX_ERROR_ATTEMPTS:
        row.status = ReconstructionStatus.FAILED
        row.phase = None
        row.progress_current = None
        row.progress_total = None
        row.progress_attempt = None

    # Requeue the row and count one error below the cap
    if row.error_count < MAX_ERROR_ATTEMPTS:
        row.status = ReconstructionStatus.QUEUED
        row.error_count = row.error_count + 1
    await session.flush()
    await session.commit()


@post("/{id:uuid}/preempt", raises=[LeaseRefusalException, NotFoundException], responses={409: REFUSAL_RESPONSE})
async def preempt_lease(session: AsyncSession, id: UUID, data: PreemptRequest) -> None:
    # Refuse the write unless the row is working under the echoed lease attempt
    row = await _fenced_row(session, id, data.lease_attempt)

    # Put the row back in the queue and clear its error
    row.status = ReconstructionStatus.QUEUED
    row.error = None
    await session.flush()
    await session.commit()


@get("")
async def get_queue_state(session: AsyncSession) -> QueueState:
    queued = (
        await session.execute(
            select(func.count()).select_from(Reconstruction).where(Reconstruction.status == ReconstructionStatus.QUEUED)
        )
    ).scalar_one()
    in_flight = (
        await session.execute(
            select(func.count()).select_from(Reconstruction).where(~Reconstruction.status.in_(NON_ACTIVE_STATUSES))
        )
    ).scalar_one()
    paused = (
        await session.execute(
            select(func.count()).select_from(Reconstruction).where(Reconstruction.status == ReconstructionStatus.PAUSED)
        )
    ).scalar_one()
    return QueueState(queued=queued, in_flight=in_flight, paused=paused)


async def _fenced_row(session: AsyncSession, id: UUID, echoed_attempt: int) -> Reconstruction:
    # Load the row and answer 404 when it is missing
    row = await session.get(Reconstruction, id)
    if row is None:
        raise NotFoundException("Reconstruction not found")

    # Refuse the write as paused while an operator holds the row
    if row.status == ReconstructionStatus.PAUSED:
        raise LeaseRefusalException("paused")

    # Refuse the write as superseded when the row is terminal, owned by a different attempt, or queued
    if row.status in TERMINAL_STATUSES:
        raise LeaseRefusalException("superseded")
    if echoed_attempt != row.lease_attempt:
        raise LeaseRefusalException("superseded")
    if row.status == ReconstructionStatus.QUEUED:
        raise LeaseRefusalException("superseded")
    return row


def render_lease_refusal(
    request: Request[None, None, State], exception: LeaseRefusalException
) -> Response[dict[str, str]]:
    logger.info("Lease refusal on %s %s: reason=%s", request.method, request.url.path, exception.reason)
    return Response(content={"reason": exception.reason}, status_code=HTTP_409_CONFLICT)


router = Router(
    path="/leases",
    tags=["Leases"],
    dependencies={"session": Provide(get_session)},
    route_handlers=[request_lease, update_progress, succeed_lease, fail_lease, error_lease, preempt_lease],
    exception_handlers={LeaseRefusalException: render_lease_refusal},
)

queue_state_router = Router(
    path="/queue-state",
    tags=["QueueState"],
    dependencies={"session": Provide(get_session)},
    route_handlers=[get_queue_state],
)
