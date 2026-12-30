"""Holding a spherical video upright with its own IMU, whatever way the camera was held.

A walk filmed with the camera rolled on its side gives views whose features do not match the same
place filmed upright. Each frame's `turn` undoes that: the least rotation that puts gravity at the
bottom of the sphere, so the heading still follows the camera. It is applied inside the stitch
(insv_correction), so a levelled frame is sampled from the lenses once, like any other.

A map of levelled frames no longer turns as the camera body did, which is what imu_scale syncs the
gyro to. The capture therefore keeps the turns (Motion.frame_turns), and imu_scale.body_turns gives
them back.
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233

from .accel_calibration import AccelCalibration
from .insv import read_frame_times, read_imu, video_timing
from .motion import STANDARD_GRAVITY, Imu

Floats = NDArray[np.float64]

GRAVITY_TIME_S = 3.0  # how quickly the accelerometer corrects the gyro: slower than a stride
MAX_ACCEL_ERROR = 1.5  # m/s^2 from gravity's length; beyond it the reading is mostly movement


def up_directions(imu: Imu) -> Floats:
    """Which way is up at every sample, on the camera's axes.

    The gyro carries it from sample to sample and the accelerometer pulls it back slowly. Run both
    ways through the recording and averaged, so the pull adds no lag."""
    steps = np.diff(imu.t_s, prepend=imu.t_s[0]).tolist()
    gyro, accel = imu.gyro.tolist(), imu.accel.tolist()

    def run(up: tuple[float, float, float], order: range, sign: float) -> Floats:
        out = np.empty((len(steps), 3))
        x, y, z = up
        for k in order:
            dt = sign * steps[k]
            gx, gy, gz = gyro[k]
            x, y, z = x - dt * (gy * z - gz * y), y - dt * (gz * x - gx * z), z - dt * (gx * y - gy * x)
            ax, ay, az = accel[k]
            length = math.sqrt(ax * ax + ay * ay + az * az)
            if abs(length - STANDARD_GRAVITY) < MAX_ACCEL_ERROR:
                pull = min(1.0, steps[k] / GRAVITY_TIME_S)
                x, y, z = x + pull * (ax / length - x), y + pull * (ay / length - y), z + pull * (az / length - z)
            norm = math.sqrt(x * x + y * y + z * z)
            x, y, z = x / norm, y / norm, z / norm
            out[k] = x, y, z
        return out

    first = imu.accel[:200].mean(axis=0)
    first /= np.linalg.norm(first)
    forward = run((float(first[0]), float(first[1]), float(first[2])), range(len(steps)), 1.0)
    end = forward[-1]
    backward = run((float(end[0]), float(end[1]), float(end[2])), range(len(steps) - 1, -1, -1), -1.0)
    both = forward + backward
    return both / np.linalg.norm(both, axis=1, keepdims=True)


def turn_to_level(up: Floats) -> Floats:
    """The least rotation taking a levelled frame's ray to the camera's, given up on its axes (y down).

    An upside-down camera has no least one; it is turned about its optical axis."""
    level_up = np.array([0.0, -1.0, 0.0])
    axis, cosine = np.cross(level_up, up), float(level_up @ up)
    if cosine < -1 + 1e-9:
        return np.diag([-1.0, -1.0, 1.0])
    cross = np.array([[0, -axis[2], axis[1]], [axis[2], 0, -axis[0]], [-axis[1], axis[0], 0]])
    return np.eye(3) + cross + cross @ cross / (1 + cosine)


def frame_turns(path: Path, gyro_offset_s: float, accel: AccelCalibration | None = None) -> Floats:
    """turn_to_level for every frame of an .insv: (frames, 3, 3).

    `gyro_offset_s` is the camera's StitchCorrection's, frames counted from the last as there."""
    imu = read_imu(path)
    if accel is not None:
        imu = accel.apply(imu)
    frame_count = video_timing(path)[1]
    stamps = read_frame_times(path)
    if len(stamps) < frame_count:
        raise ValueError(f"{path.name}: {len(stamps)} frame times for {frame_count} frames")
    times, ups = stamps[len(stamps) - frame_count :] + gyro_offset_s, up_directions(imu)
    at_frames = np.stack([np.interp(times, imu.t_s, ups[:, k]) for k in range(3)], axis=1)
    return np.stack([turn_to_level(up / np.linalg.norm(up)) for up in at_frames])


def tilt_deg(turns: Floats) -> Floats:
    """How far each frame was turned."""
    return np.degrees(np.arccos(np.clip((np.trace(turns, axis1=1, axis2=2) - 1) / 2, -1, 1)))
