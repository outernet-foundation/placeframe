from __future__ import annotations

from asyncio import new_event_loop
from collections.abc import Coroutine
from functools import partial
from importlib import import_module
from pathlib import Path
from types import ModuleType
from uuid import UUID, uuid4

import pytest
from placeframe_core.camera_config import PinholeCameraConfig
from placeframe_core.reconstruction_metrics import ReconstructionMetrics
from placeframe_core.reconstruction_options import ReconstructionOptions
from placeframe_lease_server_client import ProgressUpdate, ReconstructionPhase

from reconstructor.colmap_database import DatabaseBuild
from reconstructor.job_context import JobContext
from reconstructor.options_builder import OptionsBuilder
from reconstructor.stages.generate_pairs import Pair, PairSource
from reconstructor.progress_publisher import PublisherState
from reconstructor.shards import (
    CANONICAL_SHARD_PREFIX,
    FEATURE_SHARD_PREFIX,
    MATCH_SHARD_PREFIX,
    OPQ_SHARD_PREFIX,
    PQ_SHARD_PREFIX,
    ShardOutcome,
    VERIFICATION_SHARD_PREFIX,
)
from reconstructor.stages.extract_features import Features
from reconstructor.stages.prepare_capture import PreparedCapture
from reconstructor.uploader import UploaderState, compute_options_hash

CAMERA_CONFIG = PinholeCameraConfig(
    width=64,
    height=48,
    orientation="TOP_LEFT",
    fx=50.0,
    fy=50.0,
    cx=32.0,
    cy=24.0,
)
STUB_PAIR_COUNT = 3
FRESH_OUTCOME = ShardOutcome(first_shard=0, rehydratable_indexes=frozenset(), silent=False)
DONE_OUTCOME = ShardOutcome(first_shard=1, rehydratable_indexes=frozenset({0}), silent=True)
PARTIAL_CANONICALIZATION_OUTCOME = ShardOutcome(first_shard=1, rehydratable_indexes=frozenset({0}), silent=False)


class RecordingApi:
    def __init__(self) -> None:
        self.updates: list[ProgressUpdate] = []

    def update_progress(self, reconstruction_id: UUID, update: ProgressUpdate) -> Coroutine[None, None, None]:
        self.updates.append(update)

        async def recorded() -> None:
            pass

        return recorded()


class StubS3Client:
    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}


@pytest.fixture()
def sequencer(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("LEASE_SERVER_URL", "http://lease-server:8000")
    monkeypatch.setenv("CAPTURES_BUCKET", "captures")
    monkeypatch.setenv("RECONSTRUCTIONS_BUCKET", "reconstructions")
    monkeypatch.setenv("RECONSTRUCTOR_SHA", "test-sha")
    return import_module("reconstructor.sequencer")


def test_live_scans_declare_every_stage_in_phase_order_with_derived_offsets(
    sequencer: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_stub_pipeline(
        monkeypatch,
        sequencer,
        tmp_path,
        {CANONICAL_SHARD_PREFIX: PARTIAL_CANONICALIZATION_OUTCOME},
    )
    monkeypatch.setattr(sequencer, "CANONICAL_SHARD_SIZE", 2)
    flusher = RecordingApi()

    metrics = _run(sequencer, flusher, tmp_path)

    assert _declared(flusher) == [
        (ReconstructionPhase.CANONICALIZING_IMAGES, 5, 2),
        (ReconstructionPhase.EXTRACTING_FEATURES, 5, 0),
        (ReconstructionPhase.TRAINING_OPQ_MATRIX, 1, 0),
        (ReconstructionPhase.TRAINING_PRODUCT_QUANTIZER, 1, 0),
        (ReconstructionPhase.MATCHING_FEATURES, STUB_PAIR_COUNT, 0),
        (ReconstructionPhase.VERIFYING_GEOMETRY, 1, 0),
        (ReconstructionPhase.RECONSTRUCTING, 1, 0),
    ]
    assert calls == [
        "prepare",
        "canonicalization",
        "extraction",
        "pairs",
        "opq_training",
        "pq_training",
        "matching",
        "database",
        "verification",
        "reconstruction",
        "drain",
    ]
    assert metrics.successful is False


def test_done_scans_still_run_every_stage_and_declare_only_reconstruction(
    sequencer: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = _install_stub_pipeline(
        monkeypatch,
        sequencer,
        tmp_path,
        {
            CANONICAL_SHARD_PREFIX: DONE_OUTCOME,
            FEATURE_SHARD_PREFIX: DONE_OUTCOME,
            OPQ_SHARD_PREFIX: DONE_OUTCOME,
            PQ_SHARD_PREFIX: DONE_OUTCOME,
            MATCH_SHARD_PREFIX: DONE_OUTCOME,
            VERIFICATION_SHARD_PREFIX: DONE_OUTCOME,
        },
    )
    flusher = RecordingApi()

    _run(sequencer, flusher, tmp_path)

    assert _declared(flusher) == [(ReconstructionPhase.RECONSTRUCTING, 1, 0)]
    assert calls == [
        "prepare",
        "canonicalization",
        "extraction",
        "pairs",
        "opq_training",
        "pq_training",
        "matching",
        "database",
        "verification",
        "reconstruction",
        "drain",
    ]


def test_mixed_scans_declare_only_the_live_stages(
    sequencer: ModuleType, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _install_stub_pipeline(
        monkeypatch,
        sequencer,
        tmp_path,
        {
            CANONICAL_SHARD_PREFIX: DONE_OUTCOME,
            FEATURE_SHARD_PREFIX: FRESH_OUTCOME,
            OPQ_SHARD_PREFIX: DONE_OUTCOME,
            PQ_SHARD_PREFIX: FRESH_OUTCOME,
            MATCH_SHARD_PREFIX: DONE_OUTCOME,
            VERIFICATION_SHARD_PREFIX: FRESH_OUTCOME,
        },
    )
    flusher = RecordingApi()

    _run(sequencer, flusher, tmp_path)

    assert _declared(flusher) == [
        (ReconstructionPhase.EXTRACTING_FEATURES, 5, 0),
        (ReconstructionPhase.TRAINING_PRODUCT_QUANTIZER, 1, 0),
        (ReconstructionPhase.VERIFYING_GEOMETRY, 1, 0),
        (ReconstructionPhase.RECONSTRUCTING, 1, 0),
    ]


def _install_stub_pipeline(
    monkeypatch: pytest.MonkeyPatch,
    sequencer: ModuleType,
    tmp_path: Path,
    overrides: dict[str, ShardOutcome],
) -> list[str]:
    outcomes = {
        CANONICAL_SHARD_PREFIX: FRESH_OUTCOME,
        FEATURE_SHARD_PREFIX: FRESH_OUTCOME,
        OPQ_SHARD_PREFIX: FRESH_OUTCOME,
        PQ_SHARD_PREFIX: FRESH_OUTCOME,
        MATCH_SHARD_PREFIX: FRESH_OUTCOME,
        VERIFICATION_SHARD_PREFIX: FRESH_OUTCOME,
    }
    outcomes.update(overrides)
    calls: list[str] = []
    monkeypatch.setattr(sequencer, "prepare_capture", partial(_stub_prepare, calls, tmp_path))
    monkeypatch.setattr(JobContext, "scan_shards", lambda _self, shard_prefix, _total_shards: outcomes[shard_prefix])
    monkeypatch.setattr(
        sequencer, "canonicalize_images", lambda _context, _prepared, _outcome: calls.append("canonicalization")
    )
    monkeypatch.setattr(sequencer, "extract_features", lambda _context, _prepared, _outcome: calls.append("extraction"))
    monkeypatch.setattr(sequencer, "generate_pairs", partial(_stub_generate_pairs, calls))
    monkeypatch.setattr(
        sequencer, "train_opq_matrix", lambda _context, _features, _outcome: calls.append("opq_training")
    )
    monkeypatch.setattr(
        sequencer,
        "train_product_quantizer",
        lambda _context, _features, _compression, _outcome: calls.append("pq_training"),
    )
    monkeypatch.setattr(
        sequencer, "match_features", lambda _context, _features, _pairs, _outcome: calls.append("matching")
    )
    monkeypatch.setattr(sequencer, "build_colmap_database", partial(_stub_build_colmap_database, calls, tmp_path))
    monkeypatch.setattr(
        sequencer,
        "verify_geometry",
        lambda _context, _prepared, _build, _pairs, _matches, _outcome, _verification_shards: calls.append(
            "verification"
        ),
    )
    monkeypatch.setattr(sequencer, "reconstruct", lambda _context, _prepared, _build: calls.append("reconstruction"))
    monkeypatch.setattr(sequencer, "drain", lambda _uploader: calls.append("drain") or True)
    return calls


def _stub_prepare(calls: list[str], tmp_path: Path, context: JobContext) -> PreparedCapture:
    calls.append("prepare")
    options = ReconstructionOptions()
    return PreparedCapture(
        capture_session_directory=tmp_path,
        rigs={},
        options=OptionsBuilder(options, is_multi_camera_capture=False),
        image_list=[(f"rig0/camera0/100{index}.jpg", CAMERA_CONFIG) for index in range(5)],
    )


def _stub_generate_pairs(
    calls: list[str], context: JobContext, prepared: PreparedCapture, features: Features
) -> list[Pair]:
    calls.append("pairs")
    return [
        Pair(image_a="rig0/camera0/1000.jpg", image_b="rig0/camera0/1001.jpg", source=PairSource.SEQUENTIAL),
        Pair(image_a="rig0/camera0/1001.jpg", image_b="rig0/camera0/1002.jpg", source=PairSource.SEQUENTIAL),
        Pair(image_a="rig0/camera0/1000.jpg", image_b="rig0/camera0/1002.jpg", source=PairSource.SEQUENTIAL),
    ]


def _stub_build_colmap_database(
    calls: list[str], tmp_path: Path, context: JobContext, prepared: PreparedCapture, features: Features
) -> DatabaseBuild:
    calls.append("database")
    return DatabaseBuild(
        colmap_db_path=tmp_path / "database.db",
        colmap_image_ids={"rig0/camera0/1000.jpg": 1},
        constant_rigs=set(),
    )


def _run(sequencer: ModuleType, flusher: RecordingApi, tmp_path: Path) -> ReconstructionMetrics:
    publisher = PublisherState(
        api=flusher,
        loop=new_event_loop(),
        reconstruction_id=uuid4(),
        lease_attempt=1,
    )
    options = ReconstructionOptions()
    uploader = UploaderState(
        s3_client=StubS3Client(),
        bucket="reconstructions",
        reconstruction_id=uuid4(),
        pipeline_version="test-sha",
        options_hash=compute_options_hash(options),
    )
    return sequencer.run_reconstruction(uuid4(), options, publisher, uploader)


def _declared(flusher: RecordingApi) -> list[tuple[ReconstructionPhase, int | None, int | None]]:
    return [(update.phase, update.progress_total, update.progress_current) for update in flusher.updates]
