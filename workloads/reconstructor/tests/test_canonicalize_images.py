from __future__ import annotations

from asyncio import new_event_loop
from collections.abc import Coroutine
from hashlib import sha256
from json import dumps, loads
from pathlib import Path
from threading import Thread
from typing import Any
from uuid import UUID, uuid4

import pytest
from PIL import Image as PILImage
from placeframe_core.camera_config import PinholeCameraConfig
from placeframe_core.reconstruction_metrics import ReconstructionMetrics
from placeframe_core.reconstruction_options import ReconstructionOptions
from placeframe_lease_server_client import ProgressUpdate

from reconstructor.shards import ShardOutcome
from reconstructor.stages import canonicalize_images as canonicalize_images_module
from reconstructor.stages.canonicalize_images import canonicalize_images
from reconstructor.job_context import JobContext
from reconstructor.options_builder import OptionsBuilder
from reconstructor.stages.prepare_capture import PreparedCapture
from reconstructor.progress_publisher import LeaseLostError, PublisherState, mark_lease_paused
from reconstructor.uploader import MARKER_FILE_NAME, UploaderState, compute_options_hash, drain, drain_loop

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


class RecordingApi:
    def __init__(self) -> None:
        self.updates: list[ProgressUpdate] = []

    def update_progress(self, reconstruction_id: UUID, update: ProgressUpdate) -> Coroutine[Any, Any, None]:
        self.updates.append(update)

        async def recorded() -> None:
            pass

        return recorded()


def test_fresh_run_uploads_canonical_shards_and_rewrites_images(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(canonicalize_images_module, "CANONICAL_SHARD_SIZE", 2)
    context, prepared, stub, flusher = _build_stage(tmp_path)

    canonicalize_images(context, prepared, ShardOutcome(first_shard=0, rehydratable_indexes=frozenset(), silent=False))
    assert drain(context.uploader, timeout_seconds=2.0)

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

    assert flusher.updates == []


def test_resume_rehydrates_valid_shards_and_continues_at_the_offset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(canonicalize_images_module, "CANONICAL_SHARD_SIZE", 2)
    context, prepared, stub, flusher = _build_stage(tmp_path)
    _store_valid_canonical_shard(context, 0, ("rig0/camera0/1000.jpg", "rig0/camera0/1001.jpg"))
    stored_bodies = {
        image_name: stub.objects[f"{context.reconstruction_id}/shards/canonical/00000/{image_name}"]
        for image_name in ("rig0/camera0/1000.jpg", "rig0/camera0/1001.jpg")
    }
    reconstruction_id = context.reconstruction_id

    canonicalize_images(
        context, prepared, ShardOutcome(first_shard=1, rehydratable_indexes=frozenset({0}), silent=False)
    )
    assert drain(context.uploader, timeout_seconds=2.0)

    for image_name, stored_body in stored_bodies.items():
        assert (prepared.capture_session_directory / image_name).read_bytes() == stored_body
    assert not [key for key in stub.put_keys if "/shards/canonical/00000/" in key]

    put_marker_keys = [key for key in stub.put_keys if key.endswith(MARKER_FILE_NAME)]
    assert put_marker_keys == [
        f"{reconstruction_id}/shards/canonical/00001/{MARKER_FILE_NAME}",
        f"{reconstruction_id}/shards/canonical/00002/{MARKER_FILE_NAME}",
    ]
    assert flusher.updates == []


def test_reclaim_with_all_shards_valid_rehydrates_silently(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(canonicalize_images_module, "CANONICAL_SHARD_SIZE", 2)
    context, prepared, stub, flusher = _build_stage(tmp_path)
    shard_images = (
        ("rig0/camera0/1000.jpg", "rig0/camera0/1001.jpg"),
        ("rig0/camera0/1002.jpg", "rig0/camera0/1003.jpg"),
        ("rig0/camera0/1004.jpg",),
    )
    for shard_index, image_names in enumerate(shard_images):
        _store_valid_canonical_shard(context, shard_index, image_names)
    stored_bodies: dict[str, bytes] = {}
    for shard_index, image_names in enumerate(shard_images):
        for image_name in image_names:
            stored_bodies[image_name] = stub.objects[
                f"{context.reconstruction_id}/shards/canonical/{shard_index:05d}/{image_name}"
            ]

    canonicalize_images(
        context, prepared, ShardOutcome(first_shard=3, rehydratable_indexes=frozenset({0, 1, 2}), silent=True)
    )

    assert flusher.updates == []
    assert not stub.put_keys
    for image_name, stored_body in stored_bodies.items():
        assert (prepared.capture_session_directory / image_name).read_bytes() == stored_body


def test_marker_mismatch_recomputes_from_zero(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(canonicalize_images_module, "CANONICAL_SHARD_SIZE", 2)
    context, prepared, stub, flusher = _build_stage(tmp_path)
    reconstruction_id = context.reconstruction_id

    # Store a stale shard whose marker carries the wrong pipeline version
    stale_body = b"stale-canonical-1000"
    shard_prefix = f"{reconstruction_id}/shards/canonical/00000"
    stub.objects[f"{shard_prefix}/rig0/camera0/1000.jpg"] = stale_body
    stub.objects[f"{shard_prefix}/{MARKER_FILE_NAME}"] = dumps(
        {
            "options_hash": context.options_hash,
            "pipeline_version": "other-sha",
            "files": {"rig0/camera0/1000.jpg": sha256(stale_body).hexdigest()},
            "shard_index": 0,
            "shard_count": 3,
        },
        sort_keys=True,
    ).encode("utf-8")

    canonicalize_images(context, prepared, ShardOutcome(first_shard=0, rehydratable_indexes=frozenset(), silent=False))
    assert drain(context.uploader, timeout_seconds=2.0)

    # The stale shard is not rehydrated: its image is re-canonicalized from the original
    assert (prepared.capture_session_directory / "rig0/camera0/1000.jpg").read_bytes() != stale_body
    canonical_image = PILImage.open(prepared.capture_session_directory / "rig0/camera0/1000.jpg")
    assert min(canonical_image.width, canonical_image.height) == 1024

    # Every shard is recomputed from index 0 and the stale markers are overwritten
    put_marker_keys = [key for key in stub.put_keys if key.endswith(MARKER_FILE_NAME)]
    assert put_marker_keys == [
        f"{reconstruction_id}/shards/canonical/00000/{MARKER_FILE_NAME}",
        f"{reconstruction_id}/shards/canonical/00001/{MARKER_FILE_NAME}",
        f"{reconstruction_id}/shards/canonical/00002/{MARKER_FILE_NAME}",
    ]
    overwritten_marker = loads(stub.objects[f"{reconstruction_id}/shards/canonical/00000/{MARKER_FILE_NAME}"])
    assert overwritten_marker["pipeline_version"] == context.pipeline_version
    assert flusher.updates == []


def test_mid_shard_pause_aborts_within_one_item_and_writes_no_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(canonicalize_images_module, "CANONICAL_SHARD_SIZE", 2)
    context, prepared, stub, _flusher = _build_stage(tmp_path)
    original_canonicalize = canonicalize_images_module.canonicalize_image
    canonicalized_image_bodies: list[bytes] = []

    def canonicalize_then_pause(image_body: bytes, orientation: str) -> PILImage.Image:
        canonical_image = original_canonicalize(image_body, orientation)
        canonicalized_image_bodies.append(image_body)
        mark_lease_paused(context.publisher)
        return canonical_image

    monkeypatch.setattr(canonicalize_images_module, "canonicalize_image", canonicalize_then_pause)

    with pytest.raises(LeaseLostError, match="paused"):
        canonicalize_images(
            context, prepared, ShardOutcome(first_shard=0, rehydratable_indexes=frozenset(), silent=False)
        )

    # The abort lands within one item of the pause and the abandoned shard never uploads
    assert len(canonicalized_image_bodies) == 1
    assert stub.put_keys == []


def _build_stage(tmp_path: Path) -> tuple[JobContext, PreparedCapture, StubS3Client, RecordingApi]:
    capture_session_directory = tmp_path / "capture_session"
    image_list: list[tuple[str, PinholeCameraConfig]] = []
    for image_index in range(5):
        image_name = f"rig0/camera0/100{image_index}.jpg"
        image_path = capture_session_directory / image_name
        image_path.parent.mkdir(parents=True, exist_ok=True)
        PILImage.new("RGB", (64, 48), color=(10, 20, 30)).save(image_path)
        image_list.append((image_name, CAMERA_CONFIG))

    stub = StubS3Client()
    flusher = RecordingApi()
    loop = new_event_loop()
    reconstruction_id = uuid4()
    options = ReconstructionOptions()
    options_hash = compute_options_hash(options)
    publisher = PublisherState(
        api=flusher,
        loop=loop,
        reconstruction_id=reconstruction_id,
        lease_attempt=1,
    )
    uploader = UploaderState(
        s3_client=stub,
        bucket="reconstructions",
        reconstruction_id=reconstruction_id,
        pipeline_version="pipeline-sha",
        options_hash=options_hash,
    )
    Thread(target=drain_loop, args=(uploader,), daemon=True).start()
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
        metrics=ReconstructionMetrics(),
    )
    prepared = PreparedCapture(
        capture_session_directory=capture_session_directory,
        rigs={},
        options=OptionsBuilder(options, is_multi_camera_capture=False),
        image_list=image_list,
    )
    return context, prepared, stub, flusher


def _store_valid_canonical_shard(context: JobContext, shard_index: int, image_names: tuple[str, ...]) -> None:
    shard_prefix = f"{context.reconstruction_id}/shards/canonical/{shard_index:05d}"
    files = {}
    for image_name in image_names:
        stored_body = f"stored-canonical-{image_name}".encode()
        context.s3_client.objects[f"{shard_prefix}/{image_name}"] = stored_body
        files[image_name] = sha256(stored_body).hexdigest()
    context.s3_client.objects[f"{shard_prefix}/{MARKER_FILE_NAME}"] = dumps(
        {
            "options_hash": context.options_hash,
            "pipeline_version": context.pipeline_version,
            "files": files,
            "shard_index": shard_index,
            "shard_count": 3,
        },
        sort_keys=True,
    ).encode("utf-8")
