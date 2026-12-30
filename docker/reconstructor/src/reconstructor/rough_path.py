"""Two guards against a map folded by look-alike places, for walks filmed as a video.

Retrieval pairs images by appearance alone, from anywhere in the walk. Where a place repeats -- the
bays of a warehouse aisle -- a share of those pairs join different places, and they verify, because
the places really do look the same. The mapper weighs every match alike, so enough of them pointing
at the same wrong place move a whole stretch of the walk there, and the job still succeeds: one
aisle of nine-bay rack sections came out with half of itself laid 24 m over the other half.

`limit_lookalikes` (ReconstructionOptions.retrieval_max_path_distance_m) uses what the video order
gives: the frames either side of a frame are truly next to it. Their matches alone chain into a
rough path, the capture's own IMU puts it in metres, and a retrieval pair whose two frames lie
farther apart on it than the limit is dropped before mapping. The path drifts by a few metres over a
few hundred, so the limit has to be wider than that and narrower than the distance at which the
place repeats. Sequential pairs are never dropped. A pair the path cannot judge -- its frames either
side of a break in the chain, or a stretch the IMU could not scale -- is kept.

`path_jumps` looks at the finished map instead, whatever its options: consecutive frames that ended
up far farther apart than the walk's own pace allows.
"""

from __future__ import annotations

import sqlite3
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from panorama import imu_scale
from panorama.motion import MOTION_MEMBER, read_motion
from panorama.projection import opencv_from_cam
from pycolmap import Database, Rigid3d, TwoViewGeometry
from scipy.spatial.transform import Rotation

from .metrics_builder import MetricsBuilder
from .pairs import Pair, PairSource
from .rig import Rig

Floats = NDArray[np.float64]

# Matches between consecutive frames, as unit rays: how far off its epipolar plane an inlier may be.
INLIER_RAD = 0.004
RANSAC_TRIALS = 300
RANSAC_SAMPLE = 1500  # matches scored per trial, of the tens of thousands a panorama pair has
REFINE_RAD = (0.004, 0.003, 0.003, 0.002, 0.002, 0.002)
MIN_MATCHES = 30
# Two steps' lengths are compared through the points both see, where they have any depth to compare.
MIN_PARALLAX_DEG = 1.5
MIN_SHARED_POINTS = 10
# The rough path's scale only has to place a limit of several metres, so it is held to less than a
# finished map's (imu_scale.rejection): its own drift alone would fail that.
MAX_RELATIVE_SIGMA = 0.10
MAX_GRAVITY_ERROR = 0.10

# A step this many times the walk's brisk pace (its 75th-percentile speed) is a jump. The steps of a
# sound map of a steady walk stay under 1.3 times; a one-bay slip (2.5 m at 1.2 m a frame) makes 3.
JUMP_SPEED_RATIO = 2.5
PACE_PERCENTILE = 75.0
MIN_JUMP_FRAMES = 10


# --- the path through neighbouring frames ----------------------------------------------------------


@dataclass
class FrameMatches:
    """Every match between two frames, over all their views: unit rays in the rig's axes, and which
    keypoint each came from, so that a point can be followed into the next frame."""

    rays_a: Floats
    rays_b: Floats
    keys_a: NDArray[np.int64]
    keys_b: NDArray[np.int64]


@dataclass
class RoughPath:
    """Poses along the walk in unbroken stretches, each with its own origin, axes and units."""

    rotation: Floats  # (n, 3, 3) rig from stretch
    position: Floats  # (n, 3) rig centre in its stretch
    stretch: NDArray[np.intp]  # (n,)


def _epipolar_error(essential: Floats, a: Floats, b: Floats) -> Floats:
    """Sampson error of unit rays, in radians for small ones."""
    normal_b, normal_a = a @ essential.T, b @ essential
    scale = np.sqrt((np.sum(normal_b**2, 1) + np.sum(normal_a**2, 1)) / 2 + 1e-18)
    return np.abs(np.sum(b * normal_b, 1)) / scale


def _essential(a: Floats, b: Floats, weights: Floats | None = None) -> Floats:
    rows = (b[:, :, None] * a[:, None, :]).reshape(len(a), 9)
    if weights is not None:
        rows = rows * weights[:, None]
    u, _, vt = np.linalg.svd(np.linalg.eigh(rows.T @ rows)[1][:, 0].reshape(3, 3))
    return u @ np.diag([1.0, 1.0, 0.0]) @ vt


def _depths(rotation: Floats, translation: Floats, a: Floats, b: Floats) -> tuple[Floats, Floats]:
    """Distances along each ray to where the two pass closest, for b = rotation @ a + translation."""
    turned = a @ rotation.T
    cosine = np.sum(turned * b, 1)
    x, y = turned @ translation, b @ translation
    spread = 1 - cosine**2 + 1e-12
    return (cosine * y - x) / spread, (y - cosine * x) / spread


def relative_pose(matches: FrameMatches) -> tuple[Floats, Floats] | None:
    """(rotation, unit translation) taking frame a's axes to frame b's, or None on too few matches."""
    a, b = matches.rays_a, matches.rays_b
    if len(a) < MIN_MATCHES:
        return None
    rng = np.random.default_rng(0)
    sample = rng.choice(len(a), min(len(a), RANSAC_SAMPLE), replace=False)
    sample_a, sample_b = a[sample], b[sample]
    best, essential = -1, np.eye(3)
    for _ in range(RANSAC_TRIALS):
        eight = rng.choice(len(sample), 8, replace=False)
        candidate = _essential(sample_a[eight], sample_b[eight])
        support = int(np.sum(_epipolar_error(candidate, sample_a, sample_b) < INLIER_RAD))
        if support > best:
            best, essential = support, candidate
    for width in REFINE_RAD:
        error = _epipolar_error(essential, a, b)
        near = error < 3 * width
        if near.sum() < MIN_MATCHES:
            return None
        essential = _essential(a[near], b[near], 1 / (1 + (error[near] / width) ** 2))

    inliers = _epipolar_error(essential, a, b) < INLIER_RAD
    if inliers.sum() < MIN_MATCHES:
        return None
    a, b = a[inliers], b[inliers]
    u, _, vt = np.linalg.svd(essential)
    u, vt = u * np.sign(np.linalg.det(u)), vt * np.sign(np.linalg.det(vt))
    quarter = np.array([[0.0, -1.0, 0.0], [1.0, 0.0, 0.0], [0.0, 0.0, 1.0]])
    candidates = [(u @ w @ vt, sign * u[:, 2]) for w in (quarter, quarter.T) for sign in (1.0, -1.0)]

    def in_front(pose: tuple[Floats, Floats]) -> int:
        depth_a, depth_b = _depths(*pose, a, b)
        return int(np.sum((depth_a > 0) & (depth_b > 0)))

    return max(candidates, key=in_front)


def _point_depths(matches: FrameMatches, rotation: Floats, translation: Floats) -> tuple[dict[int, float], ...]:
    """How far each well-placed point lies from either frame, in units of the step between them."""
    a, b = matches.rays_a, matches.rays_b
    x, y, z = translation
    essential = np.array([[0.0, -z, y], [z, 0.0, -x], [-y, x, 0.0]]) @ rotation
    depth_a, depth_b = _depths(rotation, translation, a, b)
    parallax = np.sum((a @ rotation.T) * b, 1) < np.cos(np.radians(MIN_PARALLAX_DEG))
    good = (_epipolar_error(essential, a, b) < INLIER_RAD) & (depth_a > 0) & (depth_b > 0) & parallax
    return (
        dict(zip(matches.keys_a[good].tolist(), depth_a[good].tolist(), strict=True)),
        dict(zip(matches.keys_b[good].tolist(), depth_b[good].tolist(), strict=True)),
    )


def chain(steps: list[FrameMatches | None]) -> RoughPath:
    """The path through n + 1 frames from the matches of their n consecutive pairs.

    A step gives a direction but no length, so each takes its length from the points it shares with
    the step before. With too few to compare (the camera stood still, or turned on the spot) it keeps
    the last one's. A step with no relative pose at all starts a new stretch.
    """
    rotations, positions, stretches = [np.eye(3)], [np.zeros(3)], [0]
    length = 1.0
    previous: dict[int, float] | None = None
    for matches in steps:
        pose = None if matches is None else relative_pose(matches)
        if matches is None or pose is None:
            rotations.append(np.eye(3))
            positions.append(np.zeros(3))
            stretches.append(stretches[-1] + 1)
            length, previous = 1.0, None
            continue
        rotation, translation = pose
        depth_a, depth_b = _point_depths(matches, rotation, translation)
        if previous is not None:
            ratios = [previous[key] / depth for key, depth in depth_a.items() if key in previous]
            if len(ratios) >= MIN_SHARED_POINTS:
                length *= float(np.median(ratios))
        rotations.append(rotation @ rotations[-1])
        positions.append(positions[-1] - length * rotations[-1].T @ translation)
        stretches.append(stretches[-1])
        previous = depth_b
    return RoughPath(np.array(rotations), np.array(positions), np.array(stretches, dtype=np.intp))


# --- reading the matches ---------------------------------------------------------------------------

_MAX_IMAGES = 2**31 - 1  # COLMAP's pair id is image_id1 * this + image_id2


def _image_frame(image_name: str) -> tuple[str, str]:
    rig_id, camera_id, rest = image_name.split("/", 2)
    return f"{rig_id}/{camera_id}/", rest.rsplit(".", 1)[0]


def _step_matches(database_path: Path, rig: Rig, frame_ids: list[str]) -> list[FrameMatches | None]:
    """The verified matches between each frame and the next, from every pair of views they share."""
    rig_from_cam = {
        camera.image_prefix: camera.cam_from_rig.rotation.matrix().T
        for camera in rig.colmap_rig_config.cameras
        if camera.cam_from_rig is not None
    }
    index = {frame_id: i for i, frame_id in enumerate(frame_ids)}
    connection = sqlite3.connect(f"file:{database_path}?mode=ro", uri=True)
    try:
        frame_of: dict[int, int] = {}
        prefix_of: dict[int, str] = {}
        focal: dict[int, Floats] = {}
        for image_id, name, params in connection.execute(
            "SELECT i.image_id, i.name, c.params FROM images i JOIN cameras c ON c.camera_id = i.camera_id"
        ):
            prefix, frame_id = _image_frame(name)
            if prefix in rig_from_cam and frame_id in index:
                frame_of[image_id], prefix_of[image_id] = index[frame_id], prefix
                focal[image_id] = np.frombuffer(params, np.float64)

        rays: dict[int, Floats] = {}

        def rays_of(image_id: int) -> Floats:
            if image_id not in rays:
                rows, cols, data = connection.execute(
                    "SELECT rows, cols, data FROM keypoints WHERE image_id = ?", (image_id,)
                ).fetchone()
                xy = np.frombuffer(data, np.float32).reshape(rows, cols)[:, :2].astype(np.float64)
                fx, fy, cx, cy = focal[image_id][:4]
                # The views are ideal equidistant fisheyes (panorama.projection): angle = radius / f.
                offset = (xy - [cx, cy]) / [fx, fy]
                angle = np.linalg.norm(offset, axis=1)
                in_camera = np.column_stack([offset * np.sinc(angle / np.pi)[:, None], np.cos(angle)])
                rays[image_id] = in_camera @ rig_from_cam[prefix_of[image_id]].T
            return rays[image_id]

        parts: dict[int, list[FrameMatches]] = defaultdict(list)
        for pair_id, rows, data in connection.execute(
            "SELECT pair_id, rows, data FROM two_view_geometries WHERE rows > 0"
        ):
            image_b = pair_id % _MAX_IMAGES
            image_a = (pair_id - image_b) // _MAX_IMAGES
            if image_a not in frame_of or image_b not in frame_of:
                continue
            matches = np.frombuffer(data, np.uint32).reshape(rows, 2).astype(np.int64)
            columns = (0, 1)
            if frame_of[image_a] > frame_of[image_b]:
                image_a, image_b, columns = image_b, image_a, (1, 0)
            if frame_of[image_b] != frame_of[image_a] + 1:
                continue
            points_a, points_b = matches[:, columns[0]], matches[:, columns[1]]
            parts[frame_of[image_a]].append(
                FrameMatches(
                    rays_of(image_a)[points_a],
                    rays_of(image_b)[points_b],
                    (image_a << 32) + points_a,
                    (image_b << 32) + points_b,
                )
            )
    finally:
        connection.close()
    return [
        FrameMatches(
            np.concatenate([part.rays_a for part in parts[i]]),
            np.concatenate([part.rays_b for part in parts[i]]),
            np.concatenate([part.keys_a for part in parts[i]]),
            np.concatenate([part.keys_b for part in parts[i]]),
        )
        if i in parts
        else None
        for i in range(len(frame_ids) - 1)
    ]


# --- the limit -------------------------------------------------------------------------------------


def _stretch_scale(
    path: RoughPath, members: NDArray[np.intp], frame_ids: list[str], rig: Rig, motion_path: Path
) -> float | str:
    """Metres per unit of one stretch from the capture's IMU, or the reason it cannot be told."""
    if len(members) < imu_scale.MIN_KEYFRAMES:
        return f"only {len(members)} frames"
    assert rig.spherical_expansion is not None
    motion = read_motion(motion_path)
    timestamps = np.array([int(frame_ids[i]) for i in members.tolist()], dtype=np.int64)
    transposed: Floats = np.swapaxes(path.rotation[members], 1, 2)
    world_from_rig = Rotation.from_matrix(transposed)
    turns = imu_scale.body_turns(motion, timestamps, opencv_from_cam(rig.spherical_expansion.reference))
    if turns is not None:
        world_from_rig = world_from_rig * turns.inv()
    try:
        # The whole walk, not only its steady walking as for a finished map: this path's own scale
        # wanders, and leaving parts out made it 27-35% too large on two aisles against 13-17%.
        report, _ = imu_scale.fit(
            imu_scale.keyframes(motion, timestamps, path.position[members], world_from_rig),
            motion.imu,
            walking_only=False,
        )
    except Exception as error:  # noqa: BLE001 — a stretch that cannot be scaled is only left unjudged
        return f"the fit could not run: {error}"
    scale, sigma = float(report["scale"]), float(report["scale_sigma"])
    if report["sync"]["residual_deg_median"] > imu_scale.MAX_SYNC_RESIDUAL_DEG:
        return f"the gyro syncs only to {report['sync']['residual_deg_median']:.2f} deg"
    if abs(report["free_gravity_norm_mps2"] / imu_scale.GRAVITY - 1) > MAX_GRAVITY_ERROR:
        return f"gravity fits to {report['free_gravity_norm_mps2']:.2f} m/s^2"
    if scale <= 0 or sigma / scale > MAX_RELATIVE_SIGMA:
        return f"scale {scale:.4g} +- {sigma:.2g}"
    return scale


def check_can_limit(rigs: dict[str, Rig], capture_path: Path) -> None:
    """Refuse the option before any work is done on a capture it cannot be applied to."""
    for rig_id, rig in rigs.items():
        if rig.spherical_expansion is None or not (capture_path / rig_id / MOTION_MEMBER).is_file():
            raise ValueError(
                "retrieval_max_path_distance_m needs a spherical capture that carries its IMU (an .insv import): "
                f"rig {rig_id} does not"
            )


@dataclass
class LimitCount:
    dropped: int = 0
    kept: int = 0
    unjudged: int = 0
    notes: list[str] = field(default_factory=list[str])


def limit_lookalikes(
    database_path: Path,
    image_ids: dict[str, int],
    pairs: list[Pair],
    rigs: dict[str, Rig],
    capture_path: Path,
    limit_m: float,
    metrics: MetricsBuilder,
) -> LimitCount:
    """Drop the verified retrieval pairs whose frames are more than `limit_m` apart on the rough path.

    Straight-line distance, not distance walked: passing the same rack again minutes later is the
    pair retrieval is there for."""
    count = LimitCount()
    # Position in metres and stretch of every frame that could be placed.
    placed: dict[tuple[str, str], tuple[int, Floats]] = {}
    for rig_id, rig in rigs.items():
        frame_ids = sorted(rig.frame_poses, key=int)
        path = chain(_step_matches(database_path, rig, frame_ids))
        for stretch in np.unique(path.stretch):
            members = np.flatnonzero(path.stretch == stretch)
            scale = _stretch_scale(path, members, frame_ids, rig, capture_path / rig_id / MOTION_MEMBER)
            where = f"{rig_id} frames {frame_ids[members[0]]}-{frame_ids[members[-1]]}"
            if isinstance(scale, str):
                count.notes.append(f"{where} not scaled: {scale}")
                continue
            count.notes.append(f"{where}: {scale:.4f} m per unit")
            for i in members:
                placed[rig_id, frame_ids[i]] = (int(stretch), path.position[i] * scale)

    database = Database.open(str(database_path))  # pyright: ignore[reportUnknownMemberType] — upstream stub uses unparameterized os.PathLike
    empty = TwoViewGeometry()
    for pair in pairs:
        if pair.source != PairSource.RETRIEVAL:
            continue
        id_a, id_b = image_ids[pair.image_a], image_ids[pair.image_b]
        verified: Any = database.read_two_view_geometry(id_a, id_b)
        if len(verified.inlier_matches) == 0:
            continue
        (rig_a, _, _), (rig_b, _, _) = pair.image_a.split("/", 2), pair.image_b.split("/", 2)
        a = placed.get((rig_a, _image_frame(pair.image_a)[1]))
        b = placed.get((rig_b, _image_frame(pair.image_b)[1]))
        if a is None or b is None or rig_a != rig_b or a[0] != b[0]:
            count.unjudged += 1
        elif np.linalg.norm(a[1] - b[1]) > limit_m:
            database.update_two_view_geometry(id_a, id_b, empty)
            count.dropped += 1
        else:
            count.kept += 1
    database.close()

    metrics.metrics.retrieval_pairs_dropped_by_path = count.dropped
    metrics.metrics.retrieval_pairs_kept_by_path = count.kept
    metrics.metrics.retrieval_pairs_not_judged_by_path = count.unjudged
    print(
        f"[path limit] {limit_m} m: dropped {count.dropped} retrieval pairs, kept {count.kept}, "
        f"could not judge {count.unjudged}; " + "; ".join(count.notes)
    )
    return count


# --- the check on the finished map -----------------------------------------------------------------


def path_jumps(registered: list[tuple[str, int, Rigid3d]]) -> list[int]:
    """The frame ids (ms) at which the map's path jumps: each the later frame of a step far faster
    than its rig's own pace. Speed, not distance, so frames missing from the map do not count."""
    by_rig: dict[str, list[tuple[int, Floats]]] = defaultdict(list)
    for rig_id, frame_id, rig_from_world in registered:
        centre = -rig_from_world.rotation.matrix().T @ np.asarray(rig_from_world.translation).reshape(3)
        by_rig[rig_id].append((frame_id, centre))
    jumps: list[int] = []
    for frames in by_rig.values():
        frames.sort(key=lambda entry: entry[0])
        if len(frames) < MIN_JUMP_FRAMES:
            continue
        times = np.array([frame_id for frame_id, _ in frames], dtype=np.float64)
        steps = np.linalg.norm(np.diff([centre for _, centre in frames], axis=0), axis=1)
        speeds = steps / np.maximum(np.diff(times), 1.0)
        pace = float(np.percentile(speeds, PACE_PERCENTILE))
        if pace > 0:
            jumps += [frames[i + 1][0] for i in np.flatnonzero(speeds > JUMP_SPEED_RATIO * pace)]
    return sorted(jumps)
