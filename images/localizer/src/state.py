from __future__ import annotations

import logging
from base64 import b64decode, b64encode
from math import isfinite
from uuid import UUID

from pydantic import BaseModel

from .settings import Settings

logger = logging.getLogger(__name__)

type JsonValue = bool | int | float | str | list[JsonValue] | dict[str, JsonValue] | None


class HypothesisState(BaseModel):
    alignment_translation: list[float]
    alignment_rotation_rotvec: list[float]
    variance: float
    probability: float
    fixes: int
    streak: int
    strongest: float
    last_fix_epoch_seconds: float | None
    reanchoring: bool


class HistoryFrame(BaseModel):
    head_pose_translation: list[float]
    head_pose_rotation_rotvec: list[float]
    width: int
    height: int
    pair_count: int


class TrackerState(BaseModel):
    hypotheses: list[HypothesisState]
    unknown: float
    last_reported_pose_translation: list[float] | None
    last_reported_pose_rotation_rotvec: list[float] | None
    gap_end_epoch_seconds: float | None
    agreed: int
    disagreed: int
    jumps: int
    switches: int
    held: int


class CorrespondenceHistory(BaseModel):
    frames: list[HistoryFrame]
    pairs: list[list[float]]
    last_fit_pair_count: int = 0


class TrackedState(BaseModel):
    schema_version: int = 1
    reconstruction_id: UUID
    last_request_epoch_seconds: float
    tracker: TrackerState
    history: CorrespondenceHistory


def decode_bundle(raw: str | None, reconstruction_id: UUID, settings: Settings) -> TrackedState | None:
    if raw is None:
        return None

    try:
        decoded = b64decode(raw)
    except ValueError:
        logger.info("state bundle is not valid base64 so the localizer falls back to no history")
        return None

    if len(decoded) > settings.state_bundle_max_bytes:
        logger.info(
            "state bundle decoded to %d bytes over the %d-byte cap so the localizer falls back to no history",
            len(decoded),
            settings.state_bundle_max_bytes,
        )
        return None

    try:
        state = TrackedState.model_validate_json(decoded)
    except ValueError:
        logger.info("state bundle failed schema validation so the localizer falls back to no history")
        return None

    if state.schema_version != 1:
        logger.info(
            "state bundle schema version %d is not 1 so the localizer falls back to no history",
            state.schema_version,
        )
        return None

    if state.reconstruction_id != reconstruction_id:
        logger.info(
            "state bundle names reconstruction %s but the request names %s so the localizer falls back to no history",
            state.reconstruction_id,
            reconstruction_id,
        )
        return None

    if (
        len(state.tracker.hypotheses) > settings.max_hypotheses
        or len(state.history.pairs) > settings.max_correspondence_pairs
    ):
        logger.info(
            "state bundle holds %d hypotheses or %d pairs over the caps so the localizer falls back to no history",
            len(state.tracker.hypotheses),
            len(state.history.pairs),
        )
        return None

    if not _floats_finite(state.model_dump(mode="json")):
        logger.info("state bundle holds non-finite floats so the localizer falls back to no history")
        return None

    return state


def encode_seed(reconstruction_id: UUID, settings: Settings) -> str:
    return encode_state(seed_state(reconstruction_id), settings)


def encode_state(state: TrackedState, settings: Settings) -> str:
    bundle = b64encode(state.model_dump_json().encode()).decode()
    assert len(bundle) <= settings.state_bundle_max_bytes, "encoded bundle exceeds state_bundle_max_bytes"
    return bundle


def seed_state(reconstruction_id: UUID) -> TrackedState:
    return TrackedState(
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


def _floats_finite(value: JsonValue) -> bool:
    if isinstance(value, float):
        return isfinite(value)
    if isinstance(value, list):
        return all(_floats_finite(item) for item in value)
    if isinstance(value, dict):
        return all(_floats_finite(item) for item in value.values())
    if isinstance(value, bool):
        return True
    if isinstance(value, int):
        return True
    if isinstance(value, str):
        return True
    return value is None
