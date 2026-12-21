"""A BLK360 G1 job, as copied off the phone, turned into a reference map in one directory.

    <out>/map.json           setups, their registered poses, registration checks, counts
    <out>/stations/          blk_eval station files (each setup's coloured returns, registered)
    <out>/crops/             blk_eval crops: what localization against this map matches to
    <out>/merged_10mm.ply    every setup merged, one point per 1 cm voxel (nearest scanner wins)
    <out>/viewer.bin         the dashboard viewer's point payload (see `write_viewer_payload`)

The map's own frame is the first setup's, levelled: metres, z up (the "BLK frame"). Everything the
dashboard reads (viewer.bin, localization results) is restated in Placeframe's map convention,
OpenCV axes with y down: p_map = MAP_FROM_BLK @ p_blk, i.e. (x, -z, y).
"""

from __future__ import annotations

import json
import sys
from datetime import datetime, timezone
from pathlib import Path
from struct import pack
from typing import Any

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 -- variable-length point sets, not worth shape-branding
from scipy.spatial.transform import Rotation

from . import crops as crop_module
from . import g1, survey
from .stations import Station, write_index

Floats = NDArray[np.float64]

MAP_FROM_BLK = np.array([[1.0, 0.0, 0.0], [0.0, 0.0, -1.0], [0.0, 1.0, 0.0]])
VIEWER_VOXEL_M = 0.05
MERGED_VOXEL_M = 0.01
PROGRESS_MARKER = "@progress "


def progress(phase: str, current: int | None = None, total: int | None = None, detail: str | None = None) -> None:
    """One progress line on stderr, as howard-test writes them (the dashboard reads these)."""
    payload = {
        k: v for k, v in {"phase": phase, "current": current, "total": total, "detail": detail}.items() if v is not None
    }
    print(PROGRESS_MARKER + json.dumps(payload), file=sys.stderr, flush=True)


def log(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


def _write_ply(
    path: Path, xyz: Floats, rgb: NDArray[np.uint8], intensity: NDArray[np.float32], setup: NDArray[np.uint8]
) -> None:
    dtype = [
        ("x", "<f4"),
        ("y", "<f4"),
        ("z", "<f4"),
        ("red", "u1"),
        ("green", "u1"),
        ("blue", "u1"),
        ("intensity", "<f4"),
        ("setup", "u1"),
    ]
    record = np.empty(len(xyz), dtype)
    record["x"], record["y"], record["z"] = xyz.T.astype(np.float32)
    record["red"], record["green"], record["blue"] = rgb.T
    record["intensity"], record["setup"] = intensity, setup
    header = (
        f"ply\nformat binary_little_endian 1.0\nelement vertex {len(xyz)}\n"
        "property float x\nproperty float y\nproperty float z\nproperty uchar red\nproperty uchar green\n"
        "property uchar blue\nproperty float intensity\nproperty uchar setup\nend_header\n"
    )
    with path.open("wb") as f:
        f.write(header.encode())
        f.write(record.tobytes())


def write_viewer_payload(path: Path, xyz_blk: Floats, rgb: NDArray[np.uint8], scanner_poses: list[Floats]) -> None:
    """The layout howard-test's `points` prints, in map convention: the scanners are the 'cameras'."""
    xyz = xyz_blk @ MAP_FROM_BLK.T
    with path.open("wb") as f:
        f.write(pack("<I", len(xyz)))
        f.write(np.ascontiguousarray(xyz, dtype="<f4").tobytes())
        f.write(np.ascontiguousarray(rgb, dtype="u1").tobytes())
        f.write(pack("<I", len(scanner_poses)))
        positions = np.array([MAP_FROM_BLK @ T[:3, 3] for T in scanner_poses])
        # A scanner has no viewing direction; its frustum is drawn looking along its own +x, level.
        look = np.array([
            [0.0, 0.0, 1.0],
            [-1.0, 0.0, 0.0],
            [0.0, -1.0, 0.0],
        ])  # columns: cam x, y (down), z in scanner axes
        quats = np.array([Rotation.from_matrix(MAP_FROM_BLK @ T[:3, :3] @ look).as_quat() for T in scanner_poses])
        f.write(np.ascontiguousarray(positions, dtype="<f4").tobytes())
        f.write(np.ascontiguousarray(quats, dtype="<f4").tobytes())
        f.write(np.arange(len(scanner_poses), dtype="<f8").tobytes())
        f.write(np.zeros(len(scanner_poses), dtype="<f8").tobytes())


def build(job: Path, out: Path) -> dict[str, Any]:
    if not g1.is_job(job):
        raise ValueError(f"{job} is not a Cyclone FIELD 360 job folder (needs databases/volluto.dba and files/raw/)")
    setups = g1.setups(job)
    if not setups:
        raise ValueError(f"{job} has no setups with raw points")
    out.mkdir(parents=True, exist_ok=True)
    total = len(setups)

    scans: dict[str, dict[str, Any]] = {}
    for k, setup in enumerate(setups):
        progress("colouring", k, total, setup.id[:4])
        xyz, intensity = g1.load_points(job, setup.id)
        rgb, source = g1.colourize(job, setup.id, xyz, intensity, log)
        progress("levelling", k, total, setup.id[:4])
        levelling = g1.level(xyz)
        log(f"{setup.id[:4]}: levelling correction {np.degrees(np.arccos(np.clip(levelling[2, 2], -1, 1))):.2f} deg")
        scans[setup.id] = {"xyz": xyz, "rgb": rgb, "intensity": intensity, "source": source, "levelling": levelling}

    progress("registering", 0, total)
    placements, report = survey.register(
        {s: v["xyz"] @ v["levelling"].T for s, v in scans.items()},
        log,
        lambda i, n, detail: progress("registering", i, n, detail),
    )

    world_from_setup: dict[str, Floats] = {}
    for p in placements:
        lift = np.eye(4)
        lift[:3, :3] = scans[p.setup]["levelling"]
        world_from_setup[p.setup] = p.world_from_levelled @ lift

    progress("stations", 0, total)
    station_dir = out / "stations"
    station_dir.mkdir(exist_ok=True)
    stations: list[Station] = []
    world_points, ranges, colours, intensities, setup_index = [], [], [], [], []
    for i, setup in enumerate(setups):
        T = world_from_setup[setup.id]
        scan = scans[setup.id]
        points = scan["xyz"] @ T[:3, :3].T + T[:3, 3]
        step = g1.angular_step_deg(job, setup.id)
        station = Station(
            f"setup_{setup.id[:4]}", (1.0, T[:3, :3], T[:3, 3]), points, scan["rgb"], (round(360 / step), 0)
        )
        station.save(station_dir)
        stations.append(station)
        world_points.append(points)
        ranges.append(np.linalg.norm(scan["xyz"], axis=1).astype(np.float32))
        colours.append(scan["rgb"])
        intensities.append(scan["intensity"])
        setup_index.append(np.full(len(points), i, np.uint8))
        progress("stations", i + 1, total)
    write_index(station_dir, stations)

    progress("merging")
    xyz_all, rgb_all = np.concatenate(world_points), np.concatenate(colours)
    int_all, sid_all = np.concatenate(intensities), np.concatenate(setup_index)
    keep = survey.merge_nearest(world_points, ranges, MERGED_VOXEL_M)
    _write_ply(out / "merged_10mm.ply", xyz_all[keep], rgb_all[keep], int_all[keep], sid_all[keep])
    view = survey.merge_nearest(world_points, ranges, VIEWER_VOXEL_M)
    write_viewer_payload(out / "viewer.bin", xyz_all[view], rgb_all[view], [world_from_setup[s.id] for s in setups])
    log(f"merged: {len(keep):,} points at 1 cm, {len(view):,} in the viewer cloud")

    crop_dir = out / "crops"
    crop_dir.mkdir(exist_ok=True)
    every: list[crop_module.Crop] = []
    crop_coverage: dict[str, float] = {}
    for i, station in enumerate(stations):
        progress("crops", i, total, station.name)
        rendered = crop_module.render_station(
            station,
            crop_module.DEFAULT_SIZE,
            crop_module.DEFAULT_FOV_DEG,
            crop_module.DEFAULT_YAWS_DEG,
            crop_module.DEFAULT_PITCHES_DEG,
        )
        crop_module.save_crops(crop_dir, station.name, rendered)
        crop_module.contact_sheet(rendered, crop_dir / f"{station.name}.contact.jpg")
        crop_coverage[station.name] = float(np.mean([np.isfinite(c.range).mean() for c in rendered]))
        every += rendered
    crop_module.write_crop_index(crop_dir, every)

    manifest = {
        "kind": "blk360_g1",
        "job": str(job),
        "built_at": datetime.now(timezone.utc).isoformat(),
        "frame": "first setup, levelled; metres, z up. Dashboard surfaces use p_map = (x, -z, y).",
        "map_from_blk": MAP_FROM_BLK.tolist(),
        "point_count": len(keep),
        "viewer_point_count": len(view),
        "crop_count": len(every),
        "setups": [
            {
                "id": s.id,
                "name": s.name,
                "station": f"setup_{s.id[:4]}",
                "created": s.created,
                "world_from_setup": world_from_setup[s.id].tolist(),
                "levelling_deg": float(np.degrees(np.arccos(np.clip(scans[s.id]["levelling"][2, 2], -1, 1)))),
                "returns": len(scans[s.id]["xyz"]),
                "coloured_fraction": float((scans[s.id]["source"] >= 0).mean()),
                "angular_step_deg": g1.angular_step_deg(job, s.id),
                "crop_return_fraction": crop_coverage[f"setup_{s.id[:4]}"],
                "placement": {
                    "fitness_5cm": p.fitness_5cm,
                    "rmse_m": p.rmse_m,
                    "candidates": p.candidates,
                },
            }
            for s, p in zip(setups, placements, strict=True)
        ],
        "registration": report,
    }
    (out / "map.json").write_text(json.dumps(manifest, indent=1))
    progress("done", total, total)
    return manifest
