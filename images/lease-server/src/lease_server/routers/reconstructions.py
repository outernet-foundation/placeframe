from __future__ import annotations

from uuid import UUID

from datamodels.public_tables import Reconstruction, ReconstructionStatus
from litestar import Router, post
from litestar.di import Provide
from litestar.exceptions import HTTPException, NotFoundException
from litestar.status_codes import HTTP_409_CONFLICT
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_session
from .leases import TERMINAL_STATUSES

RESUME_ENTRY_STATUSES = (ReconstructionStatus.QUEUED, ReconstructionStatus.PAUSED, ReconstructionStatus.FAILED)


@post("/{id:uuid}/pause")
async def pause_reconstruction(session: AsyncSession, id: UUID) -> None:
    row = await session.get(Reconstruction, id)

    if not row:
        raise NotFoundException(f"Reconstruction with id {id} not found")

    if row.status in TERMINAL_STATUSES:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT,
            detail=f"Reconstruction with id {id} is in state {row.status.value} and cannot be paused",
        )

    # Pause the row by moving only the status
    row.status = ReconstructionStatus.PAUSED

    await session.flush()
    await session.commit()


@post("/{id:uuid}/resume")
async def resume_reconstruction(session: AsyncSession, id: UUID) -> None:
    row = await session.get(Reconstruction, id)

    if not row:
        raise NotFoundException(f"Reconstruction with id {id} not found")

    if row.status == ReconstructionStatus.SUCCEEDED:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT,
            detail=(
                f"Reconstruction with id {id} is in state {row.status.value} and cannot be resumed. "
                "A finished job is not resumed, so build a new row"
            ),
        )

    if row.status not in RESUME_ENTRY_STATUSES:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT,
            detail=f"Reconstruction with id {id} is in state {row.status.value} and cannot be resumed",
        )

    if row.status != ReconstructionStatus.QUEUED:
        # Reset the error budget but never the lease attempt or the display state
        row.status = ReconstructionStatus.QUEUED
        row.error_count = 0
        row.error = None
    await session.flush()
    await session.commit()


reconstructions_router = Router(
    path="/reconstructions",
    tags=["Reconstructions"],
    dependencies={"session": Provide(get_session)},
    route_handlers=[pause_reconstruction, resume_reconstruction],
)
