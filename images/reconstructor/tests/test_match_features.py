from __future__ import annotations

from asyncio import new_event_loop
from collections.abc import Callable, Coroutine, Iterator
from functools import partial
from hashlib import sha256
from io import BytesIO
from json import dumps
from pathlib import Path
from threading import Thread
from uuid import UUID, uuid4

import pytest
from numpy import array, array_equal, concatenate, float32, int64, intp, ones, savez_compressed, uint32
from numpy.typing import NDArray  # noqa: TID251
from placeframe_core.lightglue import (
    Descriptors,
    DescriptorsArrays,
    Keypoints,
    KeypointsArrays,
    MatchIndices,
    lightglue_match_tensors,
)
from placeframe_core.reconstruction_metrics import ReconstructionMetrics
from placeframe_core.reconstruction_options import ReconstructionOptions
from placeframe_lease_server_client import ProgressUpdate
from torch import Tensor, from_numpy

from reconstructor.job_context import JobContext
from reconstructor.stages.match_features import (
    match_features,
    on_batch,
    read_match_shard,
)
from reconstructor.stages.generate_pairs import Pair, PairSource
from reconstructor.progress_publisher import LeaseLostError, PublisherState, mark_lease_paused
from reconstructor.shards import MATCHES_FILE, SHARD_PAIRS_FILE, ShardOutcome
from reconstructor.stages import match_features as match_features_module
from reconstructor.stages.extract_features import Features
from reconstructor.uploader import MARKER_FILE_NAME, UploaderState, compute_options_hash, drain, drain_loop


class StubS3Client:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}
        self.put_keys: list[str] = []

    def get_object(self, **kwargs: str) -> dict[str, StubBody]:
        return {"Body": StubBody(self.objects[kwargs["Key"]])}

    def put_object(self, **kwargs: str) -> None:
        key = kwargs["Key"]
        body = kwargs["Body"]
        self.objects[key] = body
        self.put_keys.append(key)

    def get_paginator(self, operation_name: str) -> StubPaginator:
        return StubPaginator(self.objects)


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
        contents = [{"Key": key} for key in sorted(self._objects) if key.startswith(prefix)]
        yield {"Contents": contents}


class RecordingApi:
    def __init__(self) -> None:
        self.updates: list[ProgressUpdate] = []

    def update_progress(self, reconstruction_id: UUID, update: ProgressUpdate) -> Coroutine[None, None, None]:
        self.updates.append(update)

        async def recorded() -> None:
            pass

        return recorded()


class FakeLightGlue:
    def __init__(self, matches0: Tensor) -> None:
        self._matches0 = matches0
        self.call_count = 0

    def __call__(self, batch: dict[str, dict[str, Tensor]]) -> dict[str, Tensor]:
        self.call_count += 1
        return {"matches0": self._matches0}


class RaisingOnBatch:
    def __call__(self, completed: int) -> None:
        raise LeaseLostError("paused")


class MatcherRecorder:
    def __init__(self, results: MatchIndices | None = None) -> None:
        self.results: MatchIndices = {} if results is None else results
        self.calls: list[list[tuple[str, str]]] = []
        self.batch_size: int | None = None
        self.on_batch: Callable[[int], None] | None = None

    def __call__(
        self,
        image_name_pairs: list[tuple[str, str]],
        keypoints: KeypointsArrays,
        descriptors: DescriptorsArrays,
        sizes: dict[str, tuple[int, int]],
        batch_size: int,
        on_batch: Callable[[int], None],
    ) -> MatchIndices:
        self.calls.append(list(image_name_pairs))
        self.batch_size = batch_size
        self.on_batch = on_batch
        return self.results


def test_read_match_shard_round_trip_including_empty_pairs(tmp_path: Path) -> None:
    matched_pair = ("rig0/camera0/1000.jpg", "rig0/camera0/1001.jpg")
    empty_pair = ("rig0/camera0/1000.jpg", "rig1/camera0/500.jpg")
    match_indices = {
        matched_pair: (array([3, 11, 29], dtype=intp), array([7, 2, 40], dtype=intp)),
        empty_pair: (array([], dtype=intp), array([], dtype=intp)),
    }

    pair_names = [[image_a, image_b] for image_a, image_b in match_indices]
    match_offsets = [0]
    for indices_a, _indices_b in match_indices.values():
        match_offsets.append(match_offsets[-1] + len(indices_a))

    savez_compressed(
        tmp_path / MATCHES_FILE,
        pair_first=array([0, 1], dtype=int64),
        pair_second=array([1, 0], dtype=int64),
        match_a=concatenate([indices.astype(uint32, copy=False) for indices, _ in match_indices.values()]),
        match_b=concatenate([indices.astype(uint32, copy=False) for _, indices in match_indices.values()]),
        match_offsets=array(match_offsets, dtype=int64),
    )
    (tmp_path / SHARD_PAIRS_FILE).write_text(dumps(pair_names))

    restored = read_match_shard(tmp_path)

    assert set(restored) == set(match_indices)
    for pair, (indices_a, indices_b) in match_indices.items():
        assert array_equal(restored[pair][0], indices_a)
        assert array_equal(restored[pair][1], indices_b)
    assert restored[matched_pair][0].dtype == intp
    assert restored[matched_pair][1].dtype == intp
    assert restored[empty_pair][0].size == 0
    assert restored[empty_pair][1].size == 0


def test_full_skip_rehydration_emits_no_display_writes(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(match_features_module, "MATCH_SHARD_SIZE", 1)
    matched_pair = ("rig0/camera0/1000.jpg", "rig0/camera0/1001.jpg")
    empty_pair = ("rig0/camera0/1000.jpg", "rig1/camera0/500.jpg")
    match_indices = {
        matched_pair: (array([3, 11, 29], dtype=intp), array([7, 2, 40], dtype=intp)),
        empty_pair: (array([], dtype=intp), array([], dtype=intp)),
    }

    stub = StubS3Client()
    flusher = RecordingApi()
    context = _build_context(tmp_path, stub, flusher, lease_attempt=2)
    reconstruction_id = context.reconstruction_id
    options_hash = context.options_hash
    _store_match_shard(
        stub,
        reconstruction_id,
        options_hash,
        "pipeline-sha",
        0,
        2,
        [list(matched_pair)],
        match_indices[matched_pair][0].astype(uint32, copy=False),
        match_indices[matched_pair][1].astype(uint32, copy=False),
        [0, len(match_indices[matched_pair][0])],
    )
    _store_match_shard(
        stub,
        reconstruction_id,
        options_hash,
        "pipeline-sha",
        1,
        2,
        [list(empty_pair)],
        match_indices[empty_pair][0].astype(uint32, copy=False),
        match_indices[empty_pair][1].astype(uint32, copy=False),
        [0, 0],
    )
    pairs = [
        Pair(image_a=matched_pair[0], image_b=matched_pair[1], source=PairSource.SEQUENTIAL),
        Pair(image_a=empty_pair[0], image_b=empty_pair[1], source=PairSource.SEQUENTIAL),
    ]
    features = Features(
        image_index_by_name={},
        keypoints=KeypointsArrays({}),
        descriptors=DescriptorsArrays({}),
        global_descriptors={},
        sizes={},
    )

    restored = match_features(
        context, features, pairs, ShardOutcome(first_shard=2, rehydratable_indexes=frozenset({0, 1}), silent=True)
    )

    assert set(restored) == set(match_indices)
    for pair, (indices_a, indices_b) in match_indices.items():
        assert array_equal(restored[pair][0], indices_a)
        assert array_equal(restored[pair][1], indices_b)
    assert flusher.updates == []


def test_on_batch_raising_propagates_from_the_kernel() -> None:
    fake_model = FakeLightGlue(from_numpy(array([[2, 1, -1], [0, -1, -1]], dtype=int64)))
    pairs = [("a", "b"), ("a", "c")]
    keypoints = Keypoints({name: from_numpy(ones((3, 2), dtype=float32)) for name in ("a", "b", "c")})
    descriptors = Descriptors({name: from_numpy(ones((3, 8), dtype=float32)) for name in ("a", "b", "c")})
    sizes = dict.fromkeys(("a", "b", "c"), (48, 64))

    with pytest.raises(LeaseLostError, match="paused"):
        lightglue_match_tensors(
            fake_model,
            pairs,
            keypoints,
            descriptors,
            sizes,
            2,
            "cpu",
            RaisingOnBatch(),
        )

    # The callback fires after the batch's matches are collected, so the model ran once
    assert fake_model.call_count == 1


def test_match_features_passes_the_offset_aware_cancellation_callback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stub = StubS3Client()
    flusher = RecordingApi()
    context = _build_context(tmp_path, stub, flusher, lease_attempt=2)
    publisher = context.publisher
    pairs = [Pair(image_a="rig0/camera0/1000.jpg", image_b="rig0/camera0/1001.jpg", source=PairSource.SEQUENTIAL)]
    features = Features(
        image_index_by_name={"rig0/camera0/1000.jpg": 0, "rig0/camera0/1001.jpg": 1},
        keypoints=KeypointsArrays({}),
        descriptors=DescriptorsArrays({}),
        global_descriptors={},
        sizes={},
    )
    recorder = MatcherRecorder()
    # The module-level matcher is a bare annotation until load_matching_models assigns it
    monkeypatch.setattr(match_features_module, "local_feature_matcher", recorder, raising=False)

    match_features(
        context, features, pairs, ShardOutcome(first_shard=0, rehydratable_indexes=frozenset(), silent=False)
    )

    assert recorder.batch_size == match_features_module.LIGHTGLUE_BATCH_SIZE
    assert recorder.on_batch is not None
    assert isinstance(recorder.on_batch, partial)
    assert recorder.on_batch.func is on_batch
    assert recorder.on_batch.args == (publisher, 0)
    recorder.on_batch(1)
    mark_lease_paused(publisher)
    with pytest.raises(LeaseLostError, match="paused"):
        recorder.on_batch(1)


def test_partial_resume_rehydrates_valid_shards_and_matches_only_the_unmarked_remainder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(match_features_module, "MATCH_SHARD_SIZE", 1)
    stored_pair = ("rig0/camera0/1000.jpg", "rig0/camera0/1001.jpg")
    computed_pair = ("rig0/camera0/1000.jpg", "rig1/camera0/500.jpg")
    stored_indices = (array([3, 11], dtype=intp), array([7, 2], dtype=intp))
    computed_indices = (array([5], dtype=intp), array([9], dtype=intp))
    stub = StubS3Client()
    flusher = RecordingApi()
    context = _build_context(tmp_path, stub, flusher, lease_attempt=1)
    _store_match_shard(
        stub,
        context.reconstruction_id,
        context.options_hash,
        "pipeline-sha",
        0,
        2,
        [list(stored_pair)],
        stored_indices[0].astype(uint32, copy=False),
        stored_indices[1].astype(uint32, copy=False),
        [0, len(stored_indices[0])],
    )
    pairs = [
        Pair(image_a=stored_pair[0], image_b=stored_pair[1], source=PairSource.SEQUENTIAL),
        Pair(image_a=computed_pair[0], image_b=computed_pair[1], source=PairSource.SEQUENTIAL),
    ]
    features = Features(
        image_index_by_name={stored_pair[0]: 0, stored_pair[1]: 1, computed_pair[0]: 2, computed_pair[1]: 3},
        keypoints=KeypointsArrays({}),
        descriptors=DescriptorsArrays({}),
        global_descriptors={},
        sizes={},
    )
    recorder = MatcherRecorder({computed_pair: computed_indices})
    monkeypatch.setattr(match_features_module, "local_feature_matcher", recorder, raising=False)

    restored = match_features(
        context, features, pairs, ShardOutcome(first_shard=1, rehydratable_indexes=frozenset({0}), silent=False)
    )
    assert drain(context.uploader, timeout_seconds=2.0)

    # The valid shard rehydrates and the matcher sees only the unmarked remainder
    assert recorder.calls == [[computed_pair]]
    assert array_equal(restored[stored_pair][0], stored_indices[0])
    assert array_equal(restored[stored_pair][1], stored_indices[1])
    assert array_equal(restored[computed_pair][0], computed_indices[0])
    assert array_equal(restored[computed_pair][1], computed_indices[1])

    # Only the unmarked shard uploads and its progress callback starts at the durable offset
    marker_puts = [key for key in stub.put_keys if key.endswith(MARKER_FILE_NAME)]
    assert marker_puts == [f"{context.reconstruction_id}/shards/matches/00001/{MARKER_FILE_NAME}"]
    assert recorder.on_batch is not None
    assert recorder.on_batch.args == (context.publisher, 1)


def _build_context(tmp_path: Path, stub: StubS3Client, flusher: RecordingApi, lease_attempt: int) -> JobContext:
    reconstruction_id = uuid4()
    options = ReconstructionOptions()
    options_hash = compute_options_hash(options)
    uploader = UploaderState(
        s3_client=stub,
        bucket="reconstructions",
        reconstruction_id=reconstruction_id,
        pipeline_version="pipeline-sha",
        options_hash=options_hash,
    )
    Thread(target=drain_loop, args=(uploader,), daemon=True).start()
    return JobContext(
        reconstruction_id=reconstruction_id,
        capture_session_id=uuid4(),
        options=options,
        options_hash=options_hash,
        pipeline_version="pipeline-sha",
        s3_client=stub,
        captures_bucket="captures",
        reconstructions_bucket="reconstructions",
        work_dir=tmp_path,
        publisher=PublisherState(
            api=flusher,
            loop=new_event_loop(),
            reconstruction_id=reconstruction_id,
            lease_attempt=lease_attempt,
        ),
        uploader=uploader,
        metrics=ReconstructionMetrics(),
    )


def _store_match_shard(
    stub: StubS3Client,
    reconstruction_id: UUID,
    options_hash: str,
    pipeline_version: str,
    shard_index: int,
    shard_count: int,
    pair_names: list[list[str]],
    match_a: NDArray[uint32],
    match_b: NDArray[uint32],
    match_offsets: list[int],
) -> None:
    shard_prefix = f"{reconstruction_id}/shards/matches/{shard_index:05d}"
    pairs_body = dumps(pair_names).encode()
    matches_buffer = BytesIO()
    savez_compressed(
        matches_buffer,
        pair_first=array([shard_index], dtype=int64),
        pair_second=array([shard_index], dtype=int64),
        match_a=match_a,
        match_b=match_b,
        match_offsets=array(match_offsets, dtype=int64),
    )
    matches_body = matches_buffer.getvalue()
    stub.objects[f"{shard_prefix}/{SHARD_PAIRS_FILE}"] = pairs_body
    stub.objects[f"{shard_prefix}/{MATCHES_FILE}"] = matches_body
    stub.objects[f"{shard_prefix}/{MARKER_FILE_NAME}"] = dumps(
        {
            "options_hash": options_hash,
            "pipeline_version": pipeline_version,
            "files": {
                SHARD_PAIRS_FILE: sha256(pairs_body).hexdigest(),
                MATCHES_FILE: sha256(matches_body).hexdigest(),
            },
            "shard_index": shard_index,
            "shard_count": shard_count,
        },
        sort_keys=True,
    ).encode()
