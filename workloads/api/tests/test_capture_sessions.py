from __future__ import annotations

from uuid import UUID, uuid4

import pytest
from datamodels.public_tables import CaptureSession
from litestar.exceptions import NotFoundException
from sqlalchemy.sql import Select
from src.routers import capture_sessions
from src.routers.capture_sessions import CaptureDeleteRefusedException, delete_capture_session

CAPTURE_ID = uuid4()
RECONSTRUCTION_ID = uuid4()


class StubSession:
    def __init__(self, row: StubRow | None, reconstruction_id: UUID | None, events: list[tuple[str, ...]]) -> None:
        self._row = row
        self._reconstruction_id = reconstruction_id
        self._events = events

    async def execute(self, _statement: Select[tuple[UUID]]) -> StubResult:
        return StubResult(self._reconstruction_id)

    async def get(self, _model: type[CaptureSession], _id: UUID) -> StubRow | None:
        return self._row

    async def delete(self, row: StubRow) -> None:
        self._events.append(("delete_row", str(row.id)))

    async def flush(self) -> None:
        return None


class StubResult:
    def __init__(self, reconstruction_id: UUID | None) -> None:
        self._reconstruction_id = reconstruction_id

    def first(self) -> tuple[UUID] | None:
        return (self._reconstruction_id,) if self._reconstruction_id is not None else None


class StubRow:
    def __init__(self) -> None:
        self.id = CAPTURE_ID


class StubStorage:
    def __init__(self, events: list[tuple[str, ...]]) -> None:
        self._events = events

    def delete_prefix(self, bucket: str, key: str) -> None:
        self._events.append(("delete_prefix", bucket, key))


@pytest.mark.asyncio
async def test_delete_on_a_missing_row_is_not_found() -> None:
    events: list[tuple[str, ...]] = []
    session = StubSession(row=None, reconstruction_id=None, events=events)

    with pytest.raises(NotFoundException):
        await delete_capture_session.fn(session=session, id=CAPTURE_ID)


@pytest.mark.asyncio
async def test_delete_with_a_reconstruction_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, ...]] = []
    storage = StubStorage(events)
    session = StubSession(row=StubRow(), reconstruction_id=RECONSTRUCTION_ID, events=events)
    monkeypatch.setattr(capture_sessions, "get_storage", lambda: storage)

    with pytest.raises(CaptureDeleteRefusedException) as raised:
        await delete_capture_session.fn(session=session, id=CAPTURE_ID)

    assert raised.value.status_code == 409
    assert events == []


@pytest.mark.asyncio
async def test_delete_removes_the_tar_before_the_row(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, ...]] = []
    storage = StubStorage(events)
    session = StubSession(row=StubRow(), reconstruction_id=None, events=events)
    monkeypatch.setattr(capture_sessions, "get_storage", lambda: storage)

    await delete_capture_session.fn(session=session, id=CAPTURE_ID)

    assert events == [
        ("delete_prefix", capture_sessions.settings.captures_bucket, f"{CAPTURE_ID}.tar"),
        ("delete_row", str(CAPTURE_ID)),
    ]
