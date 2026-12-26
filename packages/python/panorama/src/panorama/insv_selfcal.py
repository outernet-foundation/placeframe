"""Find an .insv camera's stitch correction (see insv_correction) from a recording of its own.

No Insta360 Studio export and no survey: a first map of the recording, built from the uncorrected
stitch, supplies roughly where each frame was; features matched afresh between the uncorrected frames
supply the evidence; and the lens errors are solved together with the poses and points. The same
landmark crosses different parts of both lenses as the camera moves and turns, so only one lens
correction makes all its sightings agree.

The matches are made again, not taken from the map: the map discarded sightings that disagreed with
the uncorrected lens model, which are the ones that show its error.

Each sighting is a factory-model ray `a` of one lens, at row q, in one frame. Its corrected ray
a + e(a) must point along

    R^T (X - C - q * readout * V) - (lens 1's centre, for lens 1)

R, C the frame's pose, V its velocity (the rolling shutter also spreads the camera's position), X the
landmark. The readout time, gyro and lens separation come from the file. Solved by Gauss-Newton with
the points eliminated and a Cauchy loss, which outvotes wrong matches and moving things.

How far to trust it is judged without outside data: the walk's two halves are solved apart, and each
half's correction is tried on the other's sightings.

Scipy, OpenCV and PyAV are needed: the package's `imu` and `video` extras.
"""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor
from dataclasses import dataclass, replace
from multiprocessing import get_context
from pathlib import Path
from typing import Any, cast

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233

from . import insv
from .insv_correction import (
    TERMS_PER_LENS,
    StitchCorrection,
    calibration_id,
    camera_rate,
    correction_basis,
    offset,
)
from .motion import Imu

Floats = NDArray[np.float64]
Ints = NDArray[np.int64]
Matcher = Callable[[NDArray[np.float32], NDArray[np.float32]], tuple[Ints, Ints]]
Log = Callable[[str], None]

ARCMIN = float(np.radians(1 / 60))
PANO_WIDTH = 3840  # of the stitch features are found in
FACE_SIZE, FACE_FOV_DEG, FACE_FEATURES = 1100, 100.0, 4000
MATCH_BLOCK, MATCH_THREADS = 2048, 6
RATIO = 0.8  # of a match's descriptor distance to the runner-up's
BAND_DEG = 4.0  # rays this close to equally far off both lenses' axes are blended from both, so unused
NEIGHBOURS = (1, 2, 3, 4, 6, 8, 12)  # frames apart
REVISIT_DISTANCE_M, MAX_REVISIT_PAIRS = 8.0, 600
GATES_ARCMIN = (60.0, 30.0)  # epipolar, first with no correction and then with the first round's
MIN_TRACK, MAX_POINTS = 4, 25000
MIN_PARALLAX_DEG = 1.0
LOSS_ARCMIN = 2.0
START_GYRO_OFFSET_S = -0.07  # solved for; an X4 reaches this from anywhere within 0.07 s
TURN_SIGMA, TERMS_SIGMA, GYRO_OFFSET_SIGMA_S = 0.05, 0.02, 0.2  # weak: they only settle what nothing observes
PARAMETERS = 3 + 2 * TERMS_PER_LENS + 1  # lens 1's turn, both lenses' terms, the gyro offset


# --- the evidence --------------------------------------------------------------------------------


@dataclass(frozen=True)
class FrameFeatures:
    rays: Floats  # factory-model, lens 0 axes
    descriptors: NDArray[np.float32]
    lens: Ints
    usable: NDArray[np.bool_]  # outside the blended band


def _faces() -> list[Floats]:
    def turn(yaw: float, pitch: float) -> Floats:
        a, b = np.radians([yaw, pitch])
        about_y = np.array([[np.cos(a), 0, np.sin(a)], [0, 1, 0], [-np.sin(a), 0, np.cos(a)]])
        return about_y @ np.array([[1, 0, 0], [0, np.cos(b), -np.sin(b)], [0, np.sin(b), np.cos(b)]])

    return [turn(yaw, 0) for yaw in (0, 90, 180, 270)] + [turn(0, 90), turn(0, -90)]


def _features(pano: insv.Image, lens1_axis: Floats) -> FrameFeatures:
    """RootSIFT on six pinhole faces of an uncorrected panorama."""
    import cv2

    grey = cv2.cvtColor(pano, cv2.COLOR_BGR2GRAY)
    height, width = grey.shape
    grey = np.hstack([grey[:, -8:], grey, grey[:, :8]])
    focal, half = FACE_SIZE / 2 / np.tan(np.radians(FACE_FOV_DEG / 2)), FACE_SIZE / 2 - 0.5
    u, v = np.meshgrid(np.arange(FACE_SIZE), np.arange(FACE_SIZE))
    face_rays = np.stack([(u - half) / focal, (v - half) / focal, np.ones_like(u, dtype=np.float64)], -1)
    face_rays /= np.linalg.norm(face_rays, axis=-1, keepdims=True)
    sift = cv2.SIFT.create(nfeatures=FACE_FEATURES, contrastThreshold=0.02)
    rays: list[Floats] = []
    descriptors: list[NDArray[np.float32]] = []
    for turn in _faces():
        d = face_rays @ turn.T
        x = (np.arctan2(d[..., 0], d[..., 2]) / (2 * np.pi) + 0.5) * width - 0.5 + 8
        y = (np.arcsin(np.clip(d[..., 1], -1, 1)) / np.pi + 0.5) * height - 0.5
        face = cv2.remap(grey, x.astype(np.float32), y.astype(np.float32), cv2.INTER_LINEAR)
        keypoints, found = sift.detectAndCompute(face, None)  # pyright: ignore[reportArgumentType, reportCallIssue]
        if not keypoints:
            continue
        points = np.array([k.pt for k in keypoints], dtype=np.float64)
        inside = (np.abs(points - half) < FACE_SIZE * 0.46).all(1)
        r = np.column_stack([(points - half) / focal, np.ones(len(points))])[inside]
        rays.append(r / np.linalg.norm(r, axis=1, keepdims=True) @ turn.T)
        descriptors.append(np.asarray(found, dtype=np.float32)[inside])
    if not rays:
        empty = np.zeros((0, 3))
        return FrameFeatures(empty, np.zeros((0, 128), np.float32), np.zeros(0, np.int64), np.zeros(0, np.bool_))
    all_rays, d = np.vstack(rays), np.vstack(descriptors)
    root = np.sqrt(d / np.maximum(d.sum(1, keepdims=True), 1e-9)).astype(np.float32)
    lens, usable = _lens_of(all_rays, lens1_axis)
    return FrameFeatures(all_rays, root, lens, usable)


def _lens_of(rays: Floats, lens1_axis: Floats) -> tuple[Ints, NDArray[np.bool_]]:
    off0 = np.degrees(np.arccos(np.clip(rays[:, 2], -1, 1)))
    off1 = np.degrees(np.arccos(np.clip(rays @ lens1_axis, -1, 1)))
    return (off1 < off0).astype(np.int64), np.abs(off0 - off1) > BAND_DEG


def _features_at(task: tuple[Path, list[int], insv.DualFisheye]) -> list[tuple[int, FrameFeatures]]:
    import cv2

    cv2.setNumThreads(2)
    path, indices, calibration = task
    return [
        (index, _features(insv.stitch(calibration, a, b, PANO_WIDTH), calibration.lens1_to_lens0[:, 2]))
        for index, a, b in insv.lens_pairs_in(path, indices)
    ]


def frame_features(path: Path, indices: list[int], calibration: insv.DualFisheye, workers: int) -> list[FrameFeatures]:
    """Each frame's features, in the order asked for."""
    size = -(-len(indices) // (2 * workers))
    tasks = [(path, indices[i : i + size], calibration) for i in range(0, len(indices), size)]
    found: dict[int, FrameFeatures] = {}
    # spawned, not forked: a fork copies the locks of the threads OpenCV and PyAV have already started, and hangs
    with ProcessPoolExecutor(workers, mp_context=get_context("spawn")) as pool:
        for part in pool.map(_features_at, tasks):
            found.update(part)
    missing = [i for i in indices if i not in found]
    if missing:
        raise ValueError(f"{path.name}: could not decode frames {missing[:5]}")
    return [found[i] for i in indices]


def numpy_matcher(a: NDArray[np.float32], b: NDArray[np.float32]) -> tuple[Ints, Ints]:
    """Each descriptor of `a` with its nearest in `b`, where the runner-up is clearly further."""
    if len(a) == 0 or len(b) < 2:
        return np.zeros(0, np.int64), np.zeros(0, np.int64)
    first: list[Ints] = []
    second: list[Ints] = []
    for start in range(0, len(a), MATCH_BLOCK):
        similarity = a[start : start + MATCH_BLOCK] @ b.T
        rows = np.arange(len(similarity))
        nearest = similarity.argmax(1)
        best = similarity[rows, nearest]
        similarity[rows, nearest] = -1
        runner_up = similarity.max(1)
        clear = np.where(np.maximum(2 - 2 * best, 0) < RATIO**2 * np.maximum(2 - 2 * runner_up, 0))[0]
        first.append(start + clear)
        second.append(nearest[clear])
    return np.concatenate(first), np.concatenate(second)


def frame_pairs(positions_m: Floats) -> list[tuple[int, int]]:
    """Frames near in time, and an even sample of those that come back near an earlier place."""
    n = len(positions_m)
    near = [(i, i + d) for i in range(n) for d in NEIGHBOURS if i + d < n]
    i, j = np.triu_indices(n, NEIGHBOURS[-1] + 1)
    back = np.where(np.linalg.norm(positions_m[i] - positions_m[j], axis=1) < REVISIT_DISTANCE_M)[0]
    if len(back) > MAX_REVISIT_PAIRS:
        back = back[np.linspace(0, len(back) - 1, MAX_REVISIT_PAIRS).astype(np.int64)]
    return near + [(int(i[k]), int(j[k])) for k in back]


# --- the problem ---------------------------------------------------------------------------------


@dataclass(frozen=True)
class Recording:
    """What the file itself says."""

    calibration: insv.DualFisheye
    imu: Imu
    times_s: Floats  # of the frames used, IMU clock, counted from the last (see insv_correction.frame_rates)
    readout_s: float
    lens1_centre: Floats  # in map units, lens 0 axes


@dataclass(frozen=True)
class Sightings:
    rays: Floats
    frame: Ints
    lens: Ints
    point: Ints


@dataclass(frozen=True)
class Solution:
    world_from_lens0: Floats
    centres: Floats
    points: Floats
    parameters: Floats
    residual_arcmin: Floats
    cost: float  # mean robust cost per sighting, arcmin^2


def velocities(times_s: Floats, centres: Floats) -> Floats:
    from scipy.interpolate import CubicSpline

    return CubicSpline(times_s, centres)(times_s, 1)


def _skew(v: Floats) -> Floats:
    k = np.zeros((len(v), 3, 3))
    k[:, 0, 1], k[:, 0, 2], k[:, 1, 2] = -v[:, 2], v[:, 1], -v[:, 0]
    return k - np.swapaxes(k, 1, 2)


def _rotations(w: Floats) -> Floats:
    from scipy.spatial.transform import Rotation

    return Rotation.from_rotvec(w).as_matrix()


class _Problem:
    def __init__(self, recording: Recording, sightings: Sightings) -> None:
        self.rec, self.s = recording, sightings
        self.q = np.zeros(len(sightings.rays))
        self.basis = np.zeros((len(sightings.rays), 3, TERMS_PER_LENS))
        for k in (0, 1):
            mine = sightings.lens == k
            self.q[mine], self.basis[mine] = correction_basis(k, sightings.rays[mine], recording.calibration)
        self.sigma = np.concatenate([
            np.full(3, TURN_SIGMA),
            np.full(2 * TERMS_PER_LENS, TERMS_SIGMA),
            [GYRO_OFFSET_SIGMA_S],
        ])

    def corrected(self, g: Floats) -> Floats:
        s, rec = self.s, self.rec
        rate = camera_rate(rec.imu, rec.times_s + g[-1])
        out = s.rays + rec.readout_s * self.q[:, None] * np.cross(rate[s.frame], s.rays)
        for k in (0, 1):
            mine = s.lens == k
            out[mine] += self.basis[mine] @ g[3 + k * TERMS_PER_LENS : 3 + (k + 1) * TERMS_PER_LENS]
        one = s.lens == 1
        out[one] += np.cross(g[:3], s.rays[one])
        return out

    def residuals(
        self, turn: Floats, centres: Floats, points: Floats, g: Floats, velocity: Floats
    ) -> tuple[Floats, Floats, Floats, Floats]:
        """(residual, unit direction to the point, its distance, the corrected ray's length)."""
        s, rec = self.s, self.rec
        towards = points[s.point] - centres[s.frame] - (self.q * rec.readout_s)[:, None] * velocity[s.frame]
        d = np.einsum("nji,nj->ni", turn[s.frame], towards) - s.lens[:, None] * rec.lens1_centre
        distance = np.maximum(np.linalg.norm(d, axis=1, keepdims=True), 1e-9)
        ray = self.corrected(g)
        length = np.linalg.norm(ray, axis=1, keepdims=True)
        return ray / length - d / distance, d / distance, distance, length

    def cost(self, residual: Floats, g: Floats) -> float:
        k = LOSS_ARCMIN * ARCMIN
        robust = k * k * np.log1p((residual**2).sum(1) / k**2).sum()
        return float(robust + (k * 0.05) ** 2 * ((g / self.sigma) ** 2).sum())


def solve(
    recording: Recording,
    sightings: Sightings,
    world_from_lens0: Floats,
    centres: Floats,
    points: Floats,
    parameters: Floats,
    hold_correction: bool = False,
    iterations: int = 25,
    log: Log | None = None,
) -> Solution:
    """Poses, points and (unless held) the correction that best explain the sightings."""
    from scipy import sparse

    problem, s = _Problem(recording, sightings), sightings
    turn, centres, points, g = world_from_lens0.copy(), centres.copy(), points.copy(), parameters.copy()
    frames, n_points, k = len(turn), len(points), LOSS_ARCMIN * ARCMIN
    pose_n, prior = 6 * frames, (k * 0.05) ** 2 / problem.sigma**2
    velocity = velocities(recording.times_s, centres)
    residual, unit, distance, length = problem.residuals(turn, centres, points, g, velocity)
    cost, damping = problem.cost(residual, g), 1e-4
    rows = (3 * s.point[:, None, None] + np.arange(3)[None, :, None]).repeat(6, 2).ravel()
    columns = (6 * s.frame[:, None, None] + np.arange(6)[None, None, :]).repeat(3, 1).ravel()
    block = 3 * np.arange(n_points)[:, None, None]
    block_rows = (block + np.arange(3)[None, :, None]).repeat(3, 2).ravel()
    block_columns = (block + np.arange(3)[None, None, :]).repeat(3, 1).ravel()
    of_frame = [np.where(s.frame == f)[0] for f in range(frames)]

    def per_point(values: Floats) -> Floats:
        flat = values.reshape(len(values), -1)
        summed = np.stack([np.bincount(s.point, column, n_points) for column in flat.T], -1)
        return np.asarray(summed.reshape(n_points, *values.shape[1:]), dtype=np.float64)

    for iteration in range(iterations):
        weight = 1 / (1 + (residual**2).sum(1) / k**2)
        tangent = np.eye(3) - unit[:, :, None] * unit[:, None, :]
        scaled = tangent / distance[:, :, None]
        by_point = -scaled @ np.swapaxes(turn[s.frame], 1, 2)
        lever = unit * distance + s.lens[:, None] * recording.lens1_centre
        by_pose = np.concatenate([-scaled @ _skew(lever), -by_point], -1)
        by_g = np.zeros((len(residual), 3, PARAMETERS))
        if not hold_correction:
            one = s.lens == 1
            by_g[one, :, :3] = -_skew(s.rays[one])
            for lens in (0, 1):
                mine = np.where(s.lens == lens)[0]
                first = 3 + lens * TERMS_PER_LENS
                by_g[mine, :, first : first + TERMS_PER_LENS] = problem.basis[mine]
            times = recording.times_s + g[-1]
            change = (camera_rate(recording.imu, times + 0.004) - camera_rate(recording.imu, times - 0.004)) / 0.008
            by_g[:, :, -1] = recording.readout_s * problem.q[:, None] * np.cross(change[s.frame], s.rays)
            by_g = tangent @ by_g / length[:, :, None]

        weighted = by_point * weight[:, None, None]
        point_h = per_point(np.einsum("nia,nib->nab", weighted, by_point))
        point_b = per_point(np.einsum("nia,ni->na", weighted, residual))
        cross_pose = sparse.csr_matrix(
            (np.einsum("nia,nib->nab", weighted, by_pose).ravel(), (rows, columns)), shape=(3 * n_points, pose_n)
        )
        cross_g = per_point(np.einsum("nia,nib->nab", weighted, by_g))
        h, b = np.zeros((pose_n + PARAMETERS,) * 2), np.zeros(pose_n + PARAMETERS)
        root = np.sqrt(weight)[:, None]
        flat_g = (by_g * root[:, :, None]).reshape(-1, PARAMETERS)
        flat_r = residual * root
        for f, mine in enumerate(of_frame):
            at = slice(6 * f, 6 * f + 6)
            pose = (by_pose[mine] * root[mine][:, :, None]).reshape(-1, 6)
            h[at, at], b[at] = pose.T @ pose, pose.T @ flat_r[mine].ravel()
            h[at, pose_n:] = pose.T @ (by_g[mine] * root[mine][:, :, None]).reshape(-1, PARAMETERS)
        h[pose_n:, :pose_n] = h[:pose_n, pose_n:].T
        h[pose_n:, pose_n:] = flat_g.T @ flat_g + np.diag(prior)
        b[pose_n:] = flat_g.T @ flat_r.ravel() + (0 if hold_correction else prior * g)

        new: tuple[Floats, Floats, Floats, Floats] = (turn, centres, points, g)
        new_cost = cost
        for _attempt in range(8):
            trace = np.einsum("nii->n", point_h)[:, None, None]
            inverse = cast("Floats", np.linalg.inv(point_h + (damping * trace / 3 + 1e-14) * np.eye(3)))
            half = cast("Floats", np.linalg.cholesky(inverse))
            half_t = sparse.csr_matrix(
                (np.swapaxes(half, 1, 2).ravel(), (block_rows, block_columns)), shape=(3 * n_points, 3 * n_points)
            )
            y_pose = half_t @ cross_pose
            y_g = np.einsum("nba,nbc->nac", half, cross_g).reshape(-1, PARAMETERS)
            y_b = np.einsum("nba,nb->na", half, point_b).ravel()
            reduced = h.copy()
            reduced[:pose_n, :pose_n] -= (y_pose.T @ y_pose).toarray()
            corner = y_pose.T @ y_g
            reduced[:pose_n, pose_n:] -= corner
            reduced[pose_n:, :pose_n] -= corner.T
            reduced[pose_n:, pose_n:] -= y_g.T @ y_g
            diagonal = np.diag(h)
            step = cast(
                "Floats",
                -np.linalg.solve(
                    reduced + np.diag(damping * diagonal + 1e-12 * diagonal.max()),
                    b - np.concatenate([y_pose.T @ y_b, y_g.T @ y_b]),
                ),
            )
            moved = (cross_pose @ step[:pose_n]).reshape(-1, 3) + cross_g @ step[pose_n:]
            pose_step = step[:pose_n].reshape(-1, 6)
            new = (
                turn @ _rotations(pose_step[:, :3]),
                centres + pose_step[:, 3:],
                cast("Floats", points - np.einsum("nab,nb->na", inverse, point_b + moved)),
                g + step[pose_n:],
            )
            new_cost = problem.cost(problem.residuals(*new, velocity)[0], new[3])
            if new_cost < cost:
                break
            damping *= 8
        if new_cost >= cost:
            break
        gain = (cost - new_cost) / cost
        turn, centres, points, g = new
        damping = max(damping / 5, 1e-9)
        velocity = velocities(recording.times_s, centres)
        residual, unit, distance, length = problem.residuals(turn, centres, points, g, velocity)
        cost = problem.cost(residual, g)
        if log is not None:
            log(f"iteration {iteration}: cost {cost / ARCMIN**2 / len(residual):.4f}")
        if gain < 1e-4:
            break
    errors = np.linalg.norm(residual, axis=1) / ARCMIN
    return Solution(turn, centres, points, g, errors, cost / ARCMIN**2 / len(residual))


# --- tracks --------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Matches:
    """Putative matches between features numbered through all the frames."""

    first: Ints
    second: Ints
    pairs: int


def match_frames(features: list[FrameFeatures], pairs: list[tuple[int, int]], matcher: Matcher) -> Matches:
    starts = np.concatenate([[0], np.cumsum([len(f.rays) for f in features])])

    def match(pair: tuple[int, int]) -> tuple[Ints, Ints]:
        return matcher(features[pair[0]].descriptors, features[pair[1]].descriptors)

    first: list[Ints] = []
    second: list[Ints] = []
    with ThreadPoolExecutor(MATCH_THREADS) as pool:  # numpy lets go of the interpreter while it multiplies
        matched = list(pool.map(match, pairs))
    for (i, j), (a, b) in zip(pairs, matched, strict=True):
        keep = features[i].usable[a] & features[j].usable[b]
        first.append(starts[i] + a[keep])
        second.append(starts[j] + b[keep])
    return Matches(np.concatenate(first), np.concatenate(second), len(pairs))


def build_tracks(
    recording: Recording,
    features: list[FrameFeatures],
    matches: Matches,
    world_from_lens0: Floats,
    centres: Floats,
    correction: StitchCorrection | None,
    gate_arcmin: float,
) -> tuple[Sightings, Floats]:
    """Matches that fit the poses to within the gate, joined into landmarks and triangulated."""
    from scipy.sparse import coo_matrix
    from scipy.sparse.csgraph import connected_components

    frame = np.repeat(np.arange(len(features)), [len(f.rays) for f in features])
    rays = np.concatenate([f.rays for f in features])
    lens = np.concatenate([f.lens for f in features])
    velocity = velocities(recording.times_s, centres)
    corrected, row = rays.copy(), np.zeros(len(rays))
    delay = START_GYRO_OFFSET_S if correction is None else correction.gyro_offset_s
    rate = camera_rate(recording.imu, recording.times_s + delay)
    for k in (0, 1):
        mine = lens == k
        for part in np.array_split(np.where(mine)[0], max(1, int(mine.sum()) // 200000)):
            row[part] = correction_basis(k, rays[part], recording.calibration)[0]
            if correction is not None:
                still = offset(k, rays[part], np.zeros(3), recording.calibration, correction)
                corrected[part] += still
    corrected += recording.readout_s * row[:, None] * np.cross(rate[frame], rays)
    corrected /= np.linalg.norm(corrected, axis=1, keepdims=True)
    direction = np.einsum("nij,nj->ni", world_from_lens0[frame], corrected)
    origin = centres[frame] + (row * recording.readout_s)[:, None] * velocity[frame]
    origin += np.einsum("nij,nj->ni", world_from_lens0[frame], lens[:, None] * recording.lens1_centre)

    a, b = matches.first, matches.second
    normal = np.cross(direction[a], origin[b] - origin[a])
    size = np.maximum(np.linalg.norm(normal, axis=1), 1e-9)
    fits = np.abs((normal * direction[b]).sum(1)) / size < gate_arcmin * ARCMIN
    a, b = a[fits], b[fits]
    n = len(rays)
    _count, label = connected_components(coo_matrix((np.ones(len(a)), (a, b)), shape=(n, n)), directed=False)
    used = np.unique(np.concatenate([a, b]))
    track, seen_in = label[used].astype(np.int64), frame[used]
    # a landmark seen twice in one frame joined two different things
    keys, counts = np.unique(track * len(features) + seen_in, return_counts=True)
    good = ~np.isin(track, np.unique(keys[counts > 1] // len(features)))
    used, track = used[good], track[good]
    _labels, track, lengths = np.unique(track, return_inverse=True, return_counts=True)
    good = lengths[track] >= MIN_TRACK
    used, track = used[good], np.unique(track[good], return_inverse=True)[1]
    if len(used) == 0:
        raise ValueError("no landmark was matched in enough frames: does the map belong to this recording?")

    n_points = int(track.max()) + 1
    across = np.eye(3) - direction[used][:, :, None] * direction[used][:, None, :]
    h, rhs = np.zeros((n_points, 3, 3)), np.zeros((n_points, 3))
    np.add.at(h, track, across)
    np.add.at(rhs, track, np.einsum("nij,nj->ni", across, origin[used]))
    spread = np.linalg.eigvalsh(h)[:, 0] / np.bincount(track)
    points = cast("Floats", np.linalg.solve(h + 1e-9 * np.eye(3), rhs[..., None]))[..., 0]
    towards = points[track] - origin[used]
    cosine = (towards * direction[used]).sum(1) / np.maximum(np.linalg.norm(towards, axis=1), 1e-9)
    worst = np.zeros(n_points)
    np.maximum.at(worst, track, np.arccos(np.clip(cosine, -1, 1)))
    good = np.where((spread > np.sin(np.radians(MIN_PARALLAX_DEG)) ** 2 / 2) & (worst < 60 * ARCMIN))[0]
    if len(good) > MAX_POINTS:
        good = np.sort(np.random.default_rng(0).permutation(good)[:MAX_POINTS])
    number = np.full(n_points, -1)
    number[good] = np.arange(len(good))
    kept = number[track] >= 0
    used, track = used[kept], number[track[kept]]
    return Sightings(rays[used], frame[used], lens[used], track), points[good]


def _part(
    recording: Recording, sightings: Sightings, solution: Solution, frames: Ints, min_track: int = 3
) -> tuple[Recording, Sightings, Floats, Floats, Floats]:
    """The problem restricted to some frames, and to the points still seen in enough of them."""
    number = np.full(len(solution.centres), -1)
    number[frames] = np.arange(len(frames))
    mine = number[sightings.frame] >= 0
    enough = np.bincount(sightings.point[mine], minlength=len(solution.points)) >= min_track
    mine &= enough[sightings.point]
    point_number = np.cumsum(enough) - 1
    part = Sightings(
        sightings.rays[mine],
        number[sightings.frame[mine]],
        sightings.lens[mine],
        point_number[sightings.point[mine]],
    )
    return (
        replace(recording, times_s=recording.times_s[frames]),
        part,
        solution.world_from_lens0[frames],
        solution.centres[frames],
        solution.points[enough],
    )


# --- judging -------------------------------------------------------------------------------------


def _sample_rays(limit_deg: float = 88.0) -> tuple[Floats, Floats]:
    """Rays over a lens's half in its own axes, and each one's share of the sphere."""
    theta, phi = np.meshgrid(np.radians(np.arange(2.0, limit_deg + 1, 2)), np.radians(np.arange(0.0, 360.0, 10)))
    theta, phi = theta.ravel(), phi.ravel()
    rays = np.stack([np.sin(theta) * np.cos(phi), np.sin(theta) * np.sin(phi), np.cos(theta)], 1)
    return rays, np.sin(theta)


def correction_difference_arcmin(
    calibration: insv.DualFisheye, a: StitchCorrection | None, b: StitchCorrection | None
) -> float:
    """How far apart (RMS over the sphere) two corrections put the same raw pixels, rolling shutter aside.
    A turn of the whole sphere is left out: a map absorbs it. None is no correction."""
    rays, share = _sample_rays()

    def directions(c: StitchCorrection | None) -> Floats:
        own = calibration if c is None else replace(calibration, lens1_to_lens0=c.lens1_to_lens0)
        halves = [rays, rays @ own.lens1_to_lens0.T]
        if c is not None:
            halves = [h + offset(k, h, np.zeros(3), own, c) for k, h in enumerate(halves)]
        both = np.concatenate(halves)
        return both / np.linalg.norm(both, axis=1, keepdims=True)

    x, y, w = directions(a), directions(b), np.concatenate([share, share])
    u, _s, vt = np.linalg.svd((y * w[:, None]).T @ x)
    turn = u @ np.diag([1.0, 1.0, np.linalg.det(u @ vt)]) @ vt
    return float(np.sqrt((w * ((x @ turn.T - y) ** 2).sum(1)).sum() / w.sum()) / ARCMIN)


def coverage(sightings: Sightings, calibration: insv.DualFisheye) -> int:
    """The fewest sightings in any of 24 parts of the lenses: 2 lenses x 3 rings off axis x 4 quarters."""
    fewest = len(sightings.rays)
    for k in (0, 1):
        rays = sightings.rays[sightings.lens == k] @ (np.eye(3) if k == 0 else calibration.lens1_to_lens0)
        ring = np.digitize(np.degrees(np.arccos(np.clip(rays[:, 2], -1, 1))), [40.0, 65.0])
        quarter = ((np.arctan2(rays[:, 1], rays[:, 0]) + np.pi) / (np.pi / 2)).astype(np.int64) % 4
        fewest = min(fewest, int(np.bincount(ring * 4 + quarter, minlength=12).min()))
    return fewest


# Set on one X4 recording, RP_insta_261217a: its halves differ by 0.36 of the correction and gain 42% on each
# other, and a map stitched with its correction scored as well against a laser scan as Insta360 Studio's export.
MAX_HALVES_DIFFERENCE = 0.5  # of the correction's own size: nearer each other than to no correction
MIN_HELD_OUT_GAIN = 0.10
MIN_COVERAGE = 100


def rejection(report: dict[str, Any]) -> str | None:
    """Why the correction should not be used, or None."""
    if report["fewest_sightings_in_a_lens_part"] < MIN_COVERAGE:
        return (
            f"part of a lens saw only {report['fewest_sightings_in_a_lens_part']} matched features "
            f"(at least {MIN_COVERAGE} are needed): record somewhere with more detail all round, turning more"
        )
    if report["halves_difference_arcmin"] > MAX_HALVES_DIFFERENCE * report["correction_size_arcmin"]:
        return (
            f"the walk's two halves give corrections {report['halves_difference_arcmin']:.1f} arcmin apart, "
            f"against {report['correction_size_arcmin']:.1f} for the correction itself "
            f"(at most {MAX_HALVES_DIFFERENCE:.0%} of it is accepted)"
        )
    gain = min(report["held_out_gains"])
    if gain < MIN_HELD_OUT_GAIN:
        return (
            f"a correction from one half of the walk explains the other half only {gain:.0%} better than none "
            f"(at least {MIN_HELD_OUT_GAIN:.0%} is needed)"
        )
    return None


# --- all of it -----------------------------------------------------------------------------------


def _as_correction(path: Path, recording: Recording, g: Floats) -> StitchCorrection:
    return StitchCorrection(
        calibration_id=calibration_id(path),
        readout_s=recording.readout_s,
        gyro_offset_s=float(g[-1]),
        lens1_to_lens0=recording.calibration.lens1_to_lens0,
        lens1_turn=g[:3].copy(),
        terms=g[3:-1].reshape(2, TERMS_PER_LENS).copy(),
    )


def self_calibrate(
    path: Path,
    frame_indices: list[int],
    world_from_lens0: Floats,
    centres: Floats,
    metres_per_unit: float,
    matcher: Matcher = numpy_matcher,
    workers: int = 6,
    log: Log | None = None,
) -> tuple[StitchCorrection, dict[str, Any]]:
    """The camera's correction, and a report `rejection` judges it by.

    `frame_indices` are the video frames of a map of this recording's uncorrected stitch, in order;
    `world_from_lens0` and `centres` their poses in it."""

    def say(text: str) -> None:
        if log is not None:
            log(text)

    calibration = insv.calibrate(path)
    times = insv.read_frame_times(path)
    recording = Recording(
        calibration=calibration,
        imu=insv.read_imu(path),
        times_s=times[len(times) - calibration.frame_count :][frame_indices],
        readout_s=insv.read_readout_s(path),
        lens1_centre=insv.read_lens1_offset(path) / metres_per_unit,
    )
    say(f"finding features in {len(frame_indices)} frames")
    features = frame_features(path, frame_indices, calibration, workers)
    pairs = frame_pairs(centres * metres_per_unit)
    say(f"matching {len(pairs)} pairs of frames")
    matches = match_frames(features, pairs, matcher)

    turn, at, correction = world_from_lens0, centres, None
    g = np.zeros(PARAMETERS)
    g[-1] = START_GYRO_OFFSET_S
    solution: Solution | None = None
    sightings: Sightings | None = None
    for gate in GATES_ARCMIN:
        sightings, points = build_tracks(recording, features, matches, turn, at, correction, gate)
        say(f"solving {len(sightings.rays)} sightings of {len(points)} landmarks")
        solution = solve(recording, sightings, turn, at, points, g)
        turn, at, g = solution.world_from_lens0, solution.centres, solution.parameters
        correction = _as_correction(path, recording, g)
    if solution is None or sightings is None or correction is None:
        raise AssertionError("no round was run")

    say("solving the walk's two halves apart")
    middle = len(frame_indices) // 2
    parts = [
        _part(recording, sightings, solution, np.arange(*span)) for span in ((0, middle), (middle, len(frame_indices)))
    ]
    start = np.zeros(PARAMETERS)
    start[-1] = START_GYRO_OFFSET_S
    halves = [solve(*part, start) for part in parts]
    gains: list[float] = []
    for mine, other in ((0, 1), (1, 0)):
        without = solve(*parts[mine], start, hold_correction=True).cost
        gains.append(1 - solve(*parts[mine], halves[other].parameters, hold_correction=True).cost / without)
    corrections = [_as_correction(path, recording, h.parameters) for h in halves]
    report: dict[str, Any] = {
        "frames": len(frame_indices),
        "pairs": matches.pairs,
        "landmarks": len(solution.points),
        "sightings": len(sightings.rays),
        "residual_arcmin_median": float(np.median(solution.residual_arcmin)),
        "gyro_offset_ms": correction.gyro_offset_s * 1000,
        "halves_gyro_offset_ms": [c.gyro_offset_s * 1000 for c in corrections],
        "correction_size_arcmin": correction_difference_arcmin(calibration, correction, None),
        "halves_difference_arcmin": correction_difference_arcmin(calibration, *corrections),
        "held_out_gains": gains,
        "fewest_sightings_in_a_lens_part": coverage(sightings, calibration),
    }
    report["rejected_because"] = rejection(report)
    return correction, report
