"""Visual-inertial bundle adjustment of a spherical map: images, IMU and, optionally, AprilTags in one solve.

`imu_scale` fits one scale to a finished map and `imu_refine` solves the keyframes against the IMU
in a pose graph that never sees the points. This module puts everything in one least-squares
problem, the way a visual-inertial SLAM system's final global bundle adjustment does (ORB-SLAM3,
Basalt, maplab):

- Every image observation, exactly as COLMAP's global bundle adjustment weighs it
  (tag_bundle.image_problem: points and frame poses free, intrinsics and the views' layout in the
  rig held).
- Per frame, a velocity and the gyro and accelerometer biases. Between consecutive frames, an IMU
  factor: the gyro and accelerometer preintegrated on the manifold with first-order bias
  corrections and a propagated covariance (Forster et al., "On-Manifold Preintegration for
  Real-Time Visual-Inertial Odometry", 2017), and a random walk on the biases.
- Gravity's direction, free on the sphere; its magnitude fixed at 9.80665 m/s^2.
- Optionally the tags: each tag's square (rotation, centre, size held to its measured edge) against
  its corner sightings (tag_bundle.add_tag_residuals), so the tags' metric size competes with the
  accelerometer's.

Scale is not a parameter of the joint solve: the map is in metres and the IMU factors measure
distances in metres, so a drifting scale is corrected locally wherever the accelerometer and the
images disagree, and the images keep the shape. The first frame is held, which fixes position and
yaw; gravity's direction fixes roll and pitch.

It runs in three steps, as a visual-inertial initialisation does:

1. `imu_scale.fit` on the map as it stands: the sync (time offset, camera-from-IMU rotation, gyro
   bias), a first scale and gravity, and the accelerometer bias. Its Sim(3) is applied whether or
   not its checks pass; it is only a starting point here.
2. Inertial-only: poses held, a single scale, gravity, every velocity and bias solved against the
   full IMU factors (ORB-SLAM3's inertial-only optimisation). The map is rescaled by the result.
3. Joint: all of the above together, with the IMU's noise re-estimated from its residuals between
   rounds (the X4 has no published noise figures, and walking vibration dominates them anyway).

The IMU is taken to sit at the rig's origin (lens 0); the X4's is a few centimetres away, which
matters only under fast rotation.

Needs pycolmap, pyceres (the `bundle` extra) and scipy (the `imu` extra).
"""

from __future__ import annotations

import math
import os
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from scipy.spatial.transform import Rotation

import importlib

from . import imu_scale
from .fiducials import MeasuredDistance, TagSighting, combine, fit_tags
from .imu_scale import GRAVITY, Keyframes, Sync
from .motion import Imu, Motion
from .tag_bundle import (
    DEFAULT_CORNER_SIGMA_PX,
    MAX_DIRECT_SOLVER_FRAMES,
    Reconstruction,
    TagSizes,
    image_problem,
    matrix_from_xyzw,
    numeric_cost,
    scale_along_walk,
    tag_report_records,
    tags_from_fits,
    add_tag_residuals,
    frame_poses,
)

Floats = NDArray[np.float64]

# Starting noise densities (continuous time), rescaled by the data between joint rounds.
GYRO_NOISE = 2e-3  # rad/s/sqrt(Hz)
ACCEL_NOISE = 3e-2  # m/s^2/sqrt(Hz)
# Bias random walks: how far the biases may wander, per sqrt(second).
GYRO_BIAS_WALK = 1e-4  # rad/s/sqrt(s)
ACCEL_BIAS_WALK = 3e-3  # m/s^2/sqrt(s)
# The shortest stretch of IMU one factor spans (see adjust).
MIN_IMU_INTERVAL_S = 1.0
# Weak priors holding the first frame's biases near the sync's / imu_scale's estimates.
GYRO_BIAS_PRIOR = 5e-3  # rad/s
ACCEL_BIAS_PRIOR = 0.3  # m/s^2
NOISE_ROUNDS = 3  # joint solves; the IMU's noise is re-estimated between them
NOISE_FACTOR_RANGE = (0.1, 30.0)
INERTIAL_ITERATIONS = 100
# imu_scale's scale is a start; the inertial-only step may move it this far before the run is refused.
INERTIAL_SCALE_RANGE = (0.5, 2.0)
JOINT_ITERATIONS = 50
# Acceptance: the images must still agree with the map.
MAX_REPROJECTION_RISE = 0.10  # relative, mean error
MAX_QUATERNION_DEVIATION = 1e-4
# Points left above this after the solve are deleted, as COLMAP's own filter does after its bundle
# adjustment: a few weak points can slip behind a fisheye view and diverge.
MAX_POINT_ERROR_PX = 4.0


# --- SO(3) helpers ----------------------------------------------------------------------------------


def _skew(v: Floats) -> Floats:
    return np.array([[0.0, -v[2], v[1]], [v[2], 0.0, -v[0]], [-v[1], v[0], 0.0]])


def _exp(phi: Floats) -> Floats:
    angle = math.sqrt(float(phi @ phi))
    k = _skew(phi)
    if angle < 1e-8:
        return np.eye(3) + k
    return np.eye(3) + math.sin(angle) / angle * k + (1 - math.cos(angle)) / angle**2 * (k @ k)


def _log(r: Floats) -> Floats:
    cos = max(-1.0, min(1.0, (float(np.trace(r)) - 1.0) / 2.0))
    angle = math.acos(cos)
    w = np.array([r[2, 1] - r[1, 2], r[0, 2] - r[2, 0], r[1, 0] - r[0, 1]])
    if angle < 1e-6:
        return 0.5 * w
    return angle / (2.0 * math.sin(angle)) * w


def _right_jacobian(phi: Floats) -> Floats:
    angle = math.sqrt(float(phi @ phi))
    k = _skew(phi)
    if angle < 1e-6:
        return np.eye(3) - 0.5 * k
    return np.eye(3) - (1 - math.cos(angle)) / angle**2 * k + (angle - math.sin(angle)) / angle**3 * (k @ k)


# --- preintegration ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Preintegrated:
    """The IMU between two frames, in the body frame at the first, with its bias Jacobians."""

    dt: float
    delta_r: Floats  # 3x3
    delta_v: Floats
    delta_p: Floats
    jr_bg: Floats  # d(delta_r)/d(gyro bias), right-perturbation, 3x3
    jv_bg: Floats
    jv_ba: Floats
    jp_bg: Floats
    jp_ba: Floats
    covariance: Floats  # 9x9 over (rotation, velocity, position), at unit noise factor
    gyro_bias: Floats  # the biases it was integrated with
    accel_bias: Floats


def preintegrate(
    imu: Imu,
    t0: float,
    t1: float,
    gyro_bias: Floats,
    accel_bias: Floats,
    gyro_noise: float = GYRO_NOISE,
    accel_noise: float = ACCEL_NOISE,
) -> Preintegrated:
    """Integrate the IMU from t0 to t1 (IMU clock). Each sample is held until the next; the
    stretches before the first and after the last sample inside the interval use their neighbours."""
    a = int(np.searchsorted(imu.t_s, t0, side="right"))
    b = int(np.searchsorted(imu.t_s, t1, side="left"))
    bounds = np.concatenate([[t0], imu.t_s[a:b], [t1]])
    samples = np.clip(np.arange(a - 1, b), 0, len(imu.t_s) - 1)
    dts = np.diff(bounds)

    delta_r = np.eye(3)
    delta_v = np.zeros(3)
    delta_p = np.zeros(3)
    jr_bg = np.zeros((3, 3))
    jv_bg = np.zeros((3, 3))
    jv_ba = np.zeros((3, 3))
    jp_bg = np.zeros((3, 3))
    jp_ba = np.zeros((3, 3))
    cov = np.zeros((9, 9))
    eye = np.eye(3)
    for k, dt in zip(samples, dts, strict=True):
        if dt <= 0:
            continue
        w = imu.gyro[k] - gyro_bias
        acc = imu.accel[k] - accel_bias
        step_r = _exp(w * dt)
        jr = _right_jacobian(w * dt)
        r_acc = delta_r @ _skew(acc)

        # covariance over (rotation, velocity, position)
        a_mat = np.eye(9)
        a_mat[0:3, 0:3] = step_r.T
        a_mat[3:6, 0:3] = -r_acc * dt
        a_mat[6:9, 0:3] = -0.5 * r_acc * dt**2
        a_mat[6:9, 3:6] = eye * dt
        b_mat = np.zeros((9, 6))
        b_mat[0:3, 0:3] = jr * dt
        b_mat[3:6, 3:6] = delta_r * dt
        b_mat[6:9, 3:6] = 0.5 * delta_r * dt**2
        noise = np.diag([gyro_noise**2 / dt] * 3 + [accel_noise**2 / dt] * 3)
        cov = a_mat @ cov @ a_mat.T + b_mat @ noise @ b_mat.T

        # bias Jacobians, from the values before this step
        jp_ba = jp_ba + jv_ba * dt - 0.5 * delta_r * dt**2
        jp_bg = jp_bg + jv_bg * dt - 0.5 * r_acc @ jr_bg * dt**2
        jv_ba = jv_ba - delta_r * dt
        jv_bg = jv_bg - r_acc @ jr_bg * dt
        jr_bg = step_r.T @ jr_bg - jr * dt

        delta_p = delta_p + delta_v * dt + 0.5 * delta_r @ acc * dt**2
        delta_v = delta_v + delta_r @ acc * dt
        delta_r = delta_r @ step_r
    return Preintegrated(
        float(t1 - t0),
        delta_r,
        delta_v,
        delta_p,
        jr_bg,
        jv_bg,
        jv_ba,
        jp_bg,
        jp_ba,
        cov,
        np.array(gyro_bias, dtype=np.float64),
        np.array(accel_bias, dtype=np.float64),
    )


def _whitener(covariance: Floats) -> Floats:
    """L^T with L L^T = covariance^-1, so |L^T r|^2 = r^T covariance^-1 r."""
    information = np.linalg.inv(covariance + 1e-12 * np.eye(len(covariance)))
    information = 0.5 * (information + information.T)
    return np.asarray(np.linalg.cholesky(information).T, dtype=np.float64)


# --- residuals --------------------------------------------------------------------------------------


@dataclass
class _Weights:
    """Mutable so the residual closures see a re-estimated noise without being rebuilt."""

    imu: float = 1.0  # divides every IMU residual: the noise factor


def _body(pose: Floats, scale: float, rig_from_imu: Floats) -> tuple[Floats, Floats]:
    """world_from_imu rotation and the rig's centre (scaled) from a COLMAP pose block."""
    rig_from_world = matrix_from_xyzw(pose[:4])
    world_from_rig = rig_from_world.T
    return world_from_rig @ rig_from_imu, -scale * (world_from_rig @ pose[4:])


def imu_errors(
    pre: Preintegrated,
    rig_from_imu: Floats,
    pose_i: Floats,
    state_i: Floats,
    pose_j: Floats,
    state_j: Floats,
    gravity_direction: Floats,
    scale: float,
) -> Floats:
    """The 9 raw (unwhitened) residuals of one IMU factor: rotation (rad), velocity (m/s),
    position (m). `state` is (velocity, gyro bias, accel bias)."""
    r_i, p_i = _body(pose_i, scale, rig_from_imu)
    r_j, p_j = _body(pose_j, scale, rig_from_imu)
    v_i, v_j = state_i[0:3], state_j[0:3]
    dbg = state_i[3:6] - pre.gyro_bias
    dba = state_i[6:9] - pre.accel_bias
    g = GRAVITY * gravity_direction / np.linalg.norm(gravity_direction)
    dt = pre.dt
    corrected_r = pre.delta_r @ _exp(pre.jr_bg @ dbg)
    e_r = _log(corrected_r.T @ r_i.T @ r_j)
    e_v = r_i.T @ (v_j - v_i - g * dt) - (pre.delta_v + pre.jv_bg @ dbg + pre.jv_ba @ dba)
    e_p = r_i.T @ (p_j - p_i - v_i * dt - 0.5 * g * dt**2) - (pre.delta_p + pre.jp_bg @ dbg + pre.jp_ba @ dba)
    return np.concatenate([e_r, e_v, e_p])


def _imu_residual(pre: Preintegrated, rig_from_imu: Floats, weights: _Weights) -> Any:
    whiten = _whitener(pre.covariance)

    def residual(
        pose_i: Floats, state_i: Floats, pose_j: Floats, state_j: Floats, gravity: Floats, scale: Floats
    ) -> Floats:
        errors = imu_errors(pre, rig_from_imu, pose_i, state_i, pose_j, state_j, gravity, float(scale[0]))
        return (whiten @ errors) / weights.imu

    return residual


def _bias_walk_residual(dt: float) -> Any:
    sigma = np.concatenate([[GYRO_BIAS_WALK] * 3, [ACCEL_BIAS_WALK] * 3]) * math.sqrt(max(dt, 1e-3))

    def residual(state_i: Floats, state_j: Floats) -> Floats:
        return (state_j[3:9] - state_i[3:9]) / sigma

    return residual


def _bias_prior_residual(gyro_bias: Floats, accel_bias: Floats) -> Any:
    sigma = np.concatenate([[GYRO_BIAS_PRIOR] * 3, [ACCEL_BIAS_PRIOR] * 3])
    centre = np.concatenate([gyro_bias, accel_bias])

    def residual(state: Floats) -> Floats:
        return (state[3:9] - centre) / sigma

    return residual


# --- the adjustment ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class VIAdjustment:
    report: dict[str, Any]
    velocities: Floats = field(default_factory=lambda: np.zeros((0, 3)))
    gyro_bias: Floats = field(default_factory=lambda: np.zeros((0, 3)))
    accel_bias: Floats = field(default_factory=lambda: np.zeros((0, 3)))

    @property
    def rejected_because(self) -> str | None:
        return self.report["rejected_because"]


def _keyframes(
    motion: Motion, reconstruction: Reconstruction, frame_ids: Mapping[int, int]
) -> tuple[list[int], Keyframes]:
    """Capture frame ids in capture order and their keyframes (rig centre, world_from_rig)."""
    ordered = sorted(frame_ids)
    poses = frame_poses(reconstruction, {k: frame_ids[k] for k in ordered})
    rotations = Rotation.from_matrix(np.stack([poses[k][0] for k in ordered]))
    positions = np.stack([poses[k][1] for k in ordered])
    keys = imu_scale.keyframes(motion, np.array(ordered, dtype=np.int64), positions, rotations)
    return ordered, keys


def _sim3d(scale: float, rotation: Floats) -> Any:
    pycolmap = importlib.import_module("pycolmap")
    return pycolmap.Sim3d(scale, pycolmap.Rotation3d(rotation), np.zeros(3))


def _set_lens_offset(reconstruction: Reconstruction, metres: float) -> list[float]:
    """Give every view displaced from the rig's origin (lens 1's) that displacement's direction at
    `metres`; returns the lengths it had."""
    pycolmap = importlib.import_module("pycolmap")
    before: list[float] = []
    for rig in reconstruction.rigs.values():
        for sensor in rig.non_ref_sensors:
            pose = rig.sensor_from_rig(sensor)
            t = np.asarray(pose.translation, dtype=np.float64)
            length = float(np.linalg.norm(t))
            if length > 0:
                before.append(length)
                rig.set_sensor_from_rig(sensor, pycolmap.Rigid3d(pose.rotation, t * (metres / length)))
    return before


def _solver_options(frames: int, iterations: int) -> Any:
    pyceres = importlib.import_module("pyceres")
    options = pyceres.SolverOptions()
    options.linear_solver_type = (
        pyceres.LinearSolverType.SPARSE_SCHUR
        if frames <= MAX_DIRECT_SOLVER_FRAMES
        else pyceres.LinearSolverType.ITERATIVE_SCHUR
    )
    options.preconditioner_type = pyceres.PreconditionerType.SCHUR_JACOBI
    options.max_num_iterations = iterations
    options.num_threads = os.cpu_count() or 1
    options.minimizer_progress_to_stdout = True
    # The images' cost dwarfs the IMU's, and the IMU alone sets the scale: at Ceres's default
    # tolerances (relative cost change 1e-6) the solve stops before it moves along the scale at all.
    options.function_tolerance = 1e-12
    options.gradient_tolerance = 1e-14
    options.parameter_tolerance = 1e-12
    return options


def _summary_record(summary: Any) -> dict[str, Any]:
    return {
        "termination": str(summary.termination_type),
        "iterations": int(summary.num_successful_steps + summary.num_unsuccessful_steps),
        "initial_cost": float(summary.initial_cost),
        "final_cost": float(summary.final_cost),
        "seconds": float(summary.total_time_in_seconds),
    }


def _rms_rows(rows: Floats) -> float:
    """RMS length of the rows."""
    lengths: Floats = np.linalg.norm(rows, axis=1)
    return math.sqrt(float(np.mean(lengths * lengths)))


def _imu_rms(
    pres: Sequence[Preintegrated],
    rig_from_imu: Floats,
    poses: Sequence[Floats],
    states: Floats,
    gravity: Floats,
    scale: float,
) -> dict[str, float]:
    """RMS of the IMU factors' raw errors by kind, and of their whitened (unit-noise) errors."""
    raw: Floats = np.array([
        imu_errors(pre, rig_from_imu, poses[i], states[i], poses[i + 1], states[i + 1], gravity, scale)
        for i, pre in enumerate(pres)
    ])
    white: Floats = np.array([_whitener(pre.covariance) @ e for pre, e in zip(pres, raw, strict=True)])
    return {
        "rotation_deg": math.degrees(_rms_rows(raw[:, 0:3])),
        "velocity_mps": _rms_rows(raw[:, 3:6]),
        "position_m": _rms_rows(raw[:, 6:9]),
        "whitened_rms": float(np.sqrt(np.mean(white**2))),
    }


def adjust(
    reconstruction: Reconstruction,
    frame_ids: Mapping[int, int],
    motion: Motion,
    sightings: Iterable[TagSighting] | None = None,
    sizes: TagSizes | None = None,
    distances: Sequence[MeasuredDistance] = (),
    corner_sigma_px: float = DEFAULT_CORNER_SIGMA_PX,
    lens1_offset_m: float | None = None,
    joint_iterations: int = JOINT_ITERATIONS,
    inertial_only: bool = False,
    start_scale: float | None = None,
) -> VIAdjustment:
    """Adjust a single-rig spherical map against its IMU (and tags, when `sightings` and `sizes`
    are given), in place: the map ends in metres, gravity on +y, the first frame where it was.

    `frame_ids` maps capture frame ids (frames.csv timestamps) to COLMAP frame ids, for every
    registered frame. `lens1_offset_m`, when given, resets the length of any view's offset from
    the rig's origin (the dual-fisheye lens offset) after the map is in metres: an offset fixed in
    map units before SfM has whatever length the guessed scale gave it.
    """
    pyceres = importlib.import_module("pyceres")
    started = time.monotonic()
    report: dict[str, Any] = {}

    # 1. imu_scale: sync, first scale and gravity, accelerometer bias.
    ordered, keys = _keyframes(motion, reconstruction, frame_ids)
    fit_report, sim3 = imu_scale.fit(keys, motion.imu)
    report["imu_scale"] = {
        k: fit_report[k] for k in ("scale", "scale_sigma", "drift_p_value", "free_gravity_norm_mps2", "accel_bias_mps2")
    } | {"rejected_because": imu_scale.rejection(fit_report)}
    sync = Sync(
        offset_s=float(fit_report["sync"]["offset_s"]),
        cam_from_imu=Rotation.from_matrix(np.asarray(fit_report["sync"]["cam_from_imu"], dtype=np.float64)),
        gyro_bias=np.radians(np.asarray(fit_report["sync"]["gyro_bias_deg_s"], dtype=np.float64)),
        residual_deg=np.zeros(0),
    )
    report["sync"] = {
        "offset_s": sync.offset_s,
        "residual_deg_median": float(fit_report["sync"]["residual_deg_median"]),
    }
    scale0 = float(sim3["scale"])
    reconstruction.transform(_sim3d(scale0, np.asarray(sim3["R"], dtype=np.float64)))
    if lens1_offset_m is not None:
        lengths = _set_lens_offset(reconstruction, lens1_offset_m)
        report["lens1_offset_m"] = {"set_to": lens1_offset_m, "was": float(np.median(lengths)) if lengths else None}

    rig_from_imu = sync.cam_from_imu.as_matrix()
    ordered, keys = _keyframes(motion, reconstruction, frame_ids)
    # IMU factors join frames at least MIN_IMU_INTERVAL_S apart; the frames between are held by the
    # images alone. Between frames closer than that, ordinary SfM position noise (a few centimetres)
    # reads as metres per second squared of acceleration and swamps the accelerometer.
    all_times = keys.t_s + sync.offset_s
    chosen = [0]
    for index in range(1, len(all_times)):
        if all_times[index] - all_times[chosen[-1]] >= MIN_IMU_INTERVAL_S:
            chosen.append(index)
    imu_frames = [ordered[index] for index in chosen]
    times = all_times[chosen]
    n = len(imu_frames)
    if n < 3:
        report["rejected_because"] = f"only {n} frames"
        return VIAdjustment(report)
    gyro_bias0 = sync.gyro_bias
    accel_bias0 = np.asarray(fit_report["accel_bias_mps2"], dtype=np.float64)
    pres = [preintegrate(motion.imu, times[i], times[i + 1], gyro_bias0, accel_bias0) for i in range(n - 1)]
    report["frames"] = len(ordered)
    report["imu_frames"] = n
    report["interval_s"] = {"median": float(np.median(np.diff(times))), "max": float(np.max(np.diff(times)))}

    velocity0 = np.gradient(keys.position[chosen], times, axis=0)
    states = np.hstack([velocity0, np.tile(gyro_bias0, (n, 1)), np.tile(accel_bias0, (n, 1))])
    state_blocks = [np.ascontiguousarray(states[i]) for i in range(n)]
    gravity = np.array([0.0, 1.0, 0.0])
    scale = np.array([1.0])
    weights = _Weights()

    def add_imu(problem: Any, pose_blocks: Sequence[Floats], keep_alive: list[Any]) -> None:
        sphere = pyceres.SphereManifold(3)
        keep_alive.append(sphere)
        problem.add_parameter_block(gravity, 3, sphere)
        problem.add_parameter_block(scale, 1)
        for block in state_blocks:
            problem.add_parameter_block(block, 9)
        for i, pre in enumerate(pres):
            cost = numeric_cost(_imu_residual(pre, rig_from_imu, weights), 9, [7, 9, 7, 9, 3, 1])
            walk = numeric_cost(_bias_walk_residual(pre.dt), 6, [9, 9])
            keep_alive += [cost, walk]
            blocks = [pose_blocks[i], state_blocks[i], pose_blocks[i + 1], state_blocks[i + 1], gravity, scale]
            problem.add_residual_block(cost, None, blocks)
            problem.add_residual_block(walk, None, [state_blocks[i], state_blocks[i + 1]])
        prior = numeric_cost(_bias_prior_residual(gyro_bias0, accel_bias0), 6, [9])
        keep_alive.append(prior)
        problem.add_residual_block(prior, None, [state_blocks[0]])

    def pose_blocks_now() -> list[Floats]:
        return [reconstruction.frames[frame_ids[k]].rig_from_world.params for k in imu_frames]

    # 2. Inertial-only: poses held, one scale, gravity, velocities and biases.
    problem = pyceres.Problem()
    pose_blocks = [np.array(p, dtype=np.float64) for p in pose_blocks_now()]
    keep_alive: list[Any] = list(pose_blocks)
    for block in pose_blocks:
        problem.add_parameter_block(block, 7)
        problem.set_parameter_block_constant(block)
    add_imu(problem, pose_blocks, keep_alive)
    rms_before = _imu_rms(pres, rig_from_imu, pose_blocks, np.stack(state_blocks), gravity, 1.0)
    summary = pyceres.SolverSummary()
    pyceres.solve(_solver_options(n, INERTIAL_ITERATIONS), problem, summary)
    s_inertial = float(scale[0])
    report["inertial_only"] = {
        "scale": s_inertial,
        "metres_per_unit": scale0 * s_inertial,
        "gravity_tilt_deg": math.degrees(math.acos(min(1.0, float(gravity[1] / np.linalg.norm(gravity))))),
        "imu_before": rms_before,
        "imu_after": _imu_rms(pres, rig_from_imu, pose_blocks, np.stack(state_blocks), gravity, s_inertial),
        "solver": _summary_record(summary),
    }
    del problem, keep_alive
    low, high = INERTIAL_SCALE_RANGE
    if not low <= s_inertial <= high:
        report["rejected_because"] = (
            f"the inertial-only step wanted to rescale the map by {s_inertial:.3f}: the IMU and the map disagree"
        )
        return VIAdjustment(report)
    if inertial_only:
        report["rejected_because"] = "stopped after the inertial-only step, as asked"
        return VIAdjustment(report)
    if start_scale is not None:  # a diagnostic: start the joint solve from another scale
        report["inertial_only"]["overridden_by"] = start_scale
        s_inertial = start_scale
    reconstruction.transform(_sim3d(s_inertial, np.eye(3)))
    if lens1_offset_m is not None:
        _set_lens_offset(reconstruction, lens1_offset_m)
    scale[0] = 1.0

    # Re-integrate at the inertial solve's biases, so the first-order corrections start small.
    pres = [
        preintegrate(motion.imu, times[i], times[i + 1], state_blocks[i][3:6], state_blocks[i][6:9])
        for i in range(n - 1)
    ]

    # 3. Joint: images, IMU (and tags).
    centres_before = np.stack([frame_poses(reconstruction, {k: frame_ids[k]})[k][1] for k in ordered])
    reconstruction.update_point_3d_errors()
    reprojection_before = float(reconstruction.compute_mean_reprojection_error())
    built = time.monotonic()
    problem, keep_alive = image_problem(reconstruction, frame_ids[ordered[0]])
    pose_blocks = pose_blocks_now()
    keep_alive += pose_blocks
    add_imu(problem, pose_blocks, keep_alive)
    problem.set_parameter_block_constant(scale)

    tags: list[Any] = []
    used_distances: list[MeasuredDistance] = []
    if sightings is not None and sizes is not None:
        sightings = [s for s in sightings if s.frame_id in frame_ids]
        poses = frame_poses(reconstruction, frame_ids)
        size_m: dict[int, float] = {}
        for tag_id in {s.tag_id for s in sightings}:
            size = sizes.of(tag_id)
            if size is not None:
                size_m[tag_id] = size
        fits, unfitted = fit_tags(sightings, poses, size_m, sizes.default, sizes.sigma_m)
        report["tags_initial"] = {
            "scale": combine(fits, distances) if fits else None,
            "unfitted": {str(k): v for k, v in unfitted.items()},
        }
        tags, dropped = tags_from_fits(fits, sightings, poses, 1.0)
        used_distances = add_tag_residuals(
            problem, keep_alive, reconstruction, frame_ids, tags, sizes, list(distances), corner_sigma_px
        )
        report["tags_used"] = {"tags": len(tags), "sightings_dropped": dropped}
    report["build_seconds"] = time.monotonic() - built

    rounds: list[dict[str, Any]] = []
    for round_index in range(NOISE_ROUNDS):
        summary = pyceres.SolverSummary()
        pyceres.solve(_solver_options(n, joint_iterations), problem, summary)
        rms = _imu_rms(pres, rig_from_imu, pose_blocks, np.stack(state_blocks), gravity, 1.0)
        rounds.append({"noise_factor": weights.imu, "imu": rms, "solver": _summary_record(summary)})
        if round_index < NOISE_ROUNDS - 1:
            low, high = NOISE_FACTOR_RANGE
            weights.imu = float(np.clip(rms["whitened_rms"], low, high))
    report["joint_rounds"] = rounds

    quaternion_deviation = 0.0
    for block in pose_blocks:
        norm = float(np.linalg.norm(block[:4]))
        quaternion_deviation = max(quaternion_deviation, abs(norm - 1.0))
        block[:4] /= norm
    states_out = np.stack(state_blocks)
    gravity_out = gravity / np.linalg.norm(gravity)
    del problem, keep_alive

    # Put gravity back on +y, about the origin, as the map-frame contract requires.
    turn = Rotation.align_vectors([[0.0, 1.0, 0.0]], [gravity_out])[0].as_matrix()
    reconstruction.transform(_sim3d(1.0, turn))
    states_out[:, 0:3] = states_out[:, 0:3] @ turn.T

    centres_after = np.stack([frame_poses(reconstruction, {k: frame_ids[k]})[k][1] for k in ordered])
    reconstruction.update_point_3d_errors()
    diverged = [pid for pid, point in reconstruction.points3D.items() if not point.error <= MAX_POINT_ERROR_PX]
    for point_id in diverged:
        reconstruction.delete_point3D(point_id)
    report["points_deleted"] = len(diverged)
    reprojection_after = float(reconstruction.compute_mean_reprojection_error())
    report["reprojection_median_px"] = float(np.median([p.error for p in reconstruction.points3D.values()]))
    report.update({
        "gravity_tilt_deg": math.degrees(math.acos(min(1.0, float(gravity_out[1])))),
        "scale_change_along_walk": scale_along_walk(centres_before, centres_after),
        "metres_per_input_unit": scale0
        * s_inertial
        * (scale_along_walk(centres_before, centres_after)["overall"] or 1.0),
        "reprojection_error_px": {"before": reprojection_before, "after": reprojection_after},
        "max_quaternion_deviation": quaternion_deviation,
        "gyro_bias_deg_s": {
            "first": np.degrees(states_out[0, 3:6]).tolist(),
            "last": np.degrees(states_out[-1, 3:6]).tolist(),
        },
        "accel_bias_mps2": {"first": states_out[0, 6:9].tolist(), "last": states_out[-1, 6:9].tolist()},
        "speed_mps": {"median": float(np.median(np.linalg.norm(states_out[:, 0:3], axis=1)))},
    })
    if tags:
        poses_after = frame_poses(reconstruction, frame_ids)
        for tag in tags:  # the tags turned with the map
            tag.centre[:] = turn @ tag.centre
            tag.rotation[:] = Rotation.from_matrix(turn @ matrix_from_xyzw(tag.rotation)).as_quat()
        tag_records, tag_rms, distance_records = tag_report_records(
            tags, poses_after, sizes or TagSizes(), used_distances
        )
        report.update({"tags": tag_records, "tag_rms_px": tag_rms, "distances": distance_records})
    report["seconds"] = time.monotonic() - started
    report["rejected_because"] = _rejection(report)
    return VIAdjustment(report, states_out[:, 0:3], states_out[:, 3:6], states_out[:, 6:9])


def _rejection(report: Mapping[str, Any]) -> str | None:
    termination = report["joint_rounds"][-1]["solver"]["termination"]
    if "FAILURE" in termination:
        return f"the solve failed ({termination})"
    before = report["reprojection_error_px"]["before"]
    after = report["reprojection_error_px"]["after"]
    if before > 0 and after > before * (1 + MAX_REPROJECTION_RISE):
        return f"it raised the images' reprojection error from {before:.3f} to {after:.3f} px"
    if report["max_quaternion_deviation"] > MAX_QUATERNION_DEVIATION:
        return f"a frame rotation drifted {report['max_quaternion_deviation']:.1e} from unit length"
    return None


__all__ = ["Preintegrated", "VIAdjustment", "adjust", "imu_errors", "preintegrate"]
