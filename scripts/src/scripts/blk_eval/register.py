"""Place the Insta360 map in the BLK frame with one rigid transform, and nothing more.

Fairness rules (design/blk360-reference-evaluation.md):

- The transform is rigid -- SE(3) when the map claims metric scale, as an IMU-scaled one does --
  and the similarity fit is reported beside it, so a scale error shows instead of being absorbed.
  The map's own poses and points are never adjusted toward the scan.
- Pairs come from map images away from the test images: any whose camera lies within
  `exclude_radius_m` of a test image's ground truth is left out of the fit. `evaluate` goes one
  step further and refits without each test image's surroundings (a held-out alignment).

Pairs are found in two passes. The coarse pass matches a sample of map images (or the station-pause
images, named) against every crop, and fits a first transform. With that, the fine pass knows
where every map image sits relative to the stations, so it takes images near a station and matches
each only against crops looking the same way: far fewer matches, and fewer wrong ones.

Within one image, the matched laser points must agree on a single camera pose (PnP against the
map image's own camera) before any of its pairs count. That throws out most wrong matches before
the transform fit ever sees them.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
import pycolmap
from numpy.typing import NDArray  # noqa: TID251 -- pair sets of varying length

from .correspond import CropFeatures, correspond
from .features import Matcher
from .geometry import Floats, RobustFit, Sim3, apply, huber_refit, ransac_sim3, sim3_record, transform_pose
from .ground_truth import solve_pose
from .insta_map import MapImage, with_keypoints

PAIRS_FILE = "pairs.npz"
REGISTRATION_FILE = "registration.json"
MIN_IMAGE_INLIERS = 15
IMAGE_PNP_THRESHOLD_PX = 4.0


@dataclass(frozen=True)
class RegistrationSettings:
    coarse_images: int = 60  # sampled evenly, each matched against every crop
    fine_images: int = 300  # near a station, each matched against the crops facing its way
    near_station_m: float = 4.0
    max_view_angle_deg: float = 75.0  # between a map image's axis and a crop's, for the fine pass
    exclude_radius_m: float = 3.0  # map images this close to a test image take no part
    threshold_m: float = 0.15  # RANSAC inlier distance, BLK frame
    huber_m: float = 0.05
    metric: bool = True  # the map has metric scale: the primary transform is SE(3)
    coarse_names: list[str] = field(default_factory=list[str])  # station-pause images, if known


@dataclass
class Pairs:
    map_points: list[Floats] = field(default_factory=list[Floats])
    blk_points: list[Floats] = field(default_factory=list[Floats])
    stations: list[str] = field(default_factory=list[str])
    image_index: list[NDArray[np.intp]] = field(default_factory=list[NDArray[np.intp]])
    images: list[str] = field(default_factory=list[str])
    image_centres: list[Floats] = field(default_factory=list[Floats])  # map frame, one per image

    def arrays(self) -> dict[str, Any]:
        if not self.map_points:
            raise ValueError("no map image produced a consistent set of pairs")
        index = np.concatenate(self.image_index)
        centres = np.asarray(self.image_centres)
        return {
            "map_points": np.vstack(self.map_points),
            "blk_points": np.vstack(self.blk_points),
            "stations": np.asarray(self.stations),
            "image_index": index,
            "image_centres_map": centres[index],
            "images": np.asarray(self.images),
        }


Progress = Callable[[str, int, int], None]
ImageLoader = Callable[[MapImage], NDArray[np.uint8] | None]
Keypointer = Callable[[MapImage], MapImage]


def _image_pairs(
    matcher: Matcher, pixels: NDArray[np.uint8], image: MapImage, crops: list[CropFeatures]
) -> tuple[Floats, Floats, list[str]] | None:
    found = correspond(matcher, matcher.extract(pixels), crops)
    solve = solve_pose(found.points2d, found.points3d, image.camera, IMAGE_PNP_THRESHOLD_PX)
    if solve is None or solve.inliers.sum() < MIN_IMAGE_INLIERS:
        return None
    consistent = found.subset(solve.inliers)
    map_points, linked = image.link(consistent.points2d)
    if not linked.any():
        return None
    return map_points[linked], consistent.points3d[linked], [s for s, keep in zip(consistent.station, linked) if keep]


def _collect(
    pairs: Pairs,
    matcher: Matcher,
    images: list[MapImage],
    crops_for: Callable[[MapImage], list[CropFeatures]],
    load: ImageLoader,
    keypoints: Keypointer,
    progress: Progress | None,
    phase: str,
) -> None:
    for k, image in enumerate(images):
        if progress is not None:
            progress(phase, k, len(images))
        crops = crops_for(image)
        pixels = load(image) if crops else None
        if pixels is None:
            continue
        found = _image_pairs(matcher, pixels, keypoints(image), crops)
        if found is None:
            continue
        map_points, blk_points, stations = found
        pairs.map_points.append(map_points)
        pairs.blk_points.append(blk_points)
        pairs.stations += stations
        pairs.image_index.append(np.full(len(map_points), len(pairs.images), dtype=np.intp))
        pairs.images.append(image.name)
        pairs.image_centres.append(image.centre)
    if progress is not None:
        progress(phase, len(images), len(images))


def _evenly(items: list[MapImage], count: int) -> list[MapImage]:
    if count <= 0 or not items:
        return []
    if len(items) <= count:
        return items
    return [items[int(i)] for i in np.linspace(0, len(items) - 1, count).round().astype(int)]


def _fit(
    arrays: dict[str, Any], keep: NDArray[np.bool_], settings: RegistrationSettings, with_scale: bool
) -> RobustFit:
    src, dst = arrays["map_points"][keep], arrays["blk_points"][keep]
    coarse = ransac_sim3(src, dst, settings.threshold_m, with_scale)
    refined = huber_refit(src, dst, coarse.transform, with_scale, settings.huber_m, settings.threshold_m)
    # report against every pair, with the excluded ones counted as outliers
    residuals = np.linalg.norm(apply(refined.transform, arrays["map_points"]) - arrays["blk_points"], axis=1)
    return RobustFit(refined.transform, keep & (residuals < settings.threshold_m), residuals)


def _excluded(transform: Sim3, arrays: dict[str, Any], test_centres: Floats, radius: float) -> NDArray[np.bool_]:
    if len(test_centres) == 0 or radius <= 0:
        return np.zeros(len(arrays["map_points"]), dtype=bool)
    centres = apply(transform, arrays["image_centres_map"])
    distance = np.linalg.norm(centres[:, None, :] - test_centres[None, :, :], axis=2).min(axis=1)
    return distance < radius


def register(
    matcher: Matcher,
    crops: list[CropFeatures],
    images: list[MapImage],
    load: ImageLoader,
    keypoints: Keypointer,
    settings: RegistrationSettings,
    test_centres: Floats,
    progress: Progress | None = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """(registration record, pair arrays) for the map's images against the crops."""
    pairs = Pairs()
    by_name = {image.name: image for image in images}
    if settings.coarse_names:
        missing = [n for n in settings.coarse_names if n not in by_name]
        if missing:
            raise ValueError(f"not in the map: {', '.join(missing[:5])}")
        coarse_images = [by_name[n] for n in settings.coarse_names]
    else:
        coarse_images = _evenly(images, settings.coarse_images)
    _collect(pairs, matcher, coarse_images, lambda _: crops, load, keypoints, progress, "coarse")
    arrays = pairs.arrays()
    first = ransac_sim3(arrays["map_points"], arrays["blk_points"], settings.threshold_m, with_scale=True)

    # fine pass: images near a station, against the crops that face the same way
    station_centres = {c.crop.station: c.crop.centre for c in crops}
    used = set(pairs.images)

    def placed(image: MapImage) -> tuple[Floats, Floats]:
        return transform_pose(first.transform, image.rotation, image.centre)

    def near(image: MapImage) -> bool:
        _, centre = placed(image)
        return min(float(np.linalg.norm(centre - c)) for c in station_centres.values()) < settings.near_station_m

    cos_view = np.cos(np.radians(settings.max_view_angle_deg))

    def facing(image: MapImage) -> list[CropFeatures]:
        rotation, centre = placed(image)
        axis = rotation[:, 2]
        return [
            c
            for c in crops
            if np.linalg.norm(c.crop.centre - centre) < 2 * settings.near_station_m
            and float(axis @ c.crop.rotation[:, 2]) > cos_view
        ]

    fine_candidates = [image for image in images if image.name not in used and near(image)]
    _collect(pairs, matcher, _evenly(fine_candidates, settings.fine_images), facing, load, keypoints, progress, "fine")
    arrays = pairs.arrays()

    excluded = _excluded(first.transform, arrays, test_centres, settings.exclude_radius_m)
    keep = ~excluded
    similarity = _fit(arrays, keep, settings, with_scale=True)
    rigid = _fit(arrays, keep, settings, with_scale=False)
    primary = rigid if settings.metric else similarity

    def stats(fit: RobustFit) -> dict[str, float]:
        # over the pairs the fit was allowed to use; the excluded ones are counted separately
        return RobustFit(fit.transform, fit.inliers[keep], fit.residuals[keep]).stats()

    arrays["inliers"] = primary.inliers
    arrays["excluded"] = excluded

    stations = arrays["stations"]
    by_station: dict[str, Any] = {}
    for name in sorted(set(stations.tolist())):
        mask = (stations == name) & primary.inliers
        by_station[name] = {
            "inliers": int(mask.sum()),
            "residual_median_m": float(np.median(primary.residuals[mask])) if mask.any() else None,
        }
    record = {
        "primary": "se3" if settings.metric else "sim3",
        "transform": sim3_record(primary.transform),
        "se3": {**sim3_record(rigid.transform), **stats(rigid)},
        "sim3": {**sim3_record(similarity.transform), **stats(similarity)},
        "scale_error": similarity.transform[0] - 1.0,
        "coarse": {**sim3_record(first.transform), **first.stats()},
        "images_with_pairs": len(arrays["images"]),
        "pairs_excluded_near_tests": int(excluded.sum()),
        "test_images_excluded_around": len(test_centres),
        "by_station": by_station,
        "settings": asdict(settings),
    }
    return record, arrays


def save(directory: Path, record: dict[str, Any], arrays: dict[str, Any]) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    (directory / REGISTRATION_FILE).write_text(json.dumps(record, indent=2))
    np.savez_compressed(directory / PAIRS_FILE, **arrays)


def keypointer(reconstruction: pycolmap.Reconstruction) -> Keypointer:
    return lambda image: with_keypoints(reconstruction, image)
