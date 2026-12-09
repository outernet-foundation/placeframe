from __future__ import annotations

import io
import json
import tarfile
from collections.abc import Iterator
from datetime import UTC, datetime
from uuid import UUID, uuid4

import pytest
from datamodels.public_dtos import CaptureSessionRead
from datamodels.public_tables import CaptureSession, DeviceType
from litestar.datastructures import UploadFile
from litestar.exceptions import HTTPException, NotFoundException
from sqlalchemy.sql import Select
from src.routers import capture_sessions
from src.routers.capture_sessions import (
    CaptureDeleteRefusedException,
    CaptureSessionUploadRequest,
    create_capture_session,
    delete_capture_session,
)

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


class StubPaginator:
    def __init__(self, keys: list[str]) -> None:
        self._keys = keys

    def paginate(self, **_kwargs: object) -> Iterator[dict[str, list[dict[str, str]]]]:
        yield {"Contents": [{"Key": key} for key in self._keys]}


class StubS3Client:
    def __init__(self, events: list[tuple[str, ...]], keys: list[str] | None = None) -> None:
        self._events = events
        self._keys = keys if keys is not None else []

    def get_paginator(self, _operation: str) -> StubPaginator:
        return StubPaginator(self._keys)

    def delete_objects(self, **kwargs: object) -> dict[str, list[dict[str, str]]]:
        delete_request = kwargs["Delete"]
        objects = delete_request["Objects"]
        self._events.append(("delete_prefix", kwargs["Bucket"], objects[0]["Key"]))
        return {"Errors": []}

    def upload_fileobj(self, **kwargs: object) -> None:
        self._events.append(("upload_fileobj", kwargs["Bucket"], kwargs["Key"]))

    def head_object(self, **_kwargs: object) -> dict[str, int]:
        return {"ContentLength": 1024}


@pytest.mark.asyncio
async def test_delete_on_a_missing_row_is_not_found() -> None:
    events: list[tuple[str, ...]] = []
    session = StubSession(row=None, reconstruction_id=None, events=events)

    with pytest.raises(NotFoundException):
        await delete_capture_session.fn(session=session, id=CAPTURE_ID)


@pytest.mark.asyncio
async def test_delete_with_a_reconstruction_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, ...]] = []
    session = StubSession(row=StubRow(), reconstruction_id=RECONSTRUCTION_ID, events=events)
    monkeypatch.setattr(capture_sessions, "s3_client", StubS3Client(events, keys=[f"{CAPTURE_ID}.tar"]))

    with pytest.raises(CaptureDeleteRefusedException) as raised:
        await delete_capture_session.fn(session=session, id=CAPTURE_ID)

    assert raised.value.status_code == 409
    assert events == []


@pytest.mark.asyncio
async def test_delete_removes_the_tar_before_the_row(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[tuple[str, ...]] = []
    session = StubSession(row=StubRow(), reconstruction_id=None, events=events)
    monkeypatch.setattr(capture_sessions, "s3_client", StubS3Client(events, keys=[f"{CAPTURE_ID}.tar"]))

    await delete_capture_session.fn(session=session, id=CAPTURE_ID)

    assert events == [
        ("delete_prefix", capture_sessions.settings.captures_bucket, f"{CAPTURE_ID}.tar"),
        ("delete_row", str(CAPTURE_ID)),
    ]


class StubEmptyResult:
    def scalar_one_or_none(self) -> None:
        return None


class StubWriteSession:
    def __init__(self) -> None:
        self.added: list[CaptureSession] = []

    def add(self, row: CaptureSession) -> None:
        self.added.append(row)

    async def execute(self, _statement: Select[tuple[CaptureSession]]) -> StubEmptyResult:
        return StubEmptyResult()

    async def flush(self) -> None:
        return None

    async def refresh(self, row: CaptureSession) -> None:
        now = datetime.now(UTC)
        row.created_at = now
        row.updated_at = now
        row.recorded_at = now


def _manifest(capture_interval_seconds: float | None) -> bytes:
    payload: dict[str, object] = {"axis_convention": "OPENCV", "rigs": []}
    if capture_interval_seconds is not None:
        payload["capture_interval_seconds"] = capture_interval_seconds
    return json.dumps(payload).encode("utf-8")


def _frames_csv(timestamps_ms: list[int]) -> bytes:
    rows = "".join(f"{timestamp},0.0,0.0,0.0,0,0,0,1\n" for timestamp in timestamps_ms)
    return ("timestamp_ms,tx,ty,tz,qx,qy,qz,qw\n" + rows).encode("utf-8")


def _tar_with_members(members: dict[str, bytes]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tf:
        for name, content in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(content)
            tf.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def _upload_request(tar_bytes: bytes, capture_id: UUID) -> CaptureSessionUploadRequest:
    return CaptureSessionUploadRequest(
        device_type=DeviceType.ZED,
        data=UploadFile(content_type="application/x-tar", filename="capture.tar", file_data=tar_bytes),
        name="upload-validation-test",
        id=capture_id,
    )


@pytest.mark.asyncio
async def test_upload_without_manifest_json_is_refused() -> None:
    request = _upload_request(_tar_with_members({"rig0/frames.csv": _frames_csv([0, 5000])}), uuid4())

    with pytest.raises(HTTPException) as raised:
        await create_capture_session.fn(session=StubWriteSession(), data=request)

    assert raised.value.status_code == 422
    assert raised.value.detail == "Capture session tar file is missing manifest.json"


@pytest.mark.asyncio
async def test_upload_with_a_directory_manifest_is_refused() -> None:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tf:
        info = tarfile.TarInfo(name="manifest.json")
        info.type = tarfile.DIRTYPE
        tf.addfile(info)
    request = _upload_request(buffer.getvalue(), uuid4())

    with pytest.raises(HTTPException) as raised:
        await create_capture_session.fn(session=StubWriteSession(), data=request)

    assert raised.value.status_code == 422
    assert raised.value.detail == "manifest.json is not a regular file"


@pytest.mark.asyncio
async def test_upload_with_an_invalid_manifest_is_refused() -> None:
    request = _upload_request(_tar_with_members({"manifest.json": b"not json"}), uuid4())

    with pytest.raises(HTTPException) as raised:
        await create_capture_session.fn(session=StubWriteSession(), data=request)

    assert raised.value.status_code == 422
    assert raised.value.detail.startswith("Capture session manifest.json is invalid")


@pytest.mark.asyncio
async def test_upload_with_a_non_utf8_manifest_is_refused() -> None:
    request = _upload_request(_tar_with_members({"manifest.json": b"\xff\xfe\x00\x01"}), uuid4())

    with pytest.raises(HTTPException) as raised:
        await create_capture_session.fn(session=StubWriteSession(), data=request)

    assert raised.value.status_code == 422
    assert raised.value.detail.startswith("Capture session manifest.json is invalid")


@pytest.mark.asyncio
async def test_upload_of_a_non_tar_file_is_refused() -> None:
    request = _upload_request(b"not a tar file at all" * 8, uuid4())

    with pytest.raises(HTTPException) as raised:
        await create_capture_session.fn(session=StubWriteSession(), data=request)

    assert raised.value.status_code == 422
    assert raised.value.detail.startswith("Invalid tar file")


@pytest.mark.asyncio
async def test_upload_with_a_malformed_frames_csv_is_refused() -> None:
    request = _upload_request(
        _tar_with_members({"manifest.json": _manifest(1.0), "rig0/frames.csv": b"timestamp,tx,ty,tz,qx,qy,qz,qw\n"}),
        uuid4(),
    )

    with pytest.raises(HTTPException) as raised:
        await create_capture_session.fn(session=StubWriteSession(), data=request)

    assert raised.value.status_code == 422
    assert raised.value.detail.startswith("Invalid rig0/frames.csv")


@pytest.mark.asyncio
async def test_upload_with_insufficient_coverage_is_refused() -> None:
    request = _upload_request(
        _tar_with_members({"manifest.json": _manifest(1.0), "rig0/frames.csv": _frames_csv([0, 5000, 10000])}),
        uuid4(),
    )

    with pytest.raises(HTTPException) as raised:
        await create_capture_session.fn(session=StubWriteSession(), data=request)

    assert raised.value.status_code == 422
    assert raised.value.detail.startswith("Insufficient temporal coverage")


@pytest.mark.asyncio
async def test_upload_with_healthy_coverage_persists_the_row(monkeypatch: pytest.MonkeyPatch) -> None:
    capture_id = uuid4()
    request = _upload_request(
        _tar_with_members({
            "manifest.json": _manifest(1.0),
            "rig0/frames.csv": _frames_csv([0, 2000, 4000, 6000, 8000, 10000]),
        }),
        capture_id,
    )
    events: list[tuple[str, ...]] = []
    session = StubWriteSession()
    monkeypatch.setattr(capture_sessions, "s3_client", StubS3Client(events))

    result = await create_capture_session.fn(session=session, data=request)

    assert isinstance(result, CaptureSessionRead)
    assert result.id == capture_id
    assert result.size_bytes == 1024
    assert events == [("upload_fileobj", capture_sessions.settings.captures_bucket, f"{capture_id}.tar")]
    assert [str(row.id) for row in session.added] == [str(capture_id)]


@pytest.mark.asyncio
async def test_upload_without_a_declared_interval_skips_the_coverage_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capture_id = uuid4()
    request = _upload_request(
        _tar_with_members({"manifest.json": _manifest(None), "rig0/frames.csv": _frames_csv([0, 1000])}),
        capture_id,
    )
    events: list[tuple[str, ...]] = []
    session = StubWriteSession()
    monkeypatch.setattr(capture_sessions, "s3_client", StubS3Client(events))

    result = await create_capture_session.fn(session=session, data=request)

    assert isinstance(result, CaptureSessionRead)
    assert result.id == capture_id
    assert events == [("upload_fileobj", capture_sessions.settings.captures_bucket, f"{capture_id}.tar")]
