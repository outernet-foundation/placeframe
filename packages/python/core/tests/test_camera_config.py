from __future__ import annotations

from placeframe_core.camera_config import CameraConfig
from placeframe_core.image_preprocess import canonical_colmap_camera


def test_payload_without_distortion_keys_validates_with_zeros() -> None:
    camera = CameraConfig.model_validate(_payload())

    assert camera.k1 == 0.0
    assert camera.k2 == 0.0
    assert camera.p1 == 0.0
    assert camera.p2 == 0.0


def test_payload_with_distortion_round_trips() -> None:
    camera = CameraConfig.model_validate(_payload(k1=-0.1, k2=0.02, p1=3e-4, p2=-5e-4))

    round_tripped = CameraConfig.model_validate(camera.model_dump())

    assert round_tripped == camera
    assert round_tripped.k1 == -0.1
    assert round_tripped.k2 == 0.02
    assert round_tripped.p1 == 3e-4
    assert round_tripped.p2 == -5e-4


def test_canonical_colmap_camera_scales_intrinsics_and_passes_distortion_through() -> None:
    camera = CameraConfig.model_validate(_payload(k1=-0.1, k2=0.02, p1=3e-4, p2=-5e-4))

    width, height, model, params = canonical_colmap_camera(camera)

    assert (width, height) == (1024, 2048)
    assert model == "OPENCV"
    assert params == [800.0, 820.0, 512.0, 1024.0, -0.1, 0.02, 3e-4, -5e-4]


def test_canonical_colmap_camera_selects_pinhole_when_distortion_is_zero() -> None:
    camera = CameraConfig.model_validate(_payload())

    width, height, model, params = canonical_colmap_camera(camera)

    assert (width, height) == (1024, 2048)
    assert model == "PINHOLE"
    assert params == [800.0, 820.0, 512.0, 1024.0]


def test_canonical_colmap_camera_selects_opencv_with_all_eight_params() -> None:
    camera = CameraConfig.model_validate(_payload(k2=0.02))

    _, _, model, params = canonical_colmap_camera(camera)

    assert model == "OPENCV"
    assert params == [800.0, 820.0, 512.0, 1024.0, 0.0, 0.02, 0.0, 0.0]


def _payload(**overrides: float) -> dict[str, int | float | str]:
    payload: dict[str, int | float | str] = {
        "width": 512,
        "height": 1024,
        "orientation": "TOP_LEFT",
        "fx": 400.0,
        "fy": 410.0,
        "cx": 256.0,
        "cy": 512.0,
    }
    payload.update(overrides)
    return payload
