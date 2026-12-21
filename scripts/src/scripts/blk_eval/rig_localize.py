"""Localize a folder of images against a BLK map (blk_map.build's output), as a dashboard localization run.

Every image is matched (ALIKED + LightGlue) against every crop of the map; crop keypoints are
lifted through the laser range, so each match is a 2D-3D correspondence in the BLK frame.

Views cut from one 360 frame share an optical centre. When the folder's `queries.json` says so
(extract_dwell.py writes one: each image's frame index and rig_from_cam rotation), a frame's
views are posed together as one central rig, and each view's pose is the rig's carried through its
rotation: a single 80 deg view rarely has enough matches against differently lit crops, twelve
together usually do. Without rig information each image is posed on its own (PnP + refinement).

A pose is accepted only with >= 60 inliers, a median reprojection error <= 2 px and a split-half
repeatability within 3 cm and 0.5 deg (the pose re-solved from two random halves of its inliers),
and only when no other pose more than 3 cm / 0.5 deg away fits nearly as well (>= 90% of the inliers;
every single-view start is refined to find one). Matches in a narrow sector far away let a sideways
shift and a small turn trade off, giving two basins the split-half check cannot tell apart.

The run directory gets results.json in the layout `howard-test localize` writes (poses in
Placeframe map convention: OpenCV axes, y down; position = camera centre, quaternion_xyzw =
world_from_camera), plus progress.json while it works.
"""

from __future__ import annotations

import base64
import io
import json
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pycolmap
from numpy.typing import NDArray  # noqa: TID251 -- variable-length point sets, not worth shape-branding
from PIL import Image
from scipy.optimize import least_squares
from scipy.spatial.transform import Rotation

from . import crops as crop_module
from .blk_map import MAP_FROM_BLK
from .correspond import correspond, extract_crops
from .features import make_matcher

Floats = NDArray[np.float64]

MIN_INLIERS = 60
MAX_REPROJECTION_PX = 2.0
MAX_SIGMA_M = 0.03
MAX_SIGMA_DEG = 0.5
RIVAL_SUPPORT = 0.9
THRESHOLD_PX = 3.0
THUMBNAIL_SIZE = (200, 150)
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}


@dataclass
class Query:
    path: Path
    frame: str  # images sharing a frame share an optical centre
    rig_from_cam: Floats  # 3x3; identity for a lone image


@dataclass
class Solution:
    world_from_rig: Floats  # 3x3, BLK frame
    centre: Floats
    inliers: NDArray[np.bool_]
    reprojection_px: float
    # The farthest other solution that fits nearly as well (>= RIVAL_SUPPORT of the inliers): 0 when
    # none does. Far, narrow-sector matches let a shift and a small turn trade off almost exactly,
    # and the two halves of a split-half check then fall into the same one of two basins.
    rival_m: float = 0.0
    rival_deg: float = 0.0
    # Every other refined solution: (inliers, metres and degrees from this one).
    alternatives: list[tuple[int, float, float]] = field(default_factory=list[tuple[int, float, float]])


def _queries(image_dir: Path) -> tuple[list[Query], dict[str, Any]]:
    meta_path = image_dir / "queries.json"
    if meta_path.is_file():
        meta = json.loads(meta_path.read_text())
        rows = [
            Query(image_dir / q["image"], str(q["frame_index"]), np.array(q["rig_from_cam"], float))
            for q in meta["queries"]
            if (image_dir / q["image"]).is_file()
        ]
        return sorted(rows, key=lambda q: q.path.name), meta
    rows = [
        Query(p, p.name, np.eye(3))
        for p in sorted(image_dir.iterdir())
        if p.is_file() and p.suffix.lower() in IMAGE_EXTENSIONS
    ]
    return rows, {}


def _focal(meta: dict[str, Any], width: int, fov_deg: float | None, focal_px: float | None) -> float:
    if focal_px:
        return focal_px
    if meta.get("focal_px"):
        return float(meta["focal_px"])
    if fov_deg:
        return (width / 2) / np.tan(np.radians(fov_deg) / 2)
    raise ValueError(
        "The images' focal length is unknown: give --fov-deg or --focal-px, or a queries.json with focal_px"
    )


class RigSolver:
    def __init__(self, focal: float, width: int, height: int) -> None:
        self.focal, self.cx, self.cy = focal, (width - 1) / 2, (height - 1) / 2
        self.camera = pycolmap.Camera(
            model="PINHOLE", width=width, height=height, params=[focal, focal, self.cx, self.cy]
        )

    def residuals(self, x: Floats, p2: Floats, p3: Floats, cam_rot: Floats, cam_idx: NDArray[np.intp]) -> Floats:
        rig_from_world = Rotation.from_rotvec(x[:3]).as_matrix()
        pc = np.einsum("nij,nj->ni", cam_rot[cam_idx], (p3 - x[3:]) @ rig_from_world.T)
        z = np.maximum(pc[:, 2], 1e-6)
        uv = self.focal * pc[:, :2] / z[:, None] + np.array([self.cx, self.cy])
        r = uv - p2
        r[pc[:, 2] <= 0] = 1e3
        return r

    def solve(self, p2: Floats, p3: Floats, cam_idx: NDArray[np.intp], cam_rot: Floats) -> Solution | None:
        """Central rig pose: single-view PnP candidates scored on all rays, then Huber least squares.

        (pycolmap's generalized absolute pose is degenerate for a central rig, whose cameras share a centre.)
        """
        if len(p2) < 12:
            return None
        options = pycolmap.AbsolutePoseEstimationOptions()
        options.ransac.max_error = THRESHOLD_PX
        candidates = []
        for v in np.unique(cam_idx):
            m = cam_idx == v
            if m.sum() < 8:
                continue
            r = pycolmap.estimate_and_refine_absolute_pose(
                np.ascontiguousarray(p2[m]), np.ascontiguousarray(p3[m]), self.camera, options
            )
            if r is None:
                continue
            cam_from_world = r["cam_from_world"]
            rc, tc = np.asarray(cam_from_world.rotation.matrix()), np.asarray(cam_from_world.translation)
            candidates.append(np.concatenate([Rotation.from_matrix(cam_rot[v].T @ rc).as_rotvec(), -rc.T @ tc]))
        if not candidates:
            return None
        # Refine every distinct start, not just the best-scoring one: which basin wins can then be
        # seen, and a rival basin with nearly the same support flags the pose as ambiguous.
        refined: list[tuple[int, Floats, NDArray[np.bool_], Floats]] = []
        for start in candidates:
            if any(
                np.linalg.norm(start[3:] - r[1][3:]) < 0.01 and _rotvec_angle_deg(start, r[1]) < 0.1 for r in refined
            ):
                continue
            x = self._refine(start, p2, p3, cam_idx, cam_rot)
            if x is None:
                continue
            res = np.linalg.norm(self.residuals(x, p2, p3, cam_rot, cam_idx), axis=1)
            refined.append((int((res < THRESHOLD_PX).sum()), x, res < THRESHOLD_PX, res))
        if not refined:
            return None
        refined.sort(key=lambda r: -r[0])
        count, x, inl, res = refined[0]
        rival_m = rival_deg = 0.0
        alternatives = [
            (n, float(np.linalg.norm(o[3:] - x[3:])), _rotvec_angle_deg(o, x)) for n, o, _, _ in refined[1:]
        ]
        for other_count, other, _, _ in refined[1:]:
            if other_count >= RIVAL_SUPPORT * count:
                rival_m = max(rival_m, float(np.linalg.norm(other[3:] - x[3:])))
                rival_deg = max(rival_deg, _rotvec_angle_deg(other, x))
        return Solution(
            Rotation.from_rotvec(x[:3]).as_matrix().T,
            x[3:].copy(),
            inl,
            float(np.median(res[inl])) if inl.any() else np.inf,
            rival_m,
            rival_deg,
            alternatives,
        )

    def _refine(self, x: Floats, p2: Floats, p3: Floats, cam_idx: NDArray[np.intp], cam_rot: Floats) -> Floats | None:
        for threshold in (8.0, THRESHOLD_PX):
            inl = np.linalg.norm(self.residuals(x, p2, p3, cam_rot, cam_idx), axis=1) < threshold
            if inl.sum() < 6:
                return None
            x = least_squares(
                lambda y, inl=inl: self.residuals(y, p2[inl], p3[inl], cam_rot, cam_idx[inl]).ravel(),
                x,
                loss="huber",
                f_scale=1.0,
            ).x
        return x


def _rotvec_angle_deg(a: Floats, b: Floats) -> float:
    ra, rb = Rotation.from_rotvec(a[:3]), Rotation.from_rotvec(b[:3])
    return float(np.degrees((ra.inv() * rb).magnitude()))


def _thumbnail(image: Image.Image) -> str:
    small = image.copy()
    small.thumbnail(THUMBNAIL_SIZE)
    buffer = io.BytesIO()
    small.save(buffer, format="JPEG", quality=80)
    return "data:image/jpeg;base64," + base64.b64encode(buffer.getvalue()).decode()


def _angle_deg(a: Floats, b: Floats) -> float:
    return float(np.degrees(np.arccos(np.clip((np.trace(a.T @ b) - 1) / 2, -1, 1))))


def localize_dir(
    map_dir: Path,
    image_dir: Path,
    run_dir: Path,
    run_id: str,
    reconstruction_id: str,
    fov_deg: float | None = None,
    focal_px: float | None = None,
) -> dict[str, Any]:
    queries, meta = _queries(image_dir)
    if not queries:
        raise ValueError(f"No images in {image_dir}")
    run_dir.mkdir(parents=True, exist_ok=True)
    progress_path = run_dir / "progress.json"
    progress_path.write_text(json.dumps({"completed": 0, "total": len(queries)}))

    with Image.open(queries[0].path) as first:
        width, height = first.size
    solver = RigSolver(_focal(meta, width, fov_deg, focal_px), width, height)
    matcher = make_matcher("aliked")
    crop_features = extract_crops(matcher, crop_module.load_crops(map_dir / "crops"))

    frames: dict[str, list[int]] = defaultdict(list)
    for i, q in enumerate(queries):
        frames[q.frame].append(i)
    entries: list[dict[str, Any] | None] = [None] * len(queries)
    done = 0
    for frame, members in frames.items():
        p2s, p3s, idx, stations = [], [], [], []
        per_view: dict[int, int] = {}
        thumbs: dict[int, str] = {}
        for v, i in enumerate(members):
            with Image.open(queries[i].path) as image:
                rgb = image.convert("RGB")
            thumbs[i] = _thumbnail(rgb)
            corr = correspond(matcher, matcher.extract(np.asarray(rgb)), crop_features)
            per_view[i] = len(corr)
            p2s.append(corr.points2d)
            p3s.append(corr.points3d)
            idx += [v] * len(corr)
            stations += list(corr.station)
        p2, p3, cam_idx = np.concatenate(p2s), np.concatenate(p3s), np.array(idx, dtype=np.intp)
        cam_rot = np.stack([queries[i].rig_from_cam.T for i in members])  # cam_from_rig
        full = solver.solve(p2, p3, cam_idx, cam_rot)
        reasons: list[str] = []
        sigma_m = sigma_deg = float("inf")
        if full is None:
            reasons.append("pose estimation failed")
        else:
            kept = np.flatnonzero(full.inliers)
            half = np.random.default_rng(0).permutation(len(kept)) < len(kept) // 2
            a = solver.solve(p2[kept[half]], p3[kept[half]], cam_idx[kept[half]], cam_rot)
            b = solver.solve(p2[kept[~half]], p3[kept[~half]], cam_idx[kept[~half]], cam_rot)
            if a is not None and b is not None:
                sigma_m = float(np.linalg.norm(a.centre - b.centre)) / 2
                sigma_deg = _angle_deg(a.world_from_rig, b.world_from_rig) / 2
            if full.inliers.sum() < MIN_INLIERS:
                reasons.append(f"{int(full.inliers.sum())} inliers (< {MIN_INLIERS})")
            if full.reprojection_px > MAX_REPROJECTION_PX:
                reasons.append(f"median reprojection {full.reprojection_px:.2f} px")
            if sigma_m > MAX_SIGMA_M:
                reasons.append(f"split-half position sigma {sigma_m:.3f} m")
            if sigma_deg > MAX_SIGMA_DEG:
                reasons.append(f"split-half rotation sigma {sigma_deg:.2f} deg")
            if full.rival_m > MAX_SIGMA_M or full.rival_deg > MAX_SIGMA_DEG:
                reasons.append(
                    f"ambiguous: another pose {full.rival_m * 100:.0f} cm / {full.rival_deg:.2f} deg away fits nearly as well"
                )
        rig: dict[str, Any] = {
            "frame": frame,
            "views": len(members),
            "correspondences": len(p2),
            "num_inliers": int(full.inliers.sum()) if full else 0,
            "sigma_position_m": sigma_m,
            "sigma_rotation_deg": sigma_deg,
            "reprojection_median_px": full.reprojection_px if full else None,
            "rival_m": full.rival_m if full else None,
            "rival_deg": full.rival_deg if full else None,
            "alternatives": [
                {"inliers": n, "offset_m": dm, "offset_deg": dd} for n, dm, dd in (full.alternatives if full else [])
            ],
        }
        if full is not None:
            st, counts = np.unique(np.array(stations)[full.inliers], return_counts=True)
            rig["inliers_by_station"] = {str(s): int(k) for s, k in zip(st, counts, strict=True)}
            rig["centre_blk"] = full.centre.tolist()
        for v, i in enumerate(members):
            q = queries[i]
            entry: dict[str, Any] = {
                "index": i,
                "filename": q.path.name,
                "path": str(q.path),
                "status": "failed" if reasons else "ok",
                "error": "; ".join(reasons) or None,
                "position": None,
                "quaternion_xyzw": None,
                "rpy_deg": None,
                "metrics": None,
                "has_detail": False,
                "thumbnail_base64": thumbs[i],
                "rig": rig,
            }
            if full is not None:
                view_inliers = int(full.inliers[cam_idx == v].sum())
                view_corr = int((cam_idx == v).sum())
                view_res = np.linalg.norm(
                    solver.residuals(
                        np.concatenate([Rotation.from_matrix(full.world_from_rig.T).as_rotvec(), full.centre]),
                        p2[cam_idx == v],
                        p3[cam_idx == v],
                        cam_rot,
                        cam_idx[cam_idx == v],
                    ),
                    axis=1,
                )
                entry["metrics"] = {
                    "num_inliers": view_inliers,
                    "num_correspondences": view_corr,
                    "num_matches": per_view[i],
                    "inlier_ratio": view_inliers / view_corr if view_corr else 0.0,
                    "inlier_coverage": 0.0,
                    "reprojection_error_median": float(np.median(view_res[view_res < THRESHOLD_PX]))
                    if view_inliers
                    else 0.0,
                    "confidence_tight": 0.0,
                    "confidence_loose": 0.0,
                    "confidence_is_calibrated": False,
                }
            if full is not None and not reasons:
                world_from_cam = MAP_FROM_BLK @ full.world_from_rig @ q.rig_from_cam
                quat = Rotation.from_matrix(world_from_cam).as_quat()
                centre = MAP_FROM_BLK @ full.centre
                roll, pitch, yaw = Rotation.from_quat(quat).as_euler("xyz", degrees=True)
                entry["position"] = {"x": float(centre[0]), "y": float(centre[1]), "z": float(centre[2])}
                entry["quaternion_xyzw"] = [float(c) for c in quat]
                entry["rpy_deg"] = {"roll": float(roll), "pitch": float(pitch), "yaw": float(yaw)}
            entries[i] = entry
        done += len(members)
        progress_path.write_text(json.dumps({"completed": done, "total": len(queries)}))
        print(
            f"frame {frame}: {'ok' if not reasons else 'failed (' + '; '.join(reasons) + ')'}, "
            f"{rig['num_inliers']} inliers of {len(p2)}",
            flush=True,
        )

    images = [e for e in entries if e is not None]
    result = {
        "run_id": run_id,
        "reconstruction_id": reconstruction_id,
        "image_dir": str(image_dir),
        # The dashboard records when the run was asked for; keep that, so the run keeps its place in the list.
        "created_at": (
            json.loads((run_dir / "request.json").read_text()).get("created_at")
            if (run_dir / "request.json").is_file()
            else None
        )
        or datetime.now(timezone.utc).isoformat(),
        "use_chunking": None,
        "method": "blk360 crops (ALIKED + LightGlue), central rig per frame"
        if meta
        else "blk360 crops (ALIKED + LightGlue), per image",
        "images": images,
    }
    (run_dir / "results.json").write_text(json.dumps(result))
    return result
