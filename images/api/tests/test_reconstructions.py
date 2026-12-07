from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from io import BytesIO
from types import TracebackType
from typing import Optional, Self
from uuid import UUID, uuid4

import pytest
import tarfile
from datamodels.public_tables import LocalizationMap, Reconstruction, ReconstructionStatus
from httpx import ConnectError
from litestar.exceptions import HTTPException, NotFoundException
from litestar.handlers import HTTPRouteHandler
from placeframe_lease_server_client import ApiException, Configuration
from sqlalchemy.sql import Select
from src.routers import reconstructions
from src.routers.reconstructions import (
    ReconstructionDeleteRefusedException,
    delete_reconstruction,
    get_reconstruction,
    iter_reconstruction_tar,
    pause_reconstruction,
    resume_reconstruction,
)

RECONSTRUCTION_ID = uuid4()
WORKING_STATUS = ReconstructionStatus.WORKING
QUEUE_POSITION = 3
QUEUE_DEPTH = 7


async def unschedulable() -> bool:
    return False


class StubSession:
    def __init__(self, row: StubRow | None, localization_map_id: UUID | None = None) -> None:
        self._row = row
        self._localization_map_id = localization_map_id
        self.deleted_rows: list[StubRow] = []

    async def execute(self, statement: ExecutionStatement) -> StubResult:
        return StubResult(self._row, self._localization_map_id)

    async def get(self, _model: type[Reconstruction], _id: UUID) -> StubRow | None:
        return self._row

    async def delete(self, row: StubRow) -> None:
        self.deleted_rows.append(row)

    async def flush(self) -> None:
        return None


ExecutionStatement = Select[tuple[Reconstruction, Optional[int], Optional[int]]] | Select[tuple[LocalizationMap]]


class StubResult:
    def __init__(self, row: StubRow | None, localization_map_id: UUID | None) -> None:
        self._row = row
        self._localization_map_id = localization_map_id

    def one(self) -> tuple[StubRow, int, int]:
        assert self._row is not None
        return self._row, QUEUE_POSITION, QUEUE_DEPTH

    def first(self) -> tuple[StubRow, int, int] | None:
        if self._row is None:
            return None
        return self._row, QUEUE_POSITION, QUEUE_DEPTH

    def scalar_one_or_none(self) -> UUID | None:
        return self._localization_map_id


class StubRow:
    def __init__(
        self,
        status: ReconstructionStatus,
        error_count: int = 0,
        error: str | None = None,
        lease_attempt: int = 4,
    ) -> None:
        self.tenant_id = uuid4()
        self.id = RECONSTRUCTION_ID
        self.capture_session_id = uuid4()
        self.created_at = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
        self.updated_at = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
        self.status = status
        self.error_count = error_count
        self.error = error
        self.phase = None
        self.lease_attempt = lease_attempt
        self.lease_heartbeat_at = datetime(2026, 11, 24, 12, 0, tzinfo=UTC)
        self.progress_current = 11
        self.progress_total = 22
        self.progress_attempt = 33
        self.manifest: dict[str, dict[str, JsonValue]] = {"options": {}, "metrics": {}}
        self.manifest_version = 0


class FakeLeaseServer:
    def __init__(self, outcome: Exception | None = None) -> None:
        self.submitted: list[tuple[str, UUID]] = []
        self.outcome = outcome

    async def pause_reconstruction(self, id: UUID) -> None:
        self._submit("pause", id)

    async def resume_reconstruction(self, id: UUID) -> None:
        self._submit("resume", id)

    def _submit(self, verb: str, id: UUID) -> None:
        self.submitted.append((verb, id))
        if self.outcome is not None:
            raise self.outcome


class StubApiClient:
    def __init__(self, _configuration: Configuration) -> None:
        pass

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self, exc_type: type[BaseException] | None, exc: BaseException | None, traceback: TracebackType | None
    ) -> None:
        return None


class StubS3Client:
    def __init__(self, keys: list[str]) -> None:
        self._keys = keys
        self.deleted_batches: list[list[str]] = []

    def get_paginator(self, _operation: str) -> StubPaginator:
        return StubPaginator([{"Contents": [{"Key": key} for key in self._keys]}])

    def delete_objects(self, **_kwargs: JsonValue) -> S3Page:
        delete_request = _kwargs["Delete"]
        self.deleted_batches.append([obj["Key"] for obj in delete_request["Objects"]])
        return {"Errors": []}


class StubPaginator:
    def __init__(self, pages: list[S3Page]) -> None:
        self._pages = pages

    def paginate(self, **_kwargs: JsonValue) -> Iterator[S3Page]:
        return iter(self._pages)


S3Page = dict[str, list[dict[str, str]]]

JsonValue = str | int | float | bool | list["JsonValue"] | dict[str, "JsonValue"] | None


class StubExportS3Client:
    def __init__(self, keys: list[tuple[str, int]]) -> None:
        self._keys = keys

    def get_paginator(self, _operation: str) -> StubPaginator:
        return StubPaginator([{"Contents": [{"Key": key, "Size": size} for key, size in self._keys]}])

    def get_object(self, **_kwargs: object) -> dict[str, StubBody]:
        return {"Body": StubBody(b"payload")}


class StubBody:
    def __init__(self, payload: bytes) -> None:
        self._payload = payload

    def iter_chunks(self, chunk_size: int) -> Iterator[bytes]:
        yield self._payload


def install_fake_lease_server(monkeypatch: pytest.MonkeyPatch, api: FakeLeaseServer) -> None:
    monkeypatch.setattr(reconstructions, "ApiClient", StubApiClient)
    monkeypatch.setattr(reconstructions, "DefaultApi", lambda _api_client: api)


@pytest.mark.asyncio
async def test_pause_submits_the_transition_and_answers_the_read_row(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLeaseServer()
    install_fake_lease_server(monkeypatch, fake)
    row = StubRow(ReconstructionStatus.PAUSED, error_count=2, error="earlier failure")
    session = StubSession(row=row)

    response = await pause_reconstruction.fn(session=session, id=RECONSTRUCTION_ID)

    assert fake.submitted == [("pause", RECONSTRUCTION_ID)]
    assert response.id == RECONSTRUCTION_ID
    assert response.status == ReconstructionStatus.PAUSED
    assert response.error_count == 2
    assert response.error == "earlier failure"
    assert response.queue_position == QUEUE_POSITION
    assert response.queue_depth == QUEUE_DEPTH
    assert response.scheduler_blocked is None


@pytest.mark.asyncio
async def test_resume_submits_the_transition_and_answers_the_read_row(monkeypatch: pytest.MonkeyPatch) -> None:
    fake = FakeLeaseServer()
    install_fake_lease_server(monkeypatch, fake)
    row = StubRow(ReconstructionStatus.QUEUED, error_count=0, error=None, lease_attempt=9)
    session = StubSession(row=row)

    response = await resume_reconstruction.fn(session=session, id=RECONSTRUCTION_ID)

    assert fake.submitted == [("resume", RECONSTRUCTION_ID)]
    assert response.id == RECONSTRUCTION_ID
    assert response.status == ReconstructionStatus.QUEUED
    assert response.lease_attempt == 9
    assert response.queue_position == QUEUE_POSITION
    assert response.queue_depth == QUEUE_DEPTH
    assert response.scheduler_blocked is False


@pytest.mark.asyncio
async def test_a_queued_row_reports_scheduler_blocked_when_pinned_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reconstructions, "reconstruction_schedulable", unschedulable)
    row = StubRow(ReconstructionStatus.QUEUED)
    session = StubSession(row=row)

    response = await get_reconstruction.fn(session=session, id=RECONSTRUCTION_ID)

    assert response.scheduler_blocked is True


@pytest.mark.asyncio
async def test_a_working_row_never_reports_scheduler_blocked(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(reconstructions, "reconstruction_schedulable", unschedulable)
    row = StubRow(ReconstructionStatus.WORKING)
    session = StubSession(row=row)

    response = await get_reconstruction.fn(session=session, id=RECONSTRUCTION_ID)

    assert response.scheduler_blocked is None


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", [pause_reconstruction, resume_reconstruction])
async def test_missing_row_is_not_found(handler: HTTPRouteHandler, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_lease_server(monkeypatch, FakeLeaseServer(outcome=ApiException(status=404)))
    session = StubSession(row=None)

    with pytest.raises(NotFoundException):
        await handler.fn(session=session, id=RECONSTRUCTION_ID)


@pytest.mark.asyncio
async def test_pause_carries_the_refusal_detail_from_the_lease_server_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refusal = f"Reconstruction with id {RECONSTRUCTION_ID} is in state succeeded and cannot be paused"
    outcome = ApiException(status=409, body=f'{{"detail": "{refusal}"}}')
    install_fake_lease_server(monkeypatch, FakeLeaseServer(outcome=outcome))
    session = StubSession(row=StubRow(ReconstructionStatus.SUCCEEDED))

    with pytest.raises(HTTPException) as raised:
        await pause_reconstruction.fn(session=session, id=RECONSTRUCTION_ID)

    assert raised.value.status_code == 409
    assert raised.value.detail == refusal


@pytest.mark.asyncio
async def test_resume_carries_the_refusal_detail_from_the_lease_server_409(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    refusal = (
        f"Reconstruction with id {RECONSTRUCTION_ID} is in state succeeded and cannot be resumed. "
        "A finished job is not resumed, so build a new row"
    )
    outcome = ApiException(status=409, body=f'{{"detail": "{refusal}"}}')
    install_fake_lease_server(monkeypatch, FakeLeaseServer(outcome=outcome))
    session = StubSession(row=StubRow(ReconstructionStatus.SUCCEEDED))

    with pytest.raises(HTTPException) as raised:
        await resume_reconstruction.fn(session=session, id=RECONSTRUCTION_ID)

    assert raised.value.status_code == 409
    assert raised.value.detail == refusal


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("handler", "generic_detail"),
    [
        (pause_reconstruction, f"Reconstruction with id {RECONSTRUCTION_ID} cannot be paused"),
        (resume_reconstruction, f"Reconstruction with id {RECONSTRUCTION_ID} cannot be resumed"),
    ],
)
async def test_an_unparseable_refusal_body_falls_back_to_the_generic_detail(
    handler: HTTPRouteHandler, generic_detail: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    install_fake_lease_server(monkeypatch, FakeLeaseServer(outcome=ApiException(status=409, body="not json")))
    session = StubSession(row=StubRow(WORKING_STATUS))

    with pytest.raises(HTTPException) as raised:
        await handler.fn(session=session, id=RECONSTRUCTION_ID)

    assert raised.value.status_code == 409
    assert raised.value.detail == generic_detail


@pytest.mark.asyncio
@pytest.mark.parametrize("handler", [pause_reconstruction, resume_reconstruction])
async def test_a_transport_failure_answers_503(handler: HTTPRouteHandler, monkeypatch: pytest.MonkeyPatch) -> None:
    install_fake_lease_server(monkeypatch, FakeLeaseServer(outcome=ConnectError("lease-server unreachable")))
    session = StubSession(row=StubRow(WORKING_STATUS))

    with pytest.raises(HTTPException) as raised:
        await handler.fn(session=session, id=RECONSTRUCTION_ID)

    assert raised.value.status_code == 503
    assert raised.value.detail == "Lifecycle arbiter unreachable"


def test_router_carries_pause_and_resume_and_no_retry() -> None:
    paths = {route.path for route in reconstructions.router.routes}

    assert "/reconstructions/{id:uuid}/pause" in paths
    assert "/reconstructions/{id:uuid}/resume" in paths
    assert "/reconstructions/{id:uuid}/retry" not in paths


@pytest.mark.asyncio
async def test_delete_on_a_missing_row_is_not_found() -> None:
    session = StubSession(row=None)

    with pytest.raises(NotFoundException):
        await delete_reconstruction.fn(session=session, id=RECONSTRUCTION_ID)


@pytest.mark.asyncio
async def test_delete_with_a_localization_map_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    row = StubRow(WORKING_STATUS)
    session = StubSession(row=row, localization_map_id=uuid4())
    stub_client = StubS3Client([])
    monkeypatch.setattr(reconstructions, "s3_client", stub_client)

    with pytest.raises(ReconstructionDeleteRefusedException) as raised:
        await delete_reconstruction.fn(session=session, id=RECONSTRUCTION_ID)

    assert raised.value.status_code == 409
    assert session.deleted_rows == []
    assert stub_client.deleted_batches == []


@pytest.mark.asyncio
async def test_delete_removes_the_artifact_prefix_and_the_row(monkeypatch: pytest.MonkeyPatch) -> None:
    row = StubRow(WORKING_STATUS)
    session = StubSession(row=row)
    keys = [f"{RECONSTRUCTION_ID}/features.h5", f"{RECONSTRUCTION_ID}/shards/features/00000/keypoints.h5"]
    stub_client = StubS3Client(keys)
    monkeypatch.setattr(reconstructions, "s3_client", stub_client)

    await delete_reconstruction.fn(session=session, id=RECONSTRUCTION_ID)

    assert stub_client.deleted_batches == [keys]
    assert session.deleted_rows == [row]


def test_tar_export_skips_shards_and_the_database_artifact(monkeypatch: pytest.MonkeyPatch) -> None:
    prefix = f"{RECONSTRUCTION_ID}/"
    keys = [
        (f"{prefix}global_descriptors.h5", 7),
        (f"{prefix}features.h5", 7),
        (f"{prefix}database.db", 7),
        (f"{prefix}pairs.txt", 7),
        (f"{prefix}shards/features/00000/marker.json", 7),
        (f"{prefix}shards/training/opq.marker.json", 7),
    ]
    monkeypatch.setattr(reconstructions, "s3_client", StubExportS3Client(keys))

    stream = BytesIO(b"".join(iter_reconstruction_tar(RECONSTRUCTION_ID, b"{}")))
    with tarfile.open(fileobj=stream) as tar:
        names = tar.getnames()

    assert names == ["metadata.json", "global_descriptors.h5", "features.h5", "pairs.txt"]
