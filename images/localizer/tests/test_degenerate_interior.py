from __future__ import annotations

from functools import partial
from types import SimpleNamespace
from uuid import UUID, uuid4

import pytest
from placeframe_core.axis_convention import AxisConvention
from placeframe_core.calibration import CalibrationArtifact
from placeframe_core.camera_config import CameraConfig
from placeframe_core.localization_metrics import LocalizationMetrics
from placeframe_core.transform import Float3, Float4, Transform

from src import localize as localize_module
from src.localize import localize_frame
from src.state import seed_state


def _map(reconstruction_id: UUID) -> SimpleNamespace:
    return SimpleNamespace(reconstruction_id=reconstruction_id)


def _camera() -> CameraConfig:
    return CameraConfig(width=640, height=480, orientation="TOP_LEFT", fx=500.0, fy=500.0, cx=320.0, cy=240.0)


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
        pipeline_version="test",
    )


def _calibration() -> CalibrationArtifact:
    return CalibrationArtifact.model_construct()


def _match_stages_returns(
    map: SimpleNamespace,
    camera: CameraConfig,
    image_buffer: bytes,
    retrieval_top_k: int | None,
) -> object:
    return SimpleNamespace()


def _pose_from_matches_returns(
    result: tuple[Transform | None, LocalizationMetrics | None],
    map: SimpleNamespace,
    camera: CameraConfig,
    axis_convention: AxisConvention,
    match_data: object,
    ransac_threshold: float | None,
    pipeline_version: str,
    calibration: CalibrationArtifact,
) -> tuple[Transform | None, LocalizationMetrics | None]:
    return result


def _patch_stages(
    monkeypatch: pytest.MonkeyPatch,
    result: tuple[Transform | None, LocalizationMetrics | None],
) -> None:
    monkeypatch.setattr(localize_module, "_match_stages", _match_stages_returns)
    monkeypatch.setattr(localize_module, "_pose_from_matches", partial(_pose_from_matches_returns, result))


def test_success_returns_winner_metrics_seed_bundle_and_no_estimate(monkeypatch: pytest.MonkeyPatch) -> None:
    reconstruction_id = uuid4()
    transform = _transform()
    metrics = _metrics(0.9)
    _patch_stages(monkeypatch, (transform, metrics))

    winner, returned_metrics, updated_bundle, estimate = localize_frame(
        _map(reconstruction_id), _camera(), AxisConvention.UNITY, b"image", None, None, "test", _calibration()
    )

    assert winner == transform
    assert returned_metrics == metrics
    assert updated_bundle == seed_state(reconstruction_id)
    assert estimate is None


def test_vio_pose_and_bundle_inputs_leave_the_outcome_unchanged(monkeypatch: pytest.MonkeyPatch) -> None:
    reconstruction_id = uuid4()
    transform = _transform()
    metrics = _metrics(0.9)
    _patch_stages(monkeypatch, (transform, metrics))

    winner, returned_metrics, updated_bundle, estimate = localize_frame(
        _map(reconstruction_id),
        _camera(),
        AxisConvention.UNITY,
        b"image",
        _transform(),
        seed_state(uuid4()),
        "test",
        _calibration(),
    )

    assert winner == transform
    assert returned_metrics == metrics
    assert updated_bundle == seed_state(reconstruction_id)
    assert estimate is None


def test_gate_refusing_metrics_still_return_the_winner(monkeypatch: pytest.MonkeyPatch) -> None:
    # Set the confidences to zero so they sit below every calibration gate minimum
    transform = _transform()
    metrics = _metrics(0.0)
    _patch_stages(monkeypatch, (transform, metrics))

    winner, returned_metrics, _updated_bundle, _estimate = localize_frame(
        _map(uuid4()), _camera(), AxisConvention.UNITY, b"image", None, None, "test", _calibration()
    )

    assert winner == transform
    assert returned_metrics == metrics


def test_pnp_failure_returns_none_winner_metrics_and_a_seed_bundle(monkeypatch: pytest.MonkeyPatch) -> None:
    reconstruction_id = uuid4()
    _patch_stages(monkeypatch, (None, None))

    winner, metrics, updated_bundle, estimate = localize_frame(
        _map(reconstruction_id), _camera(), AxisConvention.UNITY, b"image", None, None, "test", _calibration()
    )

    assert winner is None
    assert metrics is None
    assert updated_bundle == seed_state(reconstruction_id)
    assert estimate is None


def test_the_interior_passes_no_pipeline_parameters(monkeypatch: pytest.MonkeyPatch) -> None:
    forwarded_retrieval_top_k: list[int | None] = []
    forwarded_ransac_threshold: list[float | None] = []

    def _recording_match_stages(
        map: SimpleNamespace, camera: CameraConfig, image_buffer: bytes, retrieval_top_k: int | None
    ) -> object:
        forwarded_retrieval_top_k.append(retrieval_top_k)
        return SimpleNamespace()

    def _recording_pose_from_matches(
        map: SimpleNamespace,
        camera: CameraConfig,
        axis_convention: AxisConvention,
        match_data: object,
        ransac_threshold: float | None,
        pipeline_version: str,
        calibration: CalibrationArtifact,
    ) -> tuple[Transform | None, LocalizationMetrics | None]:
        forwarded_ransac_threshold.append(ransac_threshold)
        return _transform(), _metrics(0.9)

    monkeypatch.setattr(localize_module, "_match_stages", _recording_match_stages)
    monkeypatch.setattr(localize_module, "_pose_from_matches", _recording_pose_from_matches)

    localize_frame(_map(uuid4()), _camera(), AxisConvention.UNITY, b"image", None, None, "test", _calibration())

    assert forwarded_retrieval_top_k == [None]
    assert forwarded_ransac_threshold == [None]
