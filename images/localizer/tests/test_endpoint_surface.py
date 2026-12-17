from __future__ import annotations

from functools import partial
from json import dumps
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from litestar.testing import TestClient
from placeframe_core.axis_convention import AxisConvention
from placeframe_core.calibration import CalibrationArtifact
from placeframe_core.camera_config import CameraConfig
from placeframe_core.localization_metrics import CalibrationEstimate, LocalizationMetrics
from placeframe_core.transform import Float3, Float4, Transform

from src import main
from src import localize as localize_module
from src.settings import Settings
from src.state import TrackedState, decode_bundle, seed_state

GATE_MIN = 0.5
COVARIANCE = [[1.0, 2.0], [3.0, 4.0]]


def test_pose_presence_selects_the_arm(monkeypatch: pytest.MonkeyPatch) -> None:
    id = uuid4()
    _patch_surface(monkeypatch, [id], (_transform(), _metrics(0.0)))

    with TestClient(app=main.app) as client:
        single_frame = _post_localization(client, [id]).json()[0]
        tracked = _post_localization(client, [id], vio_pose=_transform()).json()[0]

    assert single_frame["transform"] is None
    assert single_frame["metrics"] is not None
    assert single_frame["state_bundle"]
    assert tracked["transform"] is not None
    assert tracked["metrics"] is not None
    assert tracked["calibration_estimate"] is None
    assert tracked["state_bundle"]


def test_gate_refusal_returns_a_null_entry_that_keeps_the_metrics(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    id = uuid4()
    _patch_surface(monkeypatch, [id], (_transform(), _metrics(0.0)))

    with TestClient(app=main.app) as client:
        response = _post_localization(client, [id])

    assert response.status_code == 201
    entry = response.json()[0]
    assert entry["id"] == str(id)
    assert entry["transform"] is None
    assert entry["metrics"]["num_inliers"] == 100
    assert entry["state_bundle"]


def test_pipeline_failure_returns_a_null_entry_without_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    id = uuid4()
    _patch_surface(monkeypatch, [id], (None, None))

    with TestClient(app=main.app) as client:
        response = _post_localization(client, [id])

    assert response.status_code == 201
    entry = response.json()[0]
    assert entry["transform"] is None
    assert entry["metrics"] is None
    assert entry["state_bundle"]


def test_every_requested_reconstruction_yields_one_entry_with_a_seed_bundle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    failed_id = uuid4()
    succeeded_id = uuid4()
    settings = Settings.model_construct()

    monkeypatch.setattr(localize_module, "localize_image_against_reconstruction", partial(_pipeline_by_id, failed_id))
    monkeypatch.setattr(main, "calibration", SimpleNamespace(loose_min=GATE_MIN, tight_min=GATE_MIN))
    monkeypatch.setattr(main, "_maps", {id: SimpleNamespace(reconstruction_id=id) for id in [failed_id, succeeded_id]})

    with TestClient(app=main.app) as client:
        response = _post_localization(client, [failed_id, succeeded_id])

    assert response.status_code == 201
    entries = response.json()
    assert [entry["id"] for entry in entries] == [str(failed_id), str(succeeded_id)]
    assert entries[0]["transform"] is None
    assert entries[1]["transform"] is not None

    for entry in entries:
        assert entry["state_bundle"]
        decoded = decode_bundle(entry["state_bundle"], UUID(entry["id"]), settings)
        assert decoded is not None
        assert decoded.reconstruction_id == UUID(entry["id"])
        assert decoded.tracker.hypotheses == []


def test_garbage_bundle_falls_back_without_a_500(monkeypatch: pytest.MonkeyPatch) -> None:
    id = uuid4()
    decoded_bundles: list[TrackedState | None] = []
    _patch_surface(monkeypatch, [id], (_transform(), _metrics(0.9)))
    monkeypatch.setattr(localize_module, "localize_frame", partial(_recording_localize_frame, decoded_bundles))

    with TestClient(app=main.app) as client:
        response = _post_localization(client, [id], vio_pose=_transform(), state_bundle="!!!not-base64!!!")

    assert response.status_code == 201
    assert decoded_bundles == [None]
    entry = response.json()[0]
    assert entry["transform"] is not None
    settings = Settings.model_construct()
    assert decode_bundle(entry["state_bundle"], id, settings) is not None


def test_the_tracked_arm_requires_exactly_one_reconstruction_id(monkeypatch: pytest.MonkeyPatch) -> None:
    id = uuid4()
    _patch_surface(monkeypatch, [id], (_transform(), _metrics(0.9)))

    with TestClient(app=main.app) as client:
        zero_ids = _post_localization(client, [], vio_pose=_transform())
        two_ids = _post_localization(client, [uuid4(), uuid4()], vio_pose=_transform())

    assert zero_ids.status_code == 422
    assert two_ids.status_code == 422


def test_diagnostics_levels_strip_the_tracked_entry_metrics(monkeypatch: pytest.MonkeyPatch) -> None:
    id = uuid4()
    _patch_surface(monkeypatch, [id], (_transform(), _metrics(0.9)))

    with TestClient(app=main.app) as client:
        default_level = _post_localization(client, [id], vio_pose=_transform()).json()[0]
        summary = _post_localization(client, [id], vio_pose=_transform(), diagnostics="summary").json()[0]
        full = _post_localization(client, [id], vio_pose=_transform(), diagnostics="full").json()[0]

    assert default_level["metrics"]["measurement_covariance"] is None
    assert default_level["metrics"]["pnp_covariance"] is None
    assert default_level["metrics"]["hypothesis_count"] is None
    assert default_level["metrics"]["hypothesis_probability"] is None
    assert summary["metrics"]["measurement_covariance"] is None
    assert summary["metrics"]["pnp_covariance"] is None
    assert summary["metrics"]["hypothesis_count"] == 2
    assert summary["metrics"]["hypothesis_probability"] == 0.5
    assert full["metrics"]["measurement_covariance"] == COVARIANCE
    assert full["metrics"]["pnp_covariance"] == COVARIANCE
    assert full["metrics"]["hypothesis_count"] == 2
    assert full["metrics"]["hypothesis_probability"] == 0.5


def test_the_single_frame_arm_strips_diagnostics_by_default(monkeypatch: pytest.MonkeyPatch) -> None:
    id = uuid4()
    _patch_surface(monkeypatch, [id], (_transform(), _metrics(0.9)))

    with TestClient(app=main.app) as client:
        entry = _post_localization(client, [id]).json()[0]

    assert entry["metrics"]["num_inliers"] == 100
    assert entry["metrics"]["measurement_covariance"] is None
    assert entry["metrics"]["pnp_covariance"] is None
    assert entry["metrics"]["hypothesis_count"] is None
    assert entry["metrics"]["hypothesis_probability"] is None


def test_the_estimate_echo_passes_through_clamped(monkeypatch: pytest.MonkeyPatch) -> None:
    id = uuid4()
    echo = dumps(_estimate(600).model_dump())
    _patch_surface(monkeypatch, [id], (_transform(), _metrics(0.9)))

    with TestClient(app=main.app) as client:
        tracked = _post_localization(client, [id], vio_pose=_transform(), calibration_estimate=echo).json()[0]
        single_frame = _post_localization(client, [id], calibration_estimate=echo).json()[0]
        clamped_high = _post_localization(
            client, [id], vio_pose=_transform(), calibration_estimate=dumps(_estimate(10**12).model_dump())
        ).json()[0]
        clamped_low = _post_localization(
            client, [id], vio_pose=_transform(), calibration_estimate=dumps(_estimate(-7).model_dump())
        ).json()[0]

    for entry in [tracked, single_frame]:
        assert entry["calibration_estimate"] == _estimate(600).model_dump()
    assert clamped_high["calibration_estimate"]["sample_count"] == 10**9
    assert clamped_low["calibration_estimate"]["sample_count"] == 0


def test_a_garbage_estimate_echo_becomes_no_estimate(monkeypatch: pytest.MonkeyPatch) -> None:
    id = uuid4()
    _patch_surface(monkeypatch, [id], (_transform(), _metrics(0.9)))

    with TestClient(app=main.app) as client:
        malformed_json = _post_localization(client, [id], vio_pose=_transform(), calibration_estimate="not-json")
        wrong_shape = _post_localization(
            client, [id], vio_pose=_transform(), calibration_estimate=dumps({"sample_count": 5})
        )

    assert malformed_json.status_code == 201
    assert malformed_json.json()[0]["calibration_estimate"] is None
    assert wrong_shape.status_code == 201
    assert wrong_shape.json()[0]["calibration_estimate"] is None


def _estimate(sample_count: int) -> CalibrationEstimate:
    return CalibrationEstimate(
        camera_config=CameraConfig(
            width=640,
            height=480,
            orientation="TOP_LEFT",
            fx=500.0,
            fy=500.0,
            cx=320.0,
            cy=240.0,
        ),
        head_from_camera_pose=_transform(),
        held_out_residual=1.0,
        sample_count=sample_count,
    )


def _transform() -> Transform:
    return Transform(
        translation=Float3(x=1.0, y=2.0, z=3.0),
        rotation=Float4(x=0.0, y=0.0, z=0.0, w=1.0),
    )


def _metrics(confidence: float) -> LocalizationMetrics:
    return LocalizationMetrics(
        inlier_ratio=0.5,
        reprojection_error_median=1.0,
        num_inliers=100,
        num_correspondences=200,
        num_matches=300,
        inlier_coverage=0.4,
        confidence_tight=confidence,
        confidence_loose=confidence,
        confidence_is_calibrated=True,
        hypothesis_count=2,
        hypothesis_probability=0.5,
        measurement_covariance=COVARIANCE,
        pnp_covariance=COVARIANCE,
        pipeline_version="test",
    )


def _patch_surface(
    monkeypatch: pytest.MonkeyPatch,
    ids: list[UUID],
    result: tuple[Transform | None, LocalizationMetrics | None],
) -> None:
    monkeypatch.setattr(localize_module, "localize_image_against_reconstruction", lambda *_args, **_kwargs: result)
    monkeypatch.setattr(
        localize_module,
        "localize_frame",
        lambda map, *_args, **_kwargs: (result[0], result[1], seed_state(map.reconstruction_id), None),
    )
    monkeypatch.setattr(main, "calibration", SimpleNamespace(loose_min=GATE_MIN, tight_min=GATE_MIN))
    monkeypatch.setattr(main, "_maps", {id: SimpleNamespace(reconstruction_id=id) for id in ids})


def _post_localization(
    client: TestClient,
    ids: list[UUID],
    vio_pose: Transform | None = None,
    state_bundle: str | None = None,
    retrieval_top_k: int | None = None,
    ransac_threshold: float | None = None,
    calibration_estimate: str | None = None,
    diagnostics: str | None = None,
):
    data = {
        "reconstruction_ids": dumps([str(id) for id in ids]),
        "metrics": dumps({str(id): {} for id in ids}),
        "camera_config": dumps({
            "width": 640,
            "height": 480,
            "orientation": "TOP_LEFT",
            "fx": 500.0,
            "fy": 500.0,
            "cx": 320.0,
            "cy": 240.0,
        }),
        "axis_convention": "UNITY",
    }
    if vio_pose is not None:
        data["vio_pose"] = dumps(vio_pose.model_dump())
    if state_bundle is not None:
        data["state_bundle"] = state_bundle
    if retrieval_top_k is not None:
        data["retrieval_top_k"] = str(retrieval_top_k)
    if ransac_threshold is not None:
        data["ransac_threshold"] = str(ransac_threshold)
    if calibration_estimate is not None:
        data["calibration_estimate"] = calibration_estimate
    if diagnostics is not None:
        data["diagnostics"] = diagnostics

    return client.post("/localization", data=data, files={"image": ("frame.jpg", b"image-bytes", "image/jpeg")})


def _recording_localize_frame(
    decoded_bundles: list[TrackedState | None],
    map: SimpleNamespace,
    camera_config: CameraConfig,
    axis_convention: AxisConvention,
    image_bytes: bytes,
    vio_pose: Transform | None,
    bundle: TrackedState | None,
    pipeline_version: str,
    calibration: CalibrationArtifact,
) -> tuple[Transform | None, LocalizationMetrics | None, TrackedState, CalibrationEstimate | None]:
    decoded_bundles.append(bundle)
    return _transform(), _metrics(0.9), seed_state(map.reconstruction_id), None


def _pipeline_by_id(
    failed_id: UUID,
    map: SimpleNamespace,
    camera: CameraConfig,
    axis_convention: AxisConvention,
    image_buffer: bytes,
    retrieval_top_k: int | None,
    ransac_threshold: float | None,
    pipeline_version: str,
    calibration: CalibrationArtifact,
) -> tuple[Transform | None, LocalizationMetrics | None]:
    if map.reconstruction_id == failed_id:
        return None, None
    return _transform(), _metrics(0.9)
