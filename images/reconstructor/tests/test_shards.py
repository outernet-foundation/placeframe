from __future__ import annotations

from asyncio import new_event_loop
from collections.abc import Iterator
from json import dumps
from pathlib import Path
from uuid import UUID, uuid4

from numpy import allclose, array_equal, float32
from numpy.random import default_rng


from placeframe_core.h5 import read_descriptors, read_keypoints, write_descriptors, write_keypoints
from placeframe_core.reconstruction_metrics import ReconstructionMetrics
from placeframe_core.reconstruction_options import ReconstructionOptions

from reconstructor.job_context import JobContext
from reconstructor.progress_publisher import PublisherState
from reconstructor.shards import (
    ShardScan,
    first_unmarked_index,
    scan_shard_markers,
)
from reconstructor.uploader import UploaderState


class StubBody:
    def __init__(self, body: bytes) -> None:
        self._body = body

    def read(self) -> bytes:
        return self._body


class StubPaginator:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self._objects = objects

    def paginate(self, **kwargs: str) -> Iterator[dict[str, list[dict[str, str]]]]:
        prefix = kwargs["Prefix"]
        keys = [key for key in sorted(self._objects) if key.startswith(prefix)]
        yield {"Contents": [{"Key": key} for key in keys]}


class StubS3Client:
    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects

    def get_paginator(self, operation_name: str) -> StubPaginator:
        return StubPaginator(self.objects)

    def get_object(self, **kwargs: str) -> dict[str, StubBody]:
        return {"Body": StubBody(self.objects[kwargs["Key"]])}

    def list_objects_v2(self, **kwargs: str) -> dict[str, list[dict[str, str]]]:
        prefix = kwargs["Prefix"]
        keys = [key for key in sorted(self.objects) if key.startswith(prefix)]
        return {"Contents": [{"Key": key} for key in keys]}


class InertApi:
    async def update_progress(self, reconstruction_id: UUID, update: object) -> None:
        return None


def _marker(options_hash: str, pipeline_version: str, files: dict[str, str]) -> bytes:
    return dumps(
        {"options_hash": options_hash, "pipeline_version": pipeline_version, "files": files}, sort_keys=True
    ).encode("utf-8")


def _feature_marker_key(reconstruction_id: UUID, index: int) -> str:
    return f"{reconstruction_id}/shards/features/{index:05d}/marker.json"


def test_marker_hash_and_version_mismatch_means_overwrite() -> None:
    reconstruction_id = uuid4()
    objects = {
        _feature_marker_key(reconstruction_id, 0): _marker("matching-hash", "matching-sha", {}),
        _feature_marker_key(reconstruction_id, 1): _marker("other-hash", "matching-sha", {}),
        _feature_marker_key(reconstruction_id, 2): _marker("matching-hash", "other-sha", {}),
    }

    scan = scan_shard_markers(
        StubS3Client(objects), "reconstructions", reconstruction_id, "shards/features", "matching-hash", "matching-sha"
    )

    assert scan == ShardScan(valid_indexes={0}, marker_mismatch=True)


def test_marker_parse_failure_sets_the_mismatch_bit() -> None:
    reconstruction_id = uuid4()
    objects = {
        _feature_marker_key(reconstruction_id, 0): b"not-a-marker",
        _feature_marker_key(reconstruction_id, 1): _marker("matching-hash", "matching-sha", {}),
    }

    scan = scan_shard_markers(
        StubS3Client(objects), "reconstructions", reconstruction_id, "shards/features", "matching-hash", "matching-sha"
    )

    assert scan == ShardScan(valid_indexes={1}, marker_mismatch=True)


def test_empty_prefix_sets_neither_the_valid_set_nor_the_mismatch_bit() -> None:
    reconstruction_id = uuid4()

    scan = scan_shard_markers(
        StubS3Client({}), "reconstructions", reconstruction_id, "shards/features", "matching-hash", "matching-sha"
    )

    assert scan == ShardScan(valid_indexes=set(), marker_mismatch=False)


def test_marker_files_and_non_marker_keys_are_ignored() -> None:
    reconstruction_id = uuid4()
    prefix = f"{reconstruction_id}/shards/features"
    objects = {
        f"{prefix}/00000/marker.json": _marker("hash", "sha", {"keypoints.h5": "0" * 64}),
        f"{prefix}/00000/keypoints.h5": b"keypoints",
        f"{prefix}/stray.txt": b"stray",
    }

    scan = scan_shard_markers(
        StubS3Client(objects), "reconstructions", reconstruction_id, "shards/features", "hash", "sha"
    )

    assert scan == ShardScan(valid_indexes={0}, marker_mismatch=False)


def test_first_unmarked_index_selection() -> None:
    assert first_unmarked_index(5, {0, 1, 2}) == 3
    assert first_unmarked_index(5, {0, 1, 2, 3, 4}) == 5
    assert first_unmarked_index(5, set()) == 0
    assert first_unmarked_index(5, {0, 2, 4}) == 1


def test_scan_shards_reads_the_prefix_against_the_context_lease(tmp_path: Path) -> None:
    reconstruction_id = uuid4()
    objects = {
        _feature_marker_key(reconstruction_id, 0): _marker("hash", "sha", {}),
        _feature_marker_key(reconstruction_id, 1): _marker("other-hash", "sha", {}),
    }
    context = _build_context(objects, tmp_path, reconstruction_id)

    outcome = context.scan_shards("shards/features", 2)

    assert outcome.first_shard == 0
    assert outcome.rehydratable_indexes == frozenset()
    assert outcome.silent is False


def _build_context(objects: dict[str, bytes], tmp_path: Path, reconstruction_id: UUID) -> JobContext:
    stub = StubS3Client(objects)
    return JobContext(
        reconstruction_id=reconstruction_id,
        capture_session_id=uuid4(),
        options=ReconstructionOptions(),
        options_hash="hash",
        pipeline_version="sha",
        s3_client=stub,
        captures_bucket="captures",
        reconstructions_bucket="reconstructions",
        work_dir=tmp_path,
        publisher=PublisherState(
            api=InertApi(),
            loop=new_event_loop(),
            reconstruction_id=reconstruction_id,
            lease_attempt=1,
        ),
        uploader=UploaderState(
            s3_client=stub,
            bucket="reconstructions",
            reconstruction_id=reconstruction_id,
            pipeline_version="sha",
            options_hash="hash",
        ),
        metrics=ReconstructionMetrics(),
    )


def test_descriptor_float16_round_trip(tmp_path: Path) -> None:
    generator = default_rng(7)
    descriptors = {
        "rig0/camera0/1000.jpg": generator.normal(size=(64, 128)).astype(float32),
        "rig0/camera0/1001.jpg": generator.normal(size=(32, 128)).astype(float32),
    }

    write_descriptors(tmp_path, descriptors)
    restored = read_descriptors(tmp_path, descriptors.keys())

    for name, descriptor in descriptors.items():
        assert restored[name].dtype == float32
        assert allclose(restored[name], descriptor, rtol=2e-3, atol=1e-3)


def test_keypoints_round_trip(tmp_path: Path) -> None:
    generator = default_rng(11)
    keypoints = {"rig0/camera0/1000.jpg": generator.normal(size=(48, 2)).astype(float32)}

    write_keypoints(tmp_path, keypoints)
    restored = read_keypoints(tmp_path, keypoints.keys())

    for name, image_keypoints in keypoints.items():
        assert array_equal(restored[name], image_keypoints)
