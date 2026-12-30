"""Localize a folder of images against a BLK map (blk_map.build's output), as a dashboard localization run.

Every image is matched (ALIKED + LightGlue) against every crop of the map; crop keypoints are
lifted through the laser range, so each match is a 2D-3D correspondence in the BLK frame.

Views cut from one 360 frame share an optical centre. When the folder's `queries.json` says so
(extract_dwell.py writes one: each image's frame index and rig_from_cam rotation), a frame's
views are posed together as one central rig, and each view's pose is the rig's carried through its
rotation: a single 80 deg view rarely has enough matches against differently lit crops, twelve
together usually do. Without rig information each image is posed on its own (PnP + refinement).

Every frame is judged against two sets of gates (GATES):

- reference grade: >= 60 inliers, a median reprojection error <= 2 px, a split-half uncertainty
  within 3 cm and 0.5 deg, and no rival pose more than 3 cm / 0.5 deg away. Fit to serve as ground
  truth for scoring other maps.
- localization grade: >= 30 inliers, <= 3 px, uncertainty within 20 cm and 1 deg, no rival more
  than 20 cm / 1 deg away. A correct pose, but not a precise enough one to be ground truth. A
  single narrow phone view seldom pins its distance along the view to centimetres, however right it is.

With grade="localization" (the default) a frame passing either set is posed, and its entry says
which grade it reached; with grade="reference" only reference-grade frames are posed.

The split-half uncertainty: the pose is re-solved from two random halves of its inliers and half
the gap between the two solutions is taken; the median over SPLITS such splits is reported, as a
total and split along / across the first view's optical axis. A rival is another refined start
with >= 90% of the inliers (every single-view start is refined to find one): matches in a narrow
sector far away let a sideways shift and a small turn trade off, giving two basins the split-half
check cannot tell apart.

The run directory gets results.json in the layout `howard-test localize` writes (poses in
Placeframe map convention: OpenCV axes, y down; position = camera centre, quaternion_xyzw =
world_from_camera), plus progress.json while it works.
"""

from __future__ import annotations

import base64
import io
import json
import time
from collections import defaultdict
from dataclasses import asdict, dataclass, field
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
from .correspond import Correspondences, CropFeatures, correspond, extract_crops
from .features import make_matcher

Floats = NDArray[np.float64]


@dataclass(frozen=True)
class Gates:
    min_inliers: int
    max_reprojection_px: float
    max_sigma_m: float  # split-half position uncertainty, and how far a rival pose may sit
    max_sigma_deg: float  # the same for rotation


GATES = {
    "reference": Gates(min_inliers=60, max_reprojection_px=2.0, max_sigma_m=0.03, max_sigma_deg=0.5),
    "localization": Gates(min_inliers=30, max_reprojection_px=3.0, max_sigma_m=0.20, max_sigma_deg=1.0),
}
GRADES = ("reference", "localization")  # strictest first
SPLITS = 15  # random half-splits behind the uncertainty estimate
MIN_SPLITS = 8  # fewer solvable splits than this and the uncertainty is unknown (inf)
RIVAL_SUPPORT = 0.9
THRESHOLD_PX = 3.0
THUMBNAIL_SIZE = (200, 150)
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}
# Per-view detail (--detail): the crops with the most correspondences, as the dashboard's "pairs".
DETAIL_PAIRS = 12
DETAILS_DIRNAME = "details"  # the dashboard's LOCALIZATION_DETAILS_DIRNAME
# Crop images the details refer to, written once into the map so the dashboard can draw matches on them.
CROP_IMAGES_DIRNAME = "crop_images"
MATCH_OUTLIER, MATCH_INLIER = 1, 2  # the dashboard's per-match status codes


def crop_image_name(pair_name: str) -> str:
    """File name of a crop ("station/name") under <map>/crop_images."""
    return pair_name.replace("/", "__") + ".jpg"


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
    def __init__(self, focal: float, width: int, height: int, cx: float | None = None, cy: float | None = None) -> None:
        # Principal point: the image centre unless stated (queries.json "cx"/"cy", e.g. a ZED's
        # rectified cameras, whose principal point sits ~10 px off centre).
        self.focal = focal
        self.cx = (width - 1) / 2 if cx is None else cx
        self.cy = (height - 1) / 2 if cy is None else cy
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


@dataclass
class Uncertainty:
    position_m: float = float("inf")  # median over splits of half the gap between the halves' centres
    rotation_deg: float = float("inf")
    along_m: float = float("inf")  # the position gap's part along the first view's optical axis
    across_m: float = float("inf")  # and across it
    splits: int = 0  # splits whose both halves solved


def _uncertainty(
    solver: RigSolver, p2: Floats, p3: Floats, cam_idx: NDArray[np.intp], cam_rot: Floats, full: Solution
) -> Uncertainty:
    """Split-half uncertainty, as the median over SPLITS random splits of the inliers.

    One split is a single draw: for a pose with true uncertainty s it can read anywhere from about
    0.5 s to 2.8 s, so a gate on it passes or fails sound poses on the luck of the shuffle.
    """
    kept = np.flatnonzero(full.inliers)
    axis = full.world_from_rig @ cam_rot[0].T[:, 2]  # first view's optical axis, world frame
    rng = np.random.default_rng(0)
    pos: list[float] = []
    rot: list[float] = []
    along: list[float] = []
    across: list[float] = []
    for _ in range(SPLITS):
        half = rng.permutation(len(kept)) < len(kept) // 2
        a = solver.solve(p2[kept[half]], p3[kept[half]], cam_idx[kept[half]], cam_rot)
        b = solver.solve(p2[kept[~half]], p3[kept[~half]], cam_idx[kept[~half]], cam_rot)
        if a is None or b is None:
            continue
        d = (a.centre - b.centre) / 2
        pos.append(float(np.linalg.norm(d)))
        rot.append(_angle_deg(a.world_from_rig, b.world_from_rig) / 2)
        along.append(abs(float(d @ axis)))
        across.append(float(np.linalg.norm(d - (d @ axis) * axis)))
    if len(pos) < MIN_SPLITS:
        return Uncertainty(splits=len(pos))
    return Uncertainty(
        float(np.median(pos)), float(np.median(rot)), float(np.median(along)), float(np.median(across)), len(pos)
    )


def _gate_failures(full: Solution | None, unc: Uncertainty, gates: Gates) -> list[str]:
    """Why a pose falls short of one grade's gates; empty when it passes."""
    if full is None:
        return ["pose estimation failed"]
    reasons: list[str] = []
    inliers = int(full.inliers.sum())
    if inliers < gates.min_inliers:
        reasons.append(f"{inliers} inliers (< {gates.min_inliers})")
    if full.reprojection_px > gates.max_reprojection_px:
        reasons.append(f"median reprojection {full.reprojection_px:.2f} px (> {gates.max_reprojection_px:g})")
    if unc.position_m > gates.max_sigma_m:
        reasons.append(f"position uncertainty {unc.position_m:.3f} m (> {gates.max_sigma_m:g})")
    if unc.rotation_deg > gates.max_sigma_deg:
        reasons.append(f"rotation uncertainty {unc.rotation_deg:.2f} deg (> {gates.max_sigma_deg:g})")
    if full.rival_m > gates.max_sigma_m or full.rival_deg > gates.max_sigma_deg:
        reasons.append(
            f"ambiguous: another pose {full.rival_m * 100:.0f} cm / {full.rival_deg:.2f} deg away fits nearly as well"
        )
    return reasons


def _camera_from_map(world_from_cam_blk: Floats, centre_blk: Floats) -> dict[str, Any]:
    """A pose as the dashboard's camera_from_map_transform (map convention, world-to-camera)."""
    world_from_cam = MAP_FROM_BLK @ world_from_cam_blk
    camera_from_world = world_from_cam.T
    t = -camera_from_world @ (MAP_FROM_BLK @ centre_blk)
    q = Rotation.from_matrix(camera_from_world).as_quat()
    return {
        "translation": {"x": float(t[0]), "y": float(t[1]), "z": float(t[2])},
        "rotation": {"x": float(q[0]), "y": float(q[1]), "z": float(q[2]), "w": float(q[3])},
    }


@dataclass
class _ViewResult:
    """One view's share of its frame's solve, for its detail file."""

    corr: Correspondences
    num_keypoints: int
    inliers: NDArray[np.bool_]  # per correspondence
    residual_px: Floats  # per correspondence; -1 where there is no pose
    world_from_cam: Floats | None  # BLK frame
    centre: Floats | None


def _view_detail(
    view: _ViewResult,
    solver: RigSolver,
    reconstruction_id: str,
    crops_by_name: dict[str, CropFeatures],
    crop_dir: Path,
    entry: dict[str, Any],
    timings_ms: dict[str, float],
) -> dict[str, Any]:
    """The dashboard's per-image detail (LocalizationDetail), with each matched BLK crop as a "pair"."""
    corr = view.corr
    names = np.array(corr.crop, dtype=object)
    counts = {n: int((names == n).sum()) for n in corr.raw_matches}
    inliers = {n: int(view.inliers[names == n].sum()) for n in corr.raw_matches}
    ranked = sorted(corr.raw_matches, key=lambda n: (-inliers[n], -counts[n], -corr.raw_matches[n]))[:DETAIL_PAIRS]
    pairs: list[dict[str, Any]] = []
    for rank, name in enumerate(ranked):
        item = crops_by_name[name]
        crop = item.crop
        path = crop_dir / crop_image_name(name)
        if not path.exists():
            crop_dir.mkdir(parents=True, exist_ok=True)
            Image.fromarray(crop.color).save(path, quality=90)
        m = names == name
        res = view.residual_px[m]
        inl = view.inliers[m]
        distance = view_angle = None
        if view.centre is not None and view.world_from_cam is not None:
            distance = float(np.linalg.norm(view.centre - crop.centre))
            cosine = float(np.dot(view.world_from_cam[:, 2], crop.rotation[:, 2]))
            view_angle = float(np.degrees(np.arccos(np.clip(cosine, -1, 1))))
        pairs.append({
            "rank": rank,
            "image_id": rank,
            "name": name,
            "width": crop.size,
            "height": crop.size,
            # Every crop is matched (no retrieval); the score is this crop's share of the view's raw matches.
            "retrieval_score": corr.raw_matches[name] / max(1, sum(corr.raw_matches.values())),
            "num_keypoints": len(item.features.keypoints),
            "num_matches": corr.raw_matches[name],
            "num_correspondences": int(m.sum()),
            "num_inliers": int(inl.sum()),
            "inlier_ratio": float(inl.mean()) if m.any() else 0.0,
            "reprojection_error_median": float(np.median(res[inl])) if inl.any() else None,
            "distance_m": distance,
            "view_angle_deg": view_angle,
            "query_xy": corr.points2d[m].tolist(),
            "database_xy": corr.crop_xy[m].tolist(),
            "status": [MATCH_INLIER if i else MATCH_OUTLIER for i in inl],
            "reprojection_error_px": res.tolist(),
        })
    metrics = entry["metrics"]
    return {
        "reconstruction_id": reconstruction_id,
        "camera": {
            "width": solver.camera.width,
            "height": solver.camera.height,
            "orientation": "TOP_LEFT",
            "fx": solver.focal,
            "fy": solver.focal,
            "cx": solver.cx,
            "cy": solver.cy,
        },
        "retrieval_top_k": len(crops_by_name),  # every crop of the map is matched
        "ransac_threshold": THRESHOLD_PX,
        "num_query_keypoints": view.num_keypoints,
        "timings_ms": timings_ms,
        "pairs": pairs,
        # The rig's pooled pose carried to this view, kept when the gates rejected it.
        "camera_from_map_transform": _camera_from_map(view.world_from_cam, view.centre)
        if view.world_from_cam is not None and view.centre is not None
        else None,
        "metrics": None
        if metrics is None
        else {**metrics, "measurement_covariance": None, "pnp_covariance": None, "pipeline_version": "blk_eval"},
        # BLK runs have no calibrated confidence; "passed" means every rig gate passed.
        "gate": {"loose_min": 0.0, "tight_min": 0.0, "passed": entry["status"] == "ok"},
        "failure_reason": entry["error"],
        "rig": entry.get("rig"),
    }


def localize_dir(
    map_dir: Path,
    image_dir: Path,
    run_dir: Path,
    run_id: str,
    reconstruction_id: str,
    fov_deg: float | None = None,
    focal_px: float | None = None,
    detail: bool = False,
    grade: str = "localization",
) -> dict[str, Any]:
    if grade not in GRADES:
        raise ValueError(f"grade must be one of {GRADES}, not {grade!r}")
    queries, meta = _queries(image_dir)
    if not queries:
        raise ValueError(f"No images in {image_dir}")
    run_dir.mkdir(parents=True, exist_ok=True)
    progress_path = run_dir / "progress.json"
    progress_path.write_text(json.dumps({"completed": 0, "total": len(queries)}))

    with Image.open(queries[0].path) as first:
        width, height = first.size
    solver = RigSolver(_focal(meta, width, fov_deg, focal_px), width, height, meta.get("cx"), meta.get("cy"))
    matcher = make_matcher("aliked")
    crop_features = extract_crops(matcher, crop_module.load_crops(map_dir / "crops"))
    crops_by_name = {f"{c.crop.station}/{c.crop.name}": c for c in crop_features}
    if detail:
        (run_dir / DETAILS_DIRNAME).mkdir(exist_ok=True)

    frames: dict[str, list[int]] = defaultdict(list)
    for i, q in enumerate(queries):
        frames[q.frame].append(i)
    entries: list[dict[str, Any] | None] = [None] * len(queries)
    done = 0
    for frame, members in frames.items():
        started = time.perf_counter()
        p2s, p3s, idx, stations = [], [], [], []
        per_view: dict[int, int] = {}
        thumbs: dict[int, str] = {}
        corrs: dict[int, Correspondences] = {}
        keypoint_counts: dict[int, int] = {}
        for v, i in enumerate(members):
            with Image.open(queries[i].path) as image:
                rgb = image.convert("RGB")
            thumbs[i] = _thumbnail(rgb)
            features = matcher.extract(np.asarray(rgb))
            corr = correspond(matcher, features, crop_features)
            corrs[i] = corr
            keypoint_counts[i] = len(features.keypoints)
            per_view[i] = len(corr)
            p2s.append(corr.points2d)
            p3s.append(corr.points3d)
            idx += [v] * len(corr)
            stations += list(corr.station)
        p2, p3, cam_idx = np.concatenate(p2s), np.concatenate(p3s), np.array(idx, dtype=np.intp)
        cam_rot = np.stack([queries[i].rig_from_cam.T for i in members])  # cam_from_rig
        full = solver.solve(p2, p3, cam_idx, cam_rot)
        unc = _uncertainty(solver, p2, p3, cam_idx, cam_rot, full) if full is not None else Uncertainty()
        failures = {g: _gate_failures(full, unc, GATES[g]) for g in GRADES}
        accepted = [g for g in GRADES[: GRADES.index(grade) + 1] if not failures[g]]
        reached = accepted[0] if accepted else None
        # A posed frame keeps why it missed reference grade; a rejected one, why it missed the run's grade.
        reasons = [] if reached else failures[grade]
        rig: dict[str, Any] = {
            "frame": frame,
            "views": len(members),
            "correspondences": len(p2),
            "num_inliers": int(full.inliers.sum()) if full else 0,
            "grade": reached,
            "reference_failures": failures["reference"],
            "sigma_position_m": unc.position_m,
            "sigma_rotation_deg": unc.rotation_deg,
            "sigma_along_view_m": unc.along_m,
            "sigma_across_view_m": unc.across_m,
            "sigma_splits": unc.splits,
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
                "status": "ok" if reached else "failed",
                "grade": reached,
                "error": "; ".join(reasons) or None,
                "position": None,
                "quaternion_xyzw": None,
                "rpy_deg": None,
                "metrics": None,
                "has_detail": detail,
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
            if full is not None and reached:
                world_from_cam = MAP_FROM_BLK @ full.world_from_rig @ q.rig_from_cam
                quat = Rotation.from_matrix(world_from_cam).as_quat()
                centre = MAP_FROM_BLK @ full.centre
                roll, pitch, yaw = Rotation.from_quat(quat).as_euler("xyz", degrees=True)
                entry["position"] = {"x": float(centre[0]), "y": float(centre[1]), "z": float(centre[2])}
                entry["quaternion_xyzw"] = [float(c) for c in quat]
                entry["rpy_deg"] = {"roll": float(roll), "pitch": float(pitch), "yaw": float(yaw)}
            entries[i] = entry
        if detail:
            frame_ms = (time.perf_counter() - started) * 1000
            x = (
                np.concatenate([Rotation.from_matrix(full.world_from_rig.T).as_rotvec(), full.centre])
                if full is not None
                else None
            )
            for v, i in enumerate(members):
                sel = cam_idx == v
                res = (
                    np.linalg.norm(solver.residuals(x, p2[sel], p3[sel], cam_rot, cam_idx[sel]), axis=1)
                    if x is not None
                    else -np.ones(int(sel.sum()))
                )
                view = _ViewResult(
                    corrs[i],
                    keypoint_counts[i],
                    full.inliers[sel] if full is not None else np.zeros(int(sel.sum()), bool),
                    res,
                    full.world_from_rig @ queries[i].rig_from_cam if full is not None else None,
                    full.centre if full is not None else None,
                )
                view_entry = entries[i]
                assert view_entry is not None
                timings = {"frame (all views)": frame_ms, "total": frame_ms / len(members)}
                (run_dir / DETAILS_DIRNAME / f"{i}.json").write_text(
                    json.dumps(
                        _view_detail(
                            view,
                            solver,
                            reconstruction_id,
                            crops_by_name,
                            map_dir / CROP_IMAGES_DIRNAME,
                            view_entry,
                            timings,
                        )
                    )
                )
        done += len(members)
        progress_path.write_text(json.dumps({"completed": done, "total": len(queries)}))
        print(
            f"frame {frame}: {reached + ' grade' if reached else 'failed (' + '; '.join(reasons) + ')'}, "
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
        "fov_deg": float(np.degrees(2 * np.arctan(width / 2 / solver.focal))),
        "focal_length_px": solver.focal,
        "detail": detail,
        "grade": grade,
        "gates": {g: asdict(GATES[g]) for g in GRADES[: GRADES.index(grade) + 1]},
        "uncertainty_splits": SPLITS,
        "method": "blk360 crops (ALIKED + LightGlue), central rig per frame"
        if meta
        else "blk360 crops (ALIKED + LightGlue), per image",
        "images": images,
    }
    (run_dir / "results.json").write_text(json.dumps(result))
    return result
