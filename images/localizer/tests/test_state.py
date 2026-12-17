from __future__ import annotations

from base64 import b64encode
from json import dumps
from uuid import UUID, uuid4

import pytest

from src.settings import Settings
from src.state import (
    CorrespondenceHistory,
    HistoryFrame,
    HypothesisState,
    TrackerState,
    TrackedState,
    decode_bundle,
    encode_seed,
)


def _settings() -> Settings:
    return Settings.model_construct()


def _state(reconstruction_id: UUID) -> TrackedState:
    return TrackedState(
        reconstruction_id=reconstruction_id,
        last_request_epoch_seconds=1000.0,
        tracker=TrackerState(
            hypotheses=[
                HypothesisState(
                    alignment_translation=[0.0, 0.0, 1.0],
                    alignment_rotation_rotvec=[0.1, 0.0, 0.0],
                    variance=0.25,
                    probability=0.5,
                    fixes=3,
                    streak=2,
                    strongest=12.0,
                    last_fix_epoch_seconds=None,
                    reanchoring=False,
                )
            ],
            unknown=0.5,
            last_reported_pose_translation=[1.0, 2.0, 3.0],
            last_reported_pose_rotation_rotvec=[0.0, 0.0, 0.0],
            gap_end_epoch_seconds=None,
            agreed=4,
            disagreed=1,
            jumps=0,
            switches=1,
            held=0,
        ),
        history=CorrespondenceHistory(
            frames=[
                HistoryFrame(
                    head_pose_translation=[1.0, 2.0, 3.0],
                    head_pose_rotation_rotvec=[0.0, 0.0, 0.0],
                    width=1920,
                    height=1080,
                    pair_count=1,
                )
            ],
            pairs=[[10.0, 20.0, 0.0, 1.0, 2.0]],
        ),
    )


def _bundle(state: TrackedState) -> str:
    return b64encode(state.model_dump_json().encode()).decode()


def test_missing_bundle_yields_none() -> None:
    assert decode_bundle(None, uuid4(), _settings()) is None


def test_invalid_base64_yields_none() -> None:
    assert decode_bundle("!!!not base64!!!", uuid4(), _settings()) is None


def test_garbage_bytes_yield_none() -> None:
    garbage = b64encode(b"\x00\x01\xffnot json at all").decode()

    assert decode_bundle(garbage, uuid4(), _settings()) is None


def test_seed_round_trips() -> None:
    reconstruction_id = uuid4()
    settings = _settings()

    decoded = decode_bundle(encode_seed(reconstruction_id, settings), reconstruction_id, settings)

    assert decoded == TrackedState(
        reconstruction_id=reconstruction_id,
        last_request_epoch_seconds=0.0,
        tracker=TrackerState(
            hypotheses=[],
            unknown=1.0,
            last_reported_pose_translation=None,
            last_reported_pose_rotation_rotvec=None,
            gap_end_epoch_seconds=None,
            agreed=0,
            disagreed=0,
            jumps=0,
            switches=0,
            held=0,
        ),
        history=CorrespondenceHistory(frames=[], pairs=[]),
    )


def test_seed_encodes_well_under_byte_cap() -> None:
    settings = _settings()
    bundle = encode_seed(uuid4(), settings)

    assert len(bundle) < settings.state_bundle_max_bytes


def test_wrong_schema_version_yields_none() -> None:
    reconstruction_id = uuid4()
    state = _state(reconstruction_id).model_copy(update={"schema_version": 2})

    assert decode_bundle(_bundle(state), reconstruction_id, _settings()) is None


def test_wrong_map_id_yields_none() -> None:
    state = _state(uuid4())

    assert decode_bundle(_bundle(state), uuid4(), _settings()) is None


def test_hypotheses_over_cap_yield_none() -> None:
    reconstruction_id = uuid4()
    dumped = _state(reconstruction_id).model_dump()
    dumped["tracker"]["hypotheses"] = [dumped["tracker"]["hypotheses"][0]] * 9
    oversized = TrackedState.model_validate(dumped)

    assert decode_bundle(_bundle(oversized), reconstruction_id, _settings()) is None


def test_pairs_over_cap_yield_none() -> None:
    reconstruction_id = uuid4()
    dumped = _state(reconstruction_id).model_dump()
    dumped["history"]["pairs"] = [[0.0, 1.0, 2.0, 3.0, 4.0]] * 2001
    oversized = TrackedState.model_validate(dumped)

    assert decode_bundle(_bundle(oversized), reconstruction_id, _settings()) is None


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_non_finite_floats_yield_none(value: float) -> None:
    reconstruction_id = uuid4()
    dumped = _state(reconstruction_id).model_dump(mode="json")
    dumped["last_request_epoch_seconds"] = value
    bundle = b64encode(dumps(dumped).encode()).decode()

    assert decode_bundle(bundle, reconstruction_id, _settings()) is None


def test_decoded_bytes_over_cap_yield_none() -> None:
    reconstruction_id = uuid4()
    bundle = encode_seed(reconstruction_id, _settings())
    settings = Settings.model_construct(state_bundle_max_bytes=16)

    assert decode_bundle(bundle, reconstruction_id, settings) is None
