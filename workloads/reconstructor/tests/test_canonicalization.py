from __future__ import annotations

from hashlib import sha256
from json import dumps, loads
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from PIL import Image as PILImage
from placeframe_core.camera_config import PinholeCameraConfig
from placeframe_core.reconstruction_options import ReconstructionOptions
from placeframe_lease_server_client import ProgressUpdate, ReconstructionPhase

from reconstructor import canonicalization as canonicalization_module
from reconstructor.canonicalization import canonicalize_images
from reconstructor.job_context import JobContext
from reconstructor.options_builder import OptionsBuilder
from reconstructor.prepare import PreparedCapture
from reconstructor.progress_publisher import RefusalCallback, ReconstructionPublisher
from reconstructor.uploader import MARKER_FILE_NAME, ArtifactUploader, compute_options_hash

CAMERA_CONFIG = PinholeCameraConfig(
    width=64,
    height=48,
    orientation="TOP_LEFT",
    fx=50.0,
    fy=50.0,
    cx=32.0,
    cy=24.0,
)


class StubBody:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body


class StubPaginator:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self._objects = objects

    def paginate(self, **kwargs: Any) -> Any:
        prefix = kwargs["Prefix"]
        contents = [{"Key": key} for key in sorted(self._objects) if key.startswith(prefix)]
        yield {"Contents": contents}


class StubS3Client:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.put_keys: list[str] = []

    def put_object(self, **kwargs: Any) -> None:
        key = kwargs["Key"]
        body = kwargs["Body"]
        self.objects[key] = body
        self.put_keys.append(key)

    def get_object(self, **kwargs: Any) -> dict[str, StubBody]:
        return {"Body": StubBody(self.objects[kwargs["Key"]])}

    def get_paginator(self, operation_name: str) -> StubPaginator:
        return StubPaginator(self.objects)


class RecordingFlusher:
    def __init__(self) -> None:
        self.updates: list[ProgressUpdate] = []

    def flush(self, reconstruction_id: UUID, update: ProgressUpdate, on_refusal: RefusalCallback) -> None:
        self.updates.append(update)


def test_fresh_run_uploads_canonical_shards_and_rewrites_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(canonicalization_module, "CANONICAL_SHARD_SIZE", 2)
    context, prepared, stub, flusher = _build_stage(tmp_path)
    context.publisher.set_phase(ReconstructionPhase.CANONICALIZING_IMAGES)

    canonicalize_images(context, prepared)
    assert context.uploader.drain(timeout_seconds=2.0)

    reconstruction_id = context.reconstruction_id
    for shard_index in range(3):
        prefix = f"{reconstruction_id}/shards/canonical/{shard_index:05d}"
        shard_put_keys = [key for key in stub.put_keys if key.startswith(prefix)]
        assert len(shard_put_keys) == (3 if shard_index < 2 else 2)
        assert shard_put_keys[-1].endswith(MARKER_FILE_NAME)

    marker = loads(stub.objects[f"{reconstruction_id}/shards/canonical/00000/{MARKER_FILE_NAME}"])
    assert marker["options_hash"] == context.options_hash
    assert marker["pipeline_version"] == context.pipeline_version
    assert marker["shard_index"] == 0
    assert marker["shard_count"] == 3
    for name, checksum in marker["files"].items():
        assert checksum == sha256(stub.objects[f"{reconstruction_id}/shards/canonical/00000/{name}"]).hexdigest()

    for image_index, (image_name, _camera_config) in enumerate(prepared.image_list):
        disk_body = (prepared.capture_session_directory / image_name).read_bytes()
        shard_index = image_index // 2
        assert disk_body == stub.objects[f"{reconstruction_id}/shards/canonical/{shard_index:05d}/{image_name}"]

    canonical_image = PILImage.open(prepared.capture_session_directory / "rig0/camera0/1000.jpg")
    assert min(canonical_image.width, canonical_image.height) == 1024

    total_updates = [update for update in flusher.updates if update.progress_total is not None]
    assert total_updates[0].progress_current == 0
    assert total_updates[0].progress_total == 5
    context.publisher.heartbeat()
    assert flusher.updates[-1].progress_current == 5


def test_resume_rehydrates_valid_shards_and_continues_at_the_offset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(canonicalization_module, "CANONICAL_SHARD_SIZE", 2)
    context, prepared, stub, flusher = _build_stage(tmp_path)
    reconstruction_id = context.reconstruction_id

    stored_bodies = {
        "rig0/camera0/1000.jpg": b"stored-canonical-1000",
        "rig0/camera0/1001.jpg": b"stored-canonical-1001",
    }
    shard_prefix = f"{reconstruction_id}/shards/canonical/00000"
    for image_name, stored_body in stored_bodies.items():
        stub.objects[f"{shard_prefix}/{image_name}"] = stored_body
    stub.objects[f"{shard_prefix}/{MARKER_FILE_NAME}"] = dumps(
        {
            "options_hash": context.options_hash,
            "pipeline_version": context.pipeline_version,
            "files": {name: sha256(body).hexdigest() for name, body in stored_bodies.items()},
            "shard_index": 0,
            "shard_count": 3,
        },
        sort_keys=True,
    ).encode("utf-8")

    context.publisher.set_phase(ReconstructionPhase.CANONICALIZING_IMAGES)
    canonicalize_images(context, prepared)
    assert context.uploader.drain(timeout_seconds=2.0)

    for image_name, stored_body in stored_bodies.items():
        assert (prepared.capture_session_directory / image_name).read_bytes() == stored_body
    assert not [key for key in stub.put_keys if "/shards/canonical/00000/" in key]

    put_marker_keys = [key for key in stub.put_keys if key.endswith(MARKER_FILE_NAME)]
    assert put_marker_keys == [
        f"{reconstruction_id}/shards/canonical/00001/{MARKER_FILE_NAME}",
        f"{reconstruction_id}/shards/canonical/00002/{MARKER_FILE_NAME}",
    ]

    total_updates = [update for update in flusher.updates if update.progress_total is not None]
    assert total_updates[0].progress_current == 2
    assert total_updates[0].progress_total == 5
    context.publisher.heartbeat()
    assert flusher.updates[-1].progress_current == 5


def _build_stage(tmp_path: Path) -> tuple[JobContext, PreparedCapture, StubS3Client, RecordingFlusher]:
    capture_session_directory = tmp_path / "capture_session"
    image_list: list[tuple[str, PinholeCameraConfig]] = []
    for image_index in range(5):
        image_name = f"rig0/camera0/100{image_index}.jpg"
        image_path = capture_session_directory / image_name
        image_path.parent.mkdir(parents=True, exist_ok=True)
        PILImage.new("RGB", (64, 48), color=(10, 20, 30)).save(image_path)
        image_list.append((image_name, CAMERA_CONFIG))

    stub = StubS3Client()
    flusher = RecordingFlusher()
    reconstruction_id = uuid4()
    options = ReconstructionOptions()
    options_hash = compute_options_hash(options)
    publisher = ReconstructionPublisher(flusher, reconstruction_id, 1)
    uploader = ArtifactUploader(stub, "reconstructions", reconstruction_id, "pipeline-sha", options_hash)
    context = JobContext(
        reconstruction_id=reconstruction_id,
        capture_session_id=uuid4(),
        options=options,
        options_hash=options_hash,
        pipeline_version="pipeline-sha",
        s3_client=stub,
        captures_bucket="captures",
        reconstructions_bucket="reconstructions",
        work_dir=tmp_path,
        publisher=publisher,
        uploader=uploader,
    )
    prepared = PreparedCapture(
        capture_session_directory=capture_session_directory,
        rigs={},
        options=OptionsBuilder(options, is_multi_camera_capture=False),
        image_list=image_list,
    )
    return context, prepared, stub, flusher
