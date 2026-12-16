"""Ground-truth poses of test images in the BLK frame, with an estimate of how good each one is.

Deliberately not the Placeframe localizer: it matches against every crop rather than a retrieved
few, keeps the laser's own 3D points rather than a triangulated map's, and refuses rather than
guesses. A ground truth built by the method under test shares that method's biases, and the
comparison then flatters it.

Each pose comes with two precision checks, because a pseudo ground truth that is not itself
measured is just a second opinion:

- split-half: the inliers split at random into two halves, each solved alone. Each half has twice
  the variance of the full solve, so their difference has four times it: half the difference is
  an estimate of the full solve's error.
- per-station: where two or more stations each carry enough inliers, each is solved on its own;
  their spread shows a station registration error or a lifting bias the split-half cannot.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from math import radians, tan
from pathlib import Path
from typing import Any, cast

import numpy as np
import pycolmap
from PIL import Image
from scipy.spatial.transform import Rotation

from .correspond import Correspondences, CropFeatures, correspond
from .features import Matcher
from .geometry import Floats, rotation_angle_deg

RANSAC_THRESHOLD_PX = 3.0
MIN_INLIERS = 60
MIN_STATION_INLIERS = 30
MAX_REPROJECTION_MEDIAN_PX = 2.0
MAX_SIGMA_POSITION_M = 0.03
MAX_SIGMA_ROTATION_DEG = 0.5
IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}
SPLIT_SEED = 0


@dataclass(frozen=True)
class PoseSolve:
    rotation: Floats  # world_from_camera
    centre: Floats
    inliers: np.ndarray
    reprojection_median_px: float


def camera_from_intrinsics(
    width: int, height: int, fov_deg: float | None, focal_length: float | None, camera_json: Path | None
) -> pycolmap.Camera:
    """The test camera: a COLMAP camera from a JSON file, or a pinhole from a FOV or focal length.

    The JSON form, for a calibrated camera with distortion:
    {"model": "OPENCV", "width": 4032, "height": 3024, "params": [fx, fy, cx, cy, k1, k2, p1, p2]}
    """
    if camera_json is not None:
        spec = json.loads(camera_json.read_text())
        return pycolmap.Camera(
            model=str(spec["model"]), width=int(spec["width"]), height=int(spec["height"]), params=spec["params"]
        )
    if focal_length is None:
        if fov_deg is None:
            raise ValueError("give the test camera's --fov-deg, --focal-length or --camera-json")
        focal_length = (width / 2.0) / tan(radians(fov_deg) / 2.0)
    return pycolmap.Camera(
        model="PINHOLE", width=width, height=height, params=[focal_length, focal_length, width / 2.0, height / 2.0]
    )


def solve_pose(
    points2d: Floats, points3d: Floats, camera: pycolmap.Camera, threshold_px: float = RANSAC_THRESHOLD_PX
) -> PoseSolve | None:
    if len(points2d) < 6:
        return None
    options = pycolmap.AbsolutePoseEstimationOptions()
    options.ransac.max_error = threshold_px
    result = cast(
        "dict[str, Any] | None",
        pycolmap.estimate_and_refine_absolute_pose(  # pyright: ignore[reportUnknownMemberType] -- returns an untyped dict
            np.ascontiguousarray(points2d), np.ascontiguousarray(points3d), camera, options
        ),
    )
    if result is None:
        return None
    cam_from_world = cast("pycolmap.Rigid3d", result["cam_from_world"])
    rotation = np.asarray(cam_from_world.rotation.matrix(), dtype=np.float64)
    translation = np.asarray(cam_from_world.translation, dtype=np.float64)
    inliers = np.asarray(result["inlier_mask"], dtype=bool)
    in_camera = points3d[inliers] @ rotation.T + translation
    projected = np.asarray(camera.img_from_cam(in_camera), dtype=np.float64)
    reprojection = np.linalg.norm(projected - points2d[inliers], axis=1)
    return PoseSolve(rotation.T, -rotation.T @ translation, inliers, float(np.median(reprojection)))


def _difference(a: PoseSolve, b: PoseSolve) -> tuple[float, float]:
    return float(np.linalg.norm(a.centre - b.centre)), rotation_angle_deg(a.rotation.T @ b.rotation)


def pose_record(rotation: Floats, centre: Floats) -> dict[str, Any]:
    return {
        "centre": centre.tolist(),
        "rotation": rotation.tolist(),
        "quaternion_xyzw": Rotation.from_matrix(rotation).as_quat().tolist(),
    }


def localize(
    correspondences: Correspondences, camera: pycolmap.Camera, threshold_px: float = RANSAC_THRESHOLD_PX
) -> dict[str, Any]:
    """A ground-truth record for one image's correspondences: pose, precision, and verdict."""
    record: dict[str, Any] = {"status": "failed", "reason": None, "correspondences": len(correspondences)}
    full = solve_pose(correspondences.points2d, correspondences.points3d, camera, threshold_px)
    if full is None:
        record["reason"] = "pose estimation failed"
        return record
    inliers = correspondences.subset(full.inliers)
    stations, counts = np.unique(np.asarray(inliers.station), return_counts=True)
    record |= pose_record(full.rotation, full.centre)
    record |= {
        "num_inliers": len(inliers),
        "reprojection_median_px": full.reprojection_median_px,
        "inliers_by_station": {str(s): int(c) for s, c in zip(stations, counts, strict=True)},
    }

    # split-half precision
    rng = np.random.default_rng(SPLIT_SEED)
    half = rng.permutation(len(inliers)) < len(inliers) // 2
    a = solve_pose(inliers.points2d[half], inliers.points3d[half], camera, threshold_px)
    b = solve_pose(inliers.points2d[~half], inliers.points3d[~half], camera, threshold_px)
    sigma_position, sigma_rotation = float("inf"), float("inf")
    if a is not None and b is not None:
        dp, dr = _difference(a, b)
        sigma_position, sigma_rotation = dp / 2.0, dr / 2.0
    record["sigma_position_m"] = sigma_position
    record["sigma_rotation_deg"] = sigma_rotation

    # per-station agreement
    station_poses: dict[str, Any] = {}
    for name, count in zip(stations, counts, strict=True):
        if count < MIN_STATION_INLIERS:
            continue
        mask = np.asarray(inliers.station) == name
        solve = solve_pose(inliers.points2d[mask], inliers.points3d[mask], camera, threshold_px)
        if solve is None:
            continue
        dp, dr = _difference(solve, full)
        station_poses[str(name)] = {"centre": solve.centre.tolist(), "position_offset_m": dp, "rotation_offset_deg": dr}
    record["station_poses"] = station_poses
    record["station_spread_m"] = (
        max(p["position_offset_m"] for p in station_poses.values()) if len(station_poses) >= 2 else None
    )

    reasons: list[str] = []
    if len(inliers) < MIN_INLIERS:
        reasons.append(f"{len(inliers)} inliers (< {MIN_INLIERS})")
    if full.reprojection_median_px > MAX_REPROJECTION_MEDIAN_PX:
        reasons.append(f"median reprojection {full.reprojection_median_px:.2f} px (> {MAX_REPROJECTION_MEDIAN_PX})")
    if sigma_position > MAX_SIGMA_POSITION_M:
        reasons.append(f"split-half position sigma {sigma_position:.3f} m (> {MAX_SIGMA_POSITION_M})")
    if sigma_rotation > MAX_SIGMA_ROTATION_DEG:
        reasons.append(f"split-half rotation sigma {sigma_rotation:.2f} deg (> {MAX_SIGMA_ROTATION_DEG})")
    record["status"] = "rejected" if reasons else "ok"
    record["reason"] = "; ".join(reasons) or None
    return record


def list_images(directory: Path) -> list[Path]:
    paths = sorted(p for p in directory.iterdir() if p.suffix.lower() in IMAGE_EXTENSIONS)
    if not paths:
        raise FileNotFoundError(f"no images in {directory}")
    return paths


def ground_truth(
    matcher: Matcher,
    crops: list[CropFeatures],
    images: list[Path],
    camera: pycolmap.Camera,
    threshold_px: float = RANSAC_THRESHOLD_PX,
    on_image: Any = None,
) -> dict[str, Any]:
    records: dict[str, Any] = {}
    for k, path in enumerate(images):
        image = np.asarray(Image.open(path).convert("RGB"))
        if (image.shape[1], image.shape[0]) != (camera.width, camera.height):
            records[path.name] = {
                "status": "failed",
                "reason": f"image is {image.shape[1]}x{image.shape[0]}, camera {camera.width}x{camera.height}",
            }
            continue
        features = matcher.extract(image)
        records[path.name] = localize(correspond(matcher, features, crops), camera, threshold_px)
        if on_image is not None:
            on_image(k + 1, len(images), path.name, records[path.name])
    return {
        "matcher": matcher.name,
        "camera": {
            "model": camera.model.name,
            "width": camera.width,
            "height": camera.height,
            "params": [float(v) for v in cast("list[float]", camera.params.tolist())],  # pyright: ignore[reportUnknownMemberType]
        },
        "ransac_threshold_px": threshold_px,
        "gates": {
            "min_inliers": MIN_INLIERS,
            "max_reprojection_median_px": MAX_REPROJECTION_MEDIAN_PX,
            "max_sigma_position_m": MAX_SIGMA_POSITION_M,
            "max_sigma_rotation_deg": MAX_SIGMA_ROTATION_DEG,
        },
        "images": records,
    }
