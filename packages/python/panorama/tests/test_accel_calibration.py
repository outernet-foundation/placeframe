"""The six-sided accelerometer calibration, against a sensor whose gain and bias are known."""

from __future__ import annotations

from pathlib import Path

import numpy as np
import pytest

from panorama import accel_calibration as ac
from panorama.motion import STANDARD_GRAVITY, Imu

GAIN = np.array([0.98, 0.977, 0.979])
BIAS = np.array([0.02, -0.03, 0.05])
SIDE_UP = [(0, -1, 0), (0, 1, 0), (-1, 0, 0), (1, 0, 0), (0, 0, 1), (0, 0, -1)]


def _recording(sides: list[tuple[int, int, int]], rest_s: float = 8.0) -> Imu:
    """Rests a few degrees off square, with a second of handling after each."""
    rng = np.random.default_rng(1)
    accel, gyro = [], []
    for side in sides:
        direction = np.array(side, dtype=float) + rng.normal(0, 0.04, 3)
        true = STANDARD_GRAVITY * direction / np.linalg.norm(direction)
        n = int(rest_s * 1000)
        accel.append(true / GAIN + BIAS + rng.normal(0, 0.011, (n, 3)))
        gyro.append(np.radians([0.1, -0.1, 0.05]) + rng.normal(0, np.radians(0.15), (n, 3)))
        accel.append(rng.normal(0, 6, (1000, 3)))
        gyro.append(rng.normal(0, 2, (1000, 3)))
    samples = np.vstack(accel)
    return Imu(np.arange(len(samples)) * 1e-3 + 50.0, samples, np.vstack(gyro))


def test_gain_and_bias_are_recovered_from_six_sides() -> None:
    calibration, report = ac.calibrate(_recording(SIDE_UP), "camera")
    np.testing.assert_allclose(calibration.gain, GAIN, atol=2e-4)
    np.testing.assert_allclose(calibration.bias, BIAS, atol=2e-3)
    rests = report["rests"]
    assert isinstance(rests, list)
    assert [rest["side"] for rest in rests] == ["-y", "+y", "-x", "+x", "+z", "-z"]


def test_the_order_and_repeats_of_the_sides_do_not_matter() -> None:
    calibration, _ = ac.calibrate(_recording([*reversed(SIDE_UP), SIDE_UP[0], SIDE_UP[0]]), "camera")
    np.testing.assert_allclose(calibration.gain, GAIN, atol=2e-4)


def test_a_missing_side_is_named() -> None:
    with pytest.raises(ValueError, match=r"along \+y"):
        ac.calibrate(_recording([side for side in SIDE_UP if side != (0, 1, 0)]), "camera")


def test_a_rest_too_short_to_trust_is_not_used() -> None:
    with pytest.raises(ValueError, match="did not rest still"):
        ac.calibrate(_recording(SIDE_UP, rest_s=2.0), "camera")


def test_applying_it_gives_gravitys_length_on_every_side() -> None:
    imu = _recording(SIDE_UP)
    calibration, _ = ac.calibrate(imu, "camera")
    for rest in ac.find_rests(calibration.apply(imu)):
        assert np.linalg.norm(rest.accel) == pytest.approx(STANDARD_GRAVITY, abs=1e-3)


def test_the_file_round_trips_and_a_bad_one_is_refused(tmp_path: Path) -> None:
    import json

    path = tmp_path / "accel.json"
    path.write_text(json.dumps(ac.AccelCalibration("camera", GAIN, BIAS).record()))
    back = ac.AccelCalibration.load(path)
    assert back.calibration_id == "camera"
    np.testing.assert_array_equal(back.gain, GAIN)
    path.write_text("{}")
    with pytest.raises(ValueError, match="not an accelerometer calibration"):
        ac.AccelCalibration.load(path)
