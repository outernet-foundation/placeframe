"""An accelerometer's gain and bias per axis, from resting the camera on each of its six sides.

At rest an accelerometer reads gravity and nothing else, so wherever the camera points the reading
should have gravity's length. With a gain and a bias per axis, true = gain * (raw - bias), six still
poses with a different side down each give the six numbers. Upright and upside-down readings of one
axis differ by twice the gain and average to the bias, which is why both ends of each axis are asked
for; the poses need not be level, since only the length of the reading is used.

This matters to imu_scale because gravity is some ten times the accelerations of a walk. The X4 this
was written for reads gravity 2-2.5% long. imu_scale's own constant bias can hide that while the
camera is held one way, at the cost of a map scale up to ~10% long, and cannot when it is held two
ways in one walk: the error follows whichever axis is down, and the scale then appears to drift.

Six numbers from six poses leave nothing over to test the fit with, and the angles between the axes
are taken to be square. Belongs to one camera, so the file names the factory calibration it goes
with, as insv_correction's does. Numpy only.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, replace
from pathlib import Path

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233

from .motion import STANDARD_GRAVITY, Imu

Floats = NDArray[np.float64]

SIDES = ("+x", "-x", "+y", "-y", "+z", "-z")  # the axis the reading points along, lens 0's axes
WINDOW_S = 0.25
# A resting X4 reads 0.011 m/s^2 and 0.15 deg/s of noise per axis, about a constant 0.2 deg/s of gyro
# bias. A hand steadying it is far above all three.
MAX_ACCEL_SD = 0.03  # m/s^2
MAX_GYRO_SD = np.radians(0.5)
MAX_GYRO_MEAN = np.radians(1.0)
MIN_STILL_S = 3.0
TRIM_S = 0.5  # off both ends of each rest, where the camera is still settling
MIN_ALIGNMENT = 0.9  # cosine between the reading and its axis: within ~25 degrees of square on
MAX_GAIN_ERROR, MAX_BIAS = 0.1, 1.0  # beyond these it is the recording that is wrong, not the sensor


@dataclass(frozen=True)
class Rest:
    """One stretch the camera lay still."""

    start_s: float  # from the recording's start
    end_s: float
    accel: Floats  # mean reading, m/s^2

    @property
    def side(self) -> str | None:
        """Which of SIDES this is, or None when it lies between two."""
        axis = int(np.argmax(np.abs(self.accel)))
        if abs(self.accel[axis]) < MIN_ALIGNMENT * np.linalg.norm(self.accel):
            return None
        return ("+" if self.accel[axis] > 0 else "-") + "xyz"[axis]


@dataclass(frozen=True)
class AccelCalibration:
    calibration_id: str  # of the camera it was measured on (insv_correction.calibration_id)
    gain: Floats  # (3,)
    bias: Floats  # (3,) m/s^2, in the raw reading

    def apply(self, imu: Imu) -> Imu:
        return replace(imu, accel=(imu.accel - self.bias) * self.gain)

    @classmethod
    def load(cls, path: Path) -> AccelCalibration:
        record = json.loads(path.read_text())
        try:
            gain = np.asarray(record["accel_gain"], dtype=np.float64)
            bias = np.asarray(record["accel_bias_mps2"], dtype=np.float64)
            measured_on = str(record["calibration_id"])
        except KeyError as missing:
            raise ValueError(f"{path} is not an accelerometer calibration: it has no {missing}") from None
        if gain.shape != (3,) or bias.shape != (3,):
            raise ValueError(f"{path}: expected 3 gains and 3 biases, got {gain.shape} and {bias.shape}")
        return cls(measured_on, gain, bias)

    def record(self) -> dict[str, object]:
        """What `load` reads back."""
        return {
            "calibration_id": self.calibration_id,
            "accel_gain": self.gain.tolist(),
            "accel_bias_mps2": self.bias.tolist(),
        }


def find_rests(imu: Imu) -> list[Rest]:
    """Every stretch of at least MIN_STILL_S the camera lay still, trimmed at both ends."""
    t = imu.t_s - imu.t_s[0]
    window = np.floor(t / WINDOW_S).astype(np.intp)
    starts = np.flatnonzero(np.r_[True, np.diff(window) > 0])
    counts = np.diff(np.r_[starts, len(t)])

    def mean(x: Floats) -> Floats:
        return np.add.reduceat(x, starts, axis=0) / counts[:, None]

    def spread(x: Floats) -> Floats:
        return np.sqrt(np.maximum(mean(x**2) - mean(x) ** 2, 0)).max(axis=1)

    centred = imu.accel - imu.accel.mean(axis=0)  # keeps mean(x^2) - mean(x)^2 well conditioned
    still = (
        (spread(centred) < MAX_ACCEL_SD)
        & (spread(imu.gyro) < MAX_GYRO_SD)
        & (np.linalg.norm(mean(imu.gyro), axis=1) < MAX_GYRO_MEAN)
    )
    edges = np.flatnonzero(np.diff(np.r_[False, still, False].astype(int)))
    rests: list[Rest] = []
    for first, last in zip(edges[::2], edges[1::2], strict=True):
        begin, end = float(t[starts[first]]), float(t[starts[last - 1] + counts[last - 1] - 1])
        if end - begin < MIN_STILL_S:
            continue
        begin, end = begin + TRIM_S, end - TRIM_S
        rests.append(Rest(begin, end, imu.accel[(t >= begin) & (t <= end)].mean(axis=0)))
    return rests


def fit(rests: list[Rest], gravity: float = STANDARD_GRAVITY) -> tuple[Floats, Floats, Floats]:
    """(gain, bias, what each rest reads once corrected). Raises when a side is missing.

    Rests are weighted so each side counts once, however long or often the camera lay on it."""
    sides = [rest.side for rest in rests]
    missing = [side for side in SIDES if side not in sides]
    if missing:
        raise ValueError(
            f"the camera did not rest still for {MIN_STILL_S:g} s on every side: none found reading along "
            f"{', '.join(missing)}"
        )
    used = [(rest, side) for rest, side in zip(rests, sides, strict=True) if side is not None]
    raw: Floats = np.stack([rest.accel for rest, _ in used])
    weight: Floats = np.sqrt([1.0 / sides.count(side) for _, side in used])
    gain: Floats = np.ones(3)
    bias: Floats = np.zeros(3)
    for _iteration in range(20):  # Gauss-Newton on each corrected reading's length
        true: Floats = gain * (raw - bias)
        length: Floats = np.linalg.norm(true, axis=1)
        unit: Floats = true / length[:, None]
        jacobian: Floats = np.hstack([unit * (raw - bias), -unit * gain]) * weight[:, None]
        step: Floats = np.linalg.lstsq(jacobian, (gravity - length) * weight, rcond=None)[0].astype(np.float64)
        gain, bias = gain + step[:3], bias + step[3:]
        if np.abs(step).max() < 1e-12:
            break
    if np.abs(gain - 1).max() > MAX_GAIN_ERROR or np.abs(bias).max() > MAX_BIAS:
        raise ValueError(f"implausible accelerometer calibration: gain {gain.round(4)}, bias {bias.round(3)} m/s^2")
    return gain, bias, np.linalg.norm(gain * (raw - bias), axis=1)


def calibrate(imu: Imu, calibration_id: str) -> tuple[AccelCalibration, dict[str, object]]:
    """The calibration, and a report of the rests it came from."""
    rests = find_rests(imu)
    gain, bias, corrected = fit(rests)
    calibration = AccelCalibration(calibration_id, gain, bias)
    lengths = iter(corrected)
    return calibration, {
        "gravity_mps2": STANDARD_GRAVITY,
        "rests": [
            {
                "side": rest.side,
                "start_s": round(rest.start_s, 2),
                "end_s": round(rest.end_s, 2),
                "accel_mps2": rest.accel.tolist(),
                "length_mps2": float(np.linalg.norm(rest.accel)),
                "corrected_length_mps2": None if rest.side is None else float(next(lengths)),
            }
            for rest in rests
        ],
    }
