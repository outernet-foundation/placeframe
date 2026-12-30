"""2D-3D correspondences between an image and the BLK crops.

Match the image against each crop, lift each matched crop keypoint through the crop's range image,
and keep the image keypoint paired with that laser point. Crops overlap, so one image keypoint can
pick up several laser points; where they agree one is kept, and where they disagree the keypoint is
ambiguous and dropped.
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 -- correspondence sets of varying length

from .crops import Crop, lift
from .features import Features, Matcher
from .geometry import Floats

MIN_CROP_MATCHES = 12  # fewer matches than this to one crop are as likely chance as not
DUPLICATE_AGREEMENT_M = 0.05


@dataclass(frozen=True)
class CropFeatures:
    crop: Crop
    features: Features


@dataclass
class Correspondences:
    query_index: NDArray[np.intp] = field(default_factory=lambda: np.zeros(0, dtype=np.intp))
    points2d: Floats = field(default_factory=lambda: np.zeros((0, 2)))
    points3d: Floats = field(default_factory=lambda: np.zeros((0, 3)))
    station: list[str] = field(default_factory=list[str])
    crop: list[str] = field(default_factory=list[str])
    # Pixel of each correspondence's keypoint in its crop, for drawing matches.
    crop_xy: Floats = field(default_factory=lambda: np.zeros((0, 2)))
    # Raw LightGlue matches per crop ("station/name"), before lifting and de-duplication.
    raw_matches: dict[str, int] = field(default_factory=dict[str, int])

    def __len__(self) -> int:
        return len(self.query_index)

    def subset(self, mask: NDArray[np.bool_]) -> Correspondences:
        kept = np.flatnonzero(mask)
        return Correspondences(
            self.query_index[kept],
            self.points2d[kept],
            self.points3d[kept],
            [self.station[k] for k in kept],
            [self.crop[k] for k in kept],
            self.crop_xy[kept] if len(self.crop_xy) else self.crop_xy,
            self.raw_matches,
        )


def extract_crops(matcher: Matcher, crops: list[Crop]) -> list[CropFeatures]:
    return [CropFeatures(crop, matcher.extract(crop.color)) for crop in crops]


def correspond(matcher: Matcher, query: Features, crops: list[CropFeatures]) -> Correspondences:
    query_index: list[NDArray[np.intp]] = []
    points3d: list[Floats] = []
    station: list[str] = []
    crop_name: list[str] = []
    crop_xy: list[Floats] = []
    raw_matches: dict[str, int] = {}
    for item in crops:
        iq, ic = matcher.match(query, item.features)
        if len(iq) < MIN_CROP_MATCHES:
            continue
        raw_matches[f"{item.crop.station}/{item.crop.name}"] = len(iq)
        lifted, valid = lift(item.crop, item.features.keypoints[ic])
        if not valid.any():
            continue
        query_index.append(iq[valid])
        points3d.append(lifted[valid])
        crop_xy.append(item.features.keypoints[ic][valid])
        station += [item.crop.station] * int(valid.sum())
        crop_name += [f"{item.crop.station}/{item.crop.name}"] * int(valid.sum())
    if not query_index:
        return Correspondences(raw_matches=raw_matches)
    index = np.concatenate(query_index)
    xyz = np.vstack(points3d)

    # one laser point per image keypoint: keep the first where duplicates agree, drop disagreements
    order = np.argsort(index, kind="stable")
    keep = np.zeros(len(index), dtype=bool)
    start = 0
    while start < len(order):
        end = start
        while end + 1 < len(order) and index[order[end + 1]] == index[order[start]]:
            end += 1
        group = order[start : end + 1]
        spread = float(np.linalg.norm(xyz[group] - xyz[group].mean(0), axis=1).max()) if len(group) > 1 else 0.0
        if spread <= DUPLICATE_AGREEMENT_M:
            keep[group[0]] = True
        start = end + 1
    kept = np.flatnonzero(keep)
    return Correspondences(
        index[kept],
        query.keypoints[index[kept]],
        xyz[kept],
        [station[k] for k in kept],
        [crop_name[k] for k in kept],
        np.vstack(crop_xy)[kept],
        raw_matches,
    )
