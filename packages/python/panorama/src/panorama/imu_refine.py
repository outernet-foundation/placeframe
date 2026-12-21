"""Visual-inertial refinement of a spherical map's keyframes, so its scale is right all along the walk.

`imu_scale` fits one scale to the whole map. SfM's scale drifts, though: on a 150 m walk the 30 s
windows have disagreed by +-5% where each is measured to ~1%, so no single number fits and the
drift test rightly refuses it. This module solves the keyframes jointly against the IMU instead,
so the scale is set locally, interval by interval, by the accelerometer.

The problem is a pose graph over the map's keyframes, in metres with gravity on +y -- the map
after `imu_scale`'s Sim(3), which also supplies the sync (time offset, camera-from-IMU rotation,
gyro bias) and the accelerometer bias it starts from:

- Per keyframe, a rotation (world_from_body), a position, a velocity and a log scale; for the
  whole walk, the gyro and accelerometer biases.
- IMU residuals between consecutive keyframes: the gyro's preintegrated turn, and the
  accelerometer's preintegrated change in velocity and position (`imu_scale.preintegrate`, with its
  first-order bias Jacobians), as in VINS-Mono / ORB-SLAM3's inertial factors.
- Visual residuals between every pair of keyframes that see enough of the same points: their
  relative rotation, and the baseline between them as the map has it, multiplied by the local
  scale (the mean of the two keyframes' log scales) -- a Sim(3) edge, as monocular SLAM's
  scale-drift-aware pose graphs use. The map's shape, including across loops, and its length
  ratios between neighbouring intervals are kept; only a slowly varying scale is given up.
- A random-walk prior on the log scale between consecutive keyframes, the drift SfM is allowed:
  without it the per-keyframe scales would be free and the visual baselines would say nothing.
  The accelerometer then sets the scale's level everywhere along the walk.
- Gauge: gravity is fixed at 9.80665 m/s^2 on +y (roll and pitch stay free, set by gravity), the
  first keyframe stays at its position (the map's origin), and yaw about gravity is held, since
  nothing observes it.

An earlier form kept only the baselines' directions, which leaves the scale free too. It failed on
a noisy synthetic walk: a walk that runs mostly straight has nearly parallel baselines, whose
directions say little about how far apart its keyframes are, so the along-track positions fell to
the accelerometer alone -- 4.9 m median along-track error against 0.6 m across it, and windows
whose scale was off by up to 20%.

The IMU groups' noise is re-estimated from the data (variance component estimation:
sigma_g^2 <- sigma_g^2 * sum(r_g^2) / redundancy_g), so the result does not hinge on the noise
densities below, which are starting points only. The X4's IMU has no published noise figures, and
walking vibration dominates them anyway. The visual groups' sigmas stay fixed, deliberately: their
"measurements" are read off one set of poses, so they always agree with one another exactly, and
the estimate would read that as noiselessness -- on a noisy synthetic walk it shrank them twenty-
fold and froze the drift it was meant to remove. How well the images actually pin the map's shape
is a question for its points, which this graph does not see; the bundle adjustment that follows
answers it.

The output is the keyframes' refined poses with their positions' standard errors. The
reconstructor carries them back into the map through COLMAP's pose-prior bundle adjustment
(points and poses together, where the reprojection errors weigh the IMU's positions against the
images) and judges the result there: refitting `imu_scale` to the refined map is no test of it,
since the map has just been fitted to the same IMU.

Scipy is needed, as for imu_scale: the package's `imu` extra.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from scipy.optimize import least_squares
from scipy.sparse import lil_matrix
from scipy.spatial.transform import Rotation

from .imu_scale import GRAVITY, Keyframes, Sync, integrate_gyro, preintegrate, sample_at
from .motion import Imu

Floats = NDArray[np.float64]
Ints = NDArray[np.intp]

# Starting noise, rescaled per group by variance component estimation; continuous-time densities.
GYRO_NOISE = 2e-3  # rad/s/sqrt(Hz)
ACCEL_NOISE = 3e-2  # m/s^2/sqrt(Hz)
VISUAL_ROTATION_SIGMA = math.radians(0.1)
VISUAL_POSITION_SIGMA_M = 0.05  # per axis of a baseline, after its local scale
# The log scale's random walk per keyframe interval. Seen in practice: +-5% between 30 s windows of
# ~30 intervals each, about 1% per interval as a random walk; twice that leaves the IMU room.
SCALE_DRIFT_SIGMA = 0.02
MIN_SHARED_POINTS = 30  # below this a pair's relative pose is not trusted as an edge
VCE_ROUNDS = 4
VCE_CLIP = 5.0  # normalised residuals beyond this count as this much in the variance estimate
VCE_FACTOR_RANGE = (0.05, 50.0)  # how far a group's sigma may move from its starting value
ROBUST_SCALE = 3.0  # soft-L1 knee, in sigmas: aliased edges are down-weighted, not trusted
MAX_EVALUATIONS = 200  # per solve
ORIGIN_SIGMA_M = 1e-3
YAW_SIGMA_RAD = 1e-4
GYRO_BIAS_PRIOR = 5e-3  # rad/s about the sync's estimate
ACCEL_BIAS_PRIOR = 0.3  # m/s^2 about imu_scale's estimate
BIAS_JACOBIAN_STEP = 1e-4  # rad/s, for the gyro turn's numerical bias Jacobian

GROUPS = ("imu_rotation", "imu_velocity", "imu_position", "visual_rotation", "visual_translation", "scale_drift")
# See the module docstring for why the visual groups are not among these.
ESTIMATED_GROUPS = ("imu_rotation", "imu_velocity", "imu_position", "scale_drift")
ROWS_PER = {g: 1 if g == "scale_drift" else 3 for g in GROUPS}


@dataclass(frozen=True)
class Refined:
    position: Floats  # (n, 3) camera centres, metres
    world_from_cam: Rotation  # (n,)
    position_sigma_m: Floats  # (n,) RMS of each position's marginal standard error over the axes
    velocity: Floats  # (n, 3) m/s
    scale: Floats  # (n,) metres per (globally scaled) map unit, local to each keyframe
    gyro_bias: Floats  # rad/s
    accel_bias: Floats  # m/s^2
    report: dict[str, Any]


@dataclass(frozen=True)
class _Edges:
    i: Ints
    j: Ints
    rotation: Rotation  # body_i_from_body_j, as the map has it
    baseline: Floats  # (m, 3) p_j - p_i in body i, as the map has it


def _edges(keys: Keyframes, world_from_body: Rotation, covisible: NDArray[np.int64]) -> _Edges:
    """The visual edges among `covisible` rows (i, j, shared points) worth keeping."""
    if len(covisible) == 0:
        empty = np.zeros(0, dtype=np.intp)
        return _Edges(empty, empty, Rotation.identity(0), np.zeros((0, 3)))
    i, j, shared = (covisible[:, c].astype(np.intp) for c in range(3))
    i, j = np.minimum(i, j), np.maximum(i, j)
    keep = (shared >= MIN_SHARED_POINTS) & (i != j)
    i, j = i[keep], j[keep]
    rotation = world_from_body[i].inv() * world_from_body[j]
    baseline = world_from_body[i].inv().apply(keys.position[j] - keys.position[i])
    return _Edges(i, j, rotation, baseline)


def _gyro_turn_jacobian(imu: Imu, keys: Keyframes, sync: Sync) -> tuple[Rotation, Floats]:
    """Each interval's gyro turn at the sync's bias, and its Jacobian in that bias: turn(b) ~
    turn(b0) * Exp(J (b - b0))."""
    k = sample_at(imu, keys.t_s + sync.offset_s)
    base = integrate_gyro(imu, sync.gyro_bias)
    turn = base[k[:-1]].inv() * base[k[1:]]
    jacobian = np.empty((len(k) - 1, 3, 3))
    for axis in range(3):
        step = np.zeros(3)
        step[axis] = BIAS_JACOBIAN_STEP
        moved = integrate_gyro(imu, sync.gyro_bias + step)
        jacobian[:, :, axis] = (turn.inv() * (moved[k[:-1]].inv() * moved[k[1:]])).as_rotvec() / BIAS_JACOBIAN_STEP
    return turn, jacobian


class _Problem:
    """Residuals over x = [rotation corrections | positions | velocities | log scales | gyro bias |
    accel bias], each block per keyframe in capture order."""

    def __init__(self, keys: Keyframes, imu: Imu, sync: Sync, accel_bias: Floats, edges: _Edges) -> None:
        n = len(keys.t_s)
        self.n = n
        self.gravity = np.array([0.0, GRAVITY, 0.0])
        self.body0 = keys.world_from_cam * sync.cam_from_imu
        self.origin = keys.position[0].copy()
        self.gyro_bias0 = sync.gyro_bias.copy()
        self.accel_bias0 = accel_bias.copy()
        intervals = preintegrate(keys, imu, sync)
        self.dt = np.array([item.dt for item in intervals])
        self.alpha = np.stack([item.alpha for item in intervals])
        self.beta = np.stack([item.beta for item in intervals])
        self.d_alpha = np.stack([item.d_alpha_d_bias for item in intervals])
        self.d_beta = np.stack([item.d_beta_d_bias for item in intervals])
        self.turn, self.d_turn = _gyro_turn_jacobian(imu, keys, sync)
        self.edges = edges
        self.set_factors(dict.fromkeys(GROUPS, 1.0))

    def set_factors(self, factors: dict[str, float]) -> None:
        self.factors = dict(factors)
        root_dt = np.sqrt(self.dt)
        edges = len(self.edges.i)
        self.sigma = {
            "imu_rotation": factors["imu_rotation"] * GYRO_NOISE * root_dt,
            "imu_velocity": factors["imu_velocity"] * ACCEL_NOISE * root_dt,
            "imu_position": factors["imu_position"] * ACCEL_NOISE * self.dt**1.5 / math.sqrt(3.0),
            "visual_rotation": factors["visual_rotation"] * VISUAL_ROTATION_SIGMA * np.ones(edges),
            "visual_translation": factors["visual_translation"] * VISUAL_POSITION_SIGMA_M * np.ones(edges),
            "scale_drift": factors["scale_drift"] * SCALE_DRIFT_SIGMA * np.ones(self.n - 1),
        }

    # x layout: blocks of 3n (rotation, position, velocity), then n log scales, then 3 + 3 biases.
    def _offsets(self) -> tuple[int, int, int, int, int, int]:
        n = self.n
        return 0, 3 * n, 6 * n, 9 * n, 10 * n, 10 * n + 3

    def unpack(self, x: Floats) -> tuple[Rotation, Floats, Floats, Floats, Floats, Floats]:
        n = self.n
        rot, pos, vel, scale, gyro, accel = self._offsets()
        body = Rotation.from_rotvec(x[rot:pos].reshape(n, 3)) * self.body0
        return (
            body,
            x[pos:vel].reshape(n, 3),
            x[vel:scale].reshape(n, 3),
            x[scale:gyro],
            x[gyro:accel],
            x[accel : accel + 3],
        )

    def initial(self, position: Floats, velocity: Floats) -> Floats:
        return np.concatenate([
            np.zeros(3 * self.n),
            position.ravel(),
            velocity.ravel(),
            np.zeros(self.n),
            self.gyro_bias0,
            self.accel_bias0,
        ])

    def group_residuals(self, x: Floats) -> dict[str, Floats]:
        """Unweighted residuals per group, one row of 3 per interval or edge."""
        body, position, velocity, log_scale, gyro_bias, accel_bias = self.unpack(x)
        start, end = body[:-1], body[1:]
        to_start = start.inv()
        turn = self.turn * Rotation.from_rotvec(np.einsum("nij,j->ni", self.d_turn, gyro_bias - self.gyro_bias0))
        dt = self.dt[:, None]
        e = self.edges
        if len(e.i):
            local_scale = np.exp(0.5 * (log_scale[e.i] + log_scale[e.j]))[:, None]
            visual_rotation = (e.rotation.inv() * body[e.i].inv() * body[e.j]).as_rotvec()
            visual_translation = body[e.i].inv().apply(position[e.j] - position[e.i]) - local_scale * e.baseline
        else:
            visual_rotation = visual_translation = np.zeros((0, 3))
        return {
            "imu_rotation": (turn.inv() * to_start * end).as_rotvec(),
            "imu_velocity": to_start.apply(velocity[1:] - velocity[:-1] - self.gravity * dt)
            - (self.beta + np.einsum("nij,j->ni", self.d_beta, accel_bias)),
            "imu_position": to_start.apply(
                position[1:] - position[:-1] - velocity[:-1] * dt - 0.5 * self.gravity * dt**2
            )
            - (self.alpha + np.einsum("nij,j->ni", self.d_alpha, accel_bias)),
            "visual_rotation": visual_rotation,
            "visual_translation": visual_translation,
            "scale_drift": np.diff(log_scale)[:, None],
        }

    def prior_residuals(self, x: Floats) -> Floats:
        _, position, _, _, gyro_bias, accel_bias = self.unpack(x)
        return np.concatenate([
            (position[0] - self.origin) / ORIGIN_SIGMA_M,
            [x[1] / YAW_SIGMA_RAD],  # the first keyframe's correction about +y (gravity)
            (gyro_bias - self.gyro_bias0) / GYRO_BIAS_PRIOR,
            (accel_bias - self.accel_bias0) / ACCEL_BIAS_PRIOR,
        ])

    def __call__(self, x: Floats) -> Floats:
        groups = self.group_residuals(x)
        weighted = [(groups[g] / self.sigma[g][:, None]).ravel() for g in GROUPS]
        return np.concatenate([*weighted, self.prior_residuals(x)])

    def rows(self) -> dict[str, slice]:
        """Where each group's rows sit in the residual vector."""
        out: dict[str, slice] = {}
        start = 0
        for g in GROUPS:
            count = ROWS_PER[g] * len(self.sigma[g])
            out[g] = slice(start, start + count)
            start += count
        return out

    def sparsity(self) -> Any:
        n = self.n
        intervals = n - 1
        edges = len(self.edges.i)
        rot, pos, vel, scale, gyro, accel = self._offsets()
        rows = 3 * (3 * intervals + 2 * edges) + intervals + 3 + 1 + 3 + 3
        pattern = lil_matrix((rows, 10 * n + 6), dtype=np.int8)

        def mark(row: int, keyframe: int, block_start: int) -> None:
            pattern[row : row + 3, block_start + 3 * keyframe : block_start + 3 * keyframe + 3] = 1

        row = 0
        for group in range(3):  # imu rotation, velocity, position
            for i in range(intervals):
                mark(row, i, rot)
                mark(row, i + 1, rot)
                if group == 0:
                    pattern[row : row + 3, gyro : gyro + 3] = 1
                else:
                    mark(row, i, vel)
                    mark(row, i + 1, vel)
                    if group == 2:
                        mark(row, i, pos)
                        mark(row, i + 1, pos)
                    pattern[row : row + 3, accel : accel + 3] = 1
                row += 3
        for group in range(2):  # visual rotation, translation
            for a, b in zip(self.edges.i.tolist(), self.edges.j.tolist(), strict=True):
                mark(row, a, rot)
                mark(row, b, rot)
                if group == 1:
                    mark(row, a, pos)
                    mark(row, b, pos)
                    pattern[row : row + 3, scale + a] = 1
                    pattern[row : row + 3, scale + b] = 1
                row += 3
        for i in range(intervals):  # scale drift
            pattern[row, scale + i] = 1
            pattern[row, scale + i + 1] = 1
            row += 1
        mark(row, 0, pos)
        row += 3
        pattern[row, rot : rot + 3] = 1
        row += 1
        pattern[row : row + 3, gyro : gyro + 3] = 1
        row += 3
        pattern[row : row + 3, accel : accel + 3] = 1
        return pattern.tocsr()


def _redundancy(jacobian: Floats) -> tuple[Floats, Floats]:
    """Per residual, its share of the redundancy (1 - leverage), and the parameters' covariance."""
    covariance = np.linalg.pinv(jacobian.T @ jacobian)
    leverage = np.einsum("ij,jk,ik->i", jacobian, covariance, jacobian)
    return 1.0 - leverage, covariance


def _solve(problem: _Problem, x: Floats, pattern: Any) -> tuple[Floats, Floats, Floats, bool, float]:
    solution = least_squares(
        problem,
        x,
        jac_sparsity=pattern,
        method="trf",
        loss="soft_l1",
        f_scale=ROBUST_SCALE,
        x_scale="jac",
        max_nfev=MAX_EVALUATIONS,
    )
    jacobian = solution.jac.toarray() if hasattr(solution.jac, "toarray") else np.asarray(solution.jac)
    return solution.x, solution.fun, jacobian, bool(solution.success), float(solution.cost)


def _rms_deg(rotvecs: Floats) -> float | None:
    return float(np.degrees(np.sqrt(np.mean(np.sum(rotvecs**2, axis=1))))) if len(rotvecs) else None


def _rms(vectors: Floats) -> float | None:
    return float(np.sqrt(np.mean(np.sum(vectors**2, axis=1)))) if len(vectors) else None


def refine(
    keys: Keyframes,
    imu: Imu,
    sync: Sync,
    accel_bias: Floats,
    covisible: NDArray[np.int64],
) -> Refined:
    """Solve `keys` -- metric, gravity on +y, in capture order -- jointly against the IMU.

    `covisible` holds (i, j, shared points) rows indexing `keys`, for the pairs of keyframes that
    see the same map points. `sync` and `accel_bias` are imu_scale's estimates for this map.
    """
    n = len(keys.t_s)
    if n < 3:
        raise ValueError(f"only {n} keyframes; the IMU needs at least two intervals")
    edges = _edges(keys, keys.world_from_cam * sync.cam_from_imu, covisible)
    problem = _Problem(keys, imu, sync, accel_bias, edges)
    factors = dict(problem.factors)
    x = problem.initial(keys.position, np.gradient(keys.position, keys.t_s, axis=0))
    pattern = problem.sparsity()
    rows = problem.rows()
    history: list[dict[str, Any]] = []
    for _round in range(VCE_ROUNDS):
        x, residual, jacobian, _converged, cost = _solve(problem, x, pattern)
        share, _covariance = _redundancy(jacobian)
        round_report: dict[str, Any] = {"cost": cost, "groups": {}}
        for g in GROUPS:
            chosen = rows[g]
            if chosen.stop == chosen.start:
                continue
            redundancy = float(np.sum(share[chosen]))
            round_report["groups"][g] = {
                "rms_sigma": float(np.sqrt(np.mean(residual[chosen] ** 2))),
                "redundancy": redundancy,
                "factor": factors[g],
            }
            if g in ESTIMATED_GROUPS and redundancy > 1.0:
                clipped = np.minimum(np.abs(residual[chosen]), VCE_CLIP)
                low, high = VCE_FACTOR_RANGE
                factors[g] = float(np.clip(factors[g] * math.sqrt(float(np.sum(clipped**2)) / redundancy), low, high))
        history.append(round_report)
        problem.set_factors(factors)

    # Once more at the final weights, so the errors reported describe that solution.
    x, _residual, jacobian, converged, _cost = _solve(problem, x, pattern)
    _share, covariance = _redundancy(jacobian)
    body, position, velocity, log_scale, gyro_bias, accel_bias_out = problem.unpack(x)
    _rot, pos, _vel, _scale, _gyro, _accel = problem._offsets()  # noqa: SLF001 — same module
    position_variance = np.diagonal(covariance)[pos : pos + 3 * n].reshape(n, 3)
    position_sigma = np.sqrt(np.mean(position_variance, axis=1))

    groups = problem.group_residuals(x)
    correction = np.linalg.norm(position - keys.position, axis=1)
    scale = np.exp(log_scale)
    report = {
        "keyframes": n,
        "visual_edges": len(edges.i),
        "factors": factors,
        "rounds": history,
        "converged": converged,
        "imu_rotation_rms_deg": _rms_deg(groups["imu_rotation"]),
        "imu_position_rms_m": _rms(groups["imu_position"]),
        "visual_rotation_rms_deg": _rms_deg(groups["visual_rotation"]),
        "visual_translation_rms_m": _rms(groups["visual_translation"]),
        "local_scale": {"min": float(scale.min()), "max": float(scale.max()), "median": float(np.median(scale))},
        "position_correction_m": {"median": float(np.median(correction)), "max": float(np.max(correction))},
        "path_length_m": {
            "before": float(np.sum(np.linalg.norm(np.diff(keys.position, axis=0), axis=1))),
            "after": float(np.sum(np.linalg.norm(np.diff(position, axis=0), axis=1))),
        },
        "position_sigma_m": {"median": float(np.median(position_sigma)), "max": float(np.max(position_sigma))},
        "gyro_bias_deg_s": np.degrees(gyro_bias).tolist(),
        "accel_bias_mps2": accel_bias_out.tolist(),
    }
    return Refined(
        position=position,
        world_from_cam=body * sync.cam_from_imu.inv(),
        position_sigma_m=position_sigma,
        velocity=velocity,
        scale=scale,
        gyro_bias=gyro_bias,
        accel_bias=accel_bias_out,
        report=report,
    )
