"""Register BLK360 setups into one frame without targets or Leica software, and merge them.

Each setup is levelled from the scene first, so registration is 4-DoF to start with: a horizontal
band of each cloud (walls, trunks, posts, fences 0.5-4 m above the scanner) becomes a binary
top-down occupancy map, every heading is tried, and FFT cross-correlation finds the shift. Setups are
placed one at a time against everything placed before them. Outdoors the single best correlation is
often wrong (a lawn edge fits many places), so the top candidates each get a point-to-plane ICP and
the best fitness at 5 cm wins, provided ICP left the scan level. Binary occupancy, with each scan's
own first 4 m dropped, matters: with counts, the dense clutter around a scanner dominates and snaps
one scanner onto another.

Frame: the first setup, levelled; metres, z up.
"""

from __future__ import annotations

import itertools
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 -- variable-length point sets, not worth shape-branding

Floats = NDArray[np.float64]

CELL_M = 0.15
BAND_M = (0.5, 4.0)
NEAR_SCANNER_M = 4.0
YAW_STEP_DEG = 1.0
CANDIDATES = 10
MAX_TILT_DEG = 1.0
RANGE_M = 60.0


@dataclass
class Placement:
    setup: str
    world_from_levelled: Floats  # 4x4
    fitness_5cm: float
    rmse_m: float
    candidates: list[dict[str, float]] = field(default_factory=list[dict[str, float]])


def _cloud(xyz: Floats, voxel: float = 0.01) -> Any:
    import open3d as o3d

    keep = np.linalg.norm(xyz, axis=1) < RANGE_M
    return o3d.geometry.PointCloud(o3d.utility.Vector3dVector(xyz[keep])).voxel_down_sample(voxel)


ICP_SCHEDULE = ((0.30, 1.0), (0.10, 0.30), (0.04, 0.10), (0.015, 0.03))
# Enough to tell a right placement from a wrong one; only the winner is refined to the last level.
SCREENING_SCHEDULE = ICP_SCHEDULE[:3]


def _icp(source: Any, target: Any, start: Floats, schedule: tuple[tuple[float, float], ...] = ICP_SCHEDULE) -> Floats:
    import open3d as o3d

    reg = o3d.pipelines.registration
    transform = start
    for voxel, distance in schedule:
        s, t = source.voxel_down_sample(voxel), target.voxel_down_sample(voxel)
        t.estimate_normals(o3d.geometry.KDTreeSearchParamHybrid(radius=voxel * 3, max_nn=30))
        transform = reg.registration_icp(
            s,
            t,
            distance,
            transform,
            reg.TransformationEstimationPointToPlane(reg.TukeyLoss(k=distance / 2)),
            reg.ICPConvergenceCriteria(max_iteration=60),
        ).transformation
    return np.asarray(transform)


def _evaluate(source: Any, target: Any, transform: Floats) -> tuple[float, float]:
    import open3d as o3d

    e = o3d.pipelines.registration.evaluate_registration(
        source.voxel_down_sample(0.04), target.voxel_down_sample(0.04), 0.05, transform
    )
    return float(e.fitness), float(e.inlier_rmse)


def _ground_z(xyz: Floats, centre: Floats) -> float:
    near = xyz[np.hypot(xyz[:, 0] - centre[0], xyz[:, 1] - centre[1]) < 8]
    return float(np.percentile(near[:, 2], 5))


def _band(xyz: Floats, centre: Floats, ground: float) -> Floats:
    """Points 0.5-4 m above the scanner's own height, away from the scanner itself."""
    height = xyz[:, 2] - (centre[2] if np.isfinite(centre[2]) else ground)
    horizontal = np.hypot(xyz[:, 0] - centre[0], xyz[:, 1] - centre[1])
    far = (horizontal > NEAR_SCANNER_M) & (horizontal < RANGE_M)
    return xyz[(height > BAND_M[0]) & (height < BAND_M[1]) & far]


def _occupancy(xy: Floats, half: float) -> NDArray[np.float32]:
    n = int(2 * half / CELL_M)
    ij = np.floor((xy + half) / CELL_M).astype(int)
    ok = (ij >= 0).all(1) & (ij < n).all(1)
    grid = np.zeros((n, n), np.float32)
    grid[ij[ok, 1], ij[ok, 0]] = 1.0
    return grid - grid.mean()


def _coarse_candidates(
    source_band: Floats, target_band: Floats, half: float
) -> list[tuple[float, float, float, float]]:
    n = int(2 * half / CELL_M)
    target = np.fft.rfft2(_occupancy(target_band[:, :2], half), s=(2 * n, 2 * n))
    found: list[tuple[float, float, float, float]] = []
    for yaw in np.arange(0, 360, YAW_STEP_DEG):
        c, s = np.cos(np.radians(yaw)), np.sin(np.radians(yaw))
        rotated = source_band[:, :2] @ np.array([[c, -s], [s, c]]).T
        corr = np.fft.irfft2(
            target * np.conj(np.fft.rfft2(_occupancy(rotated, half), s=(2 * n, 2 * n))), s=(2 * n, 2 * n)
        )
        k = int(np.argmax(corr))
        iy, ix = divmod(k, 2 * n)
        found.append((
            float(corr.flat[k]),
            float(yaw),
            (ix if ix < n else ix - 2 * n) * CELL_M,
            (iy if iy < n else iy - 2 * n) * CELL_M,
        ))
    found.sort(reverse=True)
    picked: list[tuple[float, float, float, float]] = []
    for cand in found:
        distinct = all(
            min(abs(cand[1] - p[1]), 360 - abs(cand[1] - p[1])) > 5 or np.hypot(cand[2] - p[2], cand[3] - p[3]) > 2
            for p in picked
        )
        if distinct:
            picked.append(cand)
        if len(picked) == CANDIDATES:
            break
    return picked


def rotation_deg(transform: Floats) -> float:
    return float(np.degrees(np.arccos(np.clip((np.trace(transform[:3, :3]) - 1) / 2, -1, 1))))


def tilt_deg(transform: Floats) -> float:
    return float(np.degrees(np.arccos(np.clip(transform[2, 2], -1, 1))))


def register(
    levelled: dict[str, Floats],
    log: Callable[[str], None] = print,
    step: Callable[[int, int, str], None] = lambda _i, _n, _d: None,
) -> tuple[list[Placement], dict[str, Any]]:
    """Place every setup (levelled points, scanner at its origin) in the first one's frame.

    Returns the placements in order and a report: pairwise ICP between every pair of placed setups
    that overlap, and loop closures over every triple of them.
    """
    names = list(levelled)
    first = names[0]
    placements = [Placement(first, np.eye(4), 1.0, 0.0)]
    placed_points = [levelled[first]]
    centres = [np.zeros(3)]
    for k, name in enumerate(names[1:], start=1):
        step(k, len(names), f"{name[:4]}: coarse search")
        source = levelled[name]
        target = np.vstack(placed_points)
        ground_t = _ground_z(placed_points[0], centres[0])
        target_band = np.vstack([_band(p, c, _ground_z(p, c)) for p, c in zip(placed_points, centres, strict=True)])
        source_band = _band(source, np.zeros(3), _ground_z(source, np.zeros(3)))
        half = float(np.abs(target_band[:, :2]).max() + 20.0)
        candidates = _coarse_candidates(source_band, target_band, min(half, 150.0))
        source_cloud, target_cloud = _cloud(source), _cloud(target)
        dz = ground_t - _ground_z(source, np.zeros(3))
        best: Placement | None = None
        tried: list[dict[str, float]] = []
        for j, (score, yaw, dx, dy) in enumerate(candidates):
            step(k, len(names), f"{name[:4]}: candidate {j + 1} of {len(candidates)}")
            c, s = np.cos(np.radians(yaw)), np.sin(np.radians(yaw))
            start = np.eye(4)
            start[:3, :3] = [[c, -s, 0], [s, c, 0], [0, 0, 1]]
            start[:3, 3] = [dx, dy, dz]
            transform = _icp(source_cloud, target_cloud, start, SCREENING_SCHEDULE)
            fitness, rmse = _evaluate(source_cloud, target_cloud, transform)
            tilt = tilt_deg(transform)
            log(
                f"  {name[:4]} candidate yaw {yaw:.0f} shift ({dx:.1f}, {dy:.1f}): fitness@5cm {fitness:.3f}, tilt {tilt:.2f}"
            )
            final_xy = transform[:2, 3]
            tried.append({
                "final_x": float(final_xy[0]),
                "final_y": float(final_xy[1]),
                "final_yaw_deg": float(np.degrees(np.arctan2(transform[1, 0], transform[0, 0]))),
                "yaw_deg": yaw,
                "dx": dx,
                "dy": dy,
                "map_score": score,
                "fitness_5cm": fitness,
                "tilt_deg": tilt,
            })
            if tilt < MAX_TILT_DEG and (best is None or fitness > best.fitness_5cm):
                best = Placement(name, transform, fitness, rmse)
        if best is None:
            raise RuntimeError(f"Setup {name[:8]}: no candidate placement stayed level after ICP")
        refined = _icp(source_cloud, target_cloud, best.world_from_levelled, ICP_SCHEDULE[-1:])
        best = Placement(name, refined, *_evaluate(source_cloud, target_cloud, refined))
        best.candidates = tried
        # Candidates that converged to the chosen placement are the same answer, not a rival.
        chosen_yaw = np.degrees(np.arctan2(best.world_from_levelled[1, 0], best.world_from_levelled[0, 0]))
        rivals = [
            t["fitness_5cm"]
            for t in tried
            if np.hypot(t["final_x"] - best.world_from_levelled[0, 3], t["final_y"] - best.world_from_levelled[1, 3])
            > 0.5
            or abs((t["final_yaw_deg"] - chosen_yaw + 180) % 360 - 180) > 2
        ]
        runner_up = max(rivals, default=0.0)
        log(
            f"{name[:4]}: placed at {np.round(best.world_from_levelled[:3, 3], 2)}, "
            f"fitness@5cm {best.fitness_5cm:.3f} (best other placement {runner_up:.3f}), rmse {best.rmse_m * 1000:.1f} mm"
        )
        placements.append(best)
        transform = best.world_from_levelled
        placed_points.append(source @ transform[:3, :3].T + transform[:3, 3])
        centres.append(transform[:3, 3].copy())

    step(len(names), len(names), "pairwise check")
    # Pairwise ICP from the chosen placements, for an independent check: loop closures.
    world = {p.setup: p.world_from_levelled for p in placements}
    clouds = {n: _cloud(levelled[n]) for n in names}
    pairs: dict[str, dict[str, Any]] = {}
    for a, b in itertools.combinations(names, 2):
        start = np.linalg.inv(world[a]) @ world[b]
        transform = _icp(clouds[b], clouds[a], start, ICP_SCHEDULE[2:])  # already close
        fitness, rmse = _evaluate(clouds[b], clouds[a], transform)
        moved = np.linalg.inv(start) @ transform
        pairs[f"{a}<-{b}"] = {
            "T": transform.tolist(),
            "fitness_5cm": fitness,
            "rmse_m": rmse,
            "moved_deg": rotation_deg(moved),
            "moved_mm": float(np.linalg.norm(moved[:3, 3]) * 1000),
        }
    loops = []
    for a, b, c in itertools.combinations(names, 3):
        good = all(pairs[k]["fitness_5cm"] > 0.2 for k in (f"{a}<-{b}", f"{b}<-{c}", f"{a}<-{c}"))
        if not good:
            continue
        tab, tbc, tac = (np.array(pairs[k]["T"]) for k in (f"{a}<-{b}", f"{b}<-{c}", f"{a}<-{c}"))
        loop = np.linalg.inv(tac) @ tab @ tbc
        loops.append({
            "setups": [a, b, c],
            "rotation_deg": rotation_deg(loop),
            "translation_mm": float(np.linalg.norm(loop[:3, 3]) * 1000),
        })
        log(
            f"loop {a[:4]}->{b[:4]}->{c[:4]}: {loops[-1]['rotation_deg']:.3f} deg, {loops[-1]['translation_mm']:.1f} mm"
        )
    return placements, {"pairs": pairs, "loops": loops}


def merge_nearest(points: list[Floats], ranges: list[NDArray[np.float32]], voxel_m: float) -> NDArray[np.int64]:
    """Indices into the concatenated points keeping, per voxel, the point nearest its scanner."""
    pts = np.concatenate(points)
    rng = np.concatenate(ranges)
    key = np.floor(pts / voxel_m).astype(np.int64)
    key -= key.min(0)
    dims = key.max(0) + 1
    lin = (key[:, 0] * dims[1] + key[:, 1]) * dims[2] + key[:, 2]
    order = np.lexsort((rng, lin))
    first = np.ones(len(order), bool)
    first[1:] = lin[order[1:]] != lin[order[:-1]]
    return order[first]
