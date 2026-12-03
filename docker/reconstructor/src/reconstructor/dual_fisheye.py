"""The two lenses behind a spherical capture stitched from a dual-fisheye camera.

An Insta360 .insv is stitched (panorama.insv) into a sphere centred on lens 0: lens 0's half is
exact, and lens 1's rays are turned into lens 0's frame but not moved, although lens 1 sits about
31 mm behind lens 0 on their shared axis (the factory calibration's lens-1 translation). Near the
camera that offset is not negligible -- 1.8 degrees at 1 m -- and features seen through lens 1, or
across the stitch line, disagree with lens 0 by up to that much.

When a capture carries `<rig>/dual_fisheye.json`, each rendered view is assigned to the lens that
covers most of it, the other lens's pixels (and the cross-faded band between them) are masked out,
and the views assigned to lens 1 are placed at lens 1's centre in the rig, so every view is an exact
central camera at its own lens's optical centre. On the dodecahedron layout this keeps 98% of the
sphere outside the band, with the same views, images and pairs as without it.

The file holds, in panorama axes (y up, yaw 0 at the centre column; see panorama.projection):

    lens1_axis           unit direction lens 1 looks along
    lens1_offset_m       lens 1's optical centre relative to lens 0's, in metres
    blend_deg            the stitcher's cross-fade (panorama.insv BLEND_DEG): a pixel is one lens's alone
                         where the other's off-axis angle exceeds its own by this much
    metres_per_map_unit  how many metres one unit of the SfM map is before any IMU scaling, so the
                         offset can be stated in the map's units: 1.0 when the pose priors are
                         metric, otherwise an estimate (a fixed rig translation in the wrong units
                         would fight the map's scale). The Sim3d the IMU step applies scales rig
                         translations with the map, so a correct offset stays correct. Optional:
                         without it the file is ignored and the capture reconstructs as one centre.

The capture import writes the file for every .insv (panorama.insv.lens_geometry), with
metres_per_map_unit only when it is told the units.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from pathlib import Path

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from panorama.projection import View, focal_length, pano_from_cam

DUAL_FISHEYE_MEMBER = "dual_fisheye.json"

LENS0_AXIS = np.array([0.0, 0.0, 1.0])  # the sphere is stitched about lens 0's axis


@dataclass(frozen=True)
class DualFisheye:
    lens1_axis: NDArray[np.float64]
    lens1_offset_m: NDArray[np.float64]
    blend_deg: float
    metres_per_map_unit: float

    @classmethod
    def load(cls, path: Path) -> DualFisheye | None:
        """The lenses a capture records, or None when it records none or not the map's units."""
        if not path.exists():
            return None
        record = json.loads(path.read_text())
        if record.get("metres_per_map_unit") is None:
            print(f"{path}: no metres_per_map_unit, so the lens offset cannot be put in map units; not modelled")
            return None
        axis = np.asarray(record["lens1_axis"], dtype=np.float64)
        metres_per_map_unit = float(record["metres_per_map_unit"])
        if not metres_per_map_unit > 0:
            raise ValueError(f"{path}: metres_per_map_unit must be positive")
        return cls(
            lens1_axis=axis / np.linalg.norm(axis),
            lens1_offset_m=np.asarray(record["lens1_offset_m"], dtype=np.float64),
            blend_deg=float(record["blend_deg"]),
            metres_per_map_unit=metres_per_map_unit,
        )

    @property
    def lens1_offset_map(self) -> NDArray[np.float64]:
        """Lens 1's centre relative to lens 0's, in panorama axes and map units."""
        return self.lens1_offset_m / self.metres_per_map_unit

    def lens_of(self, directions: NDArray[np.float64]) -> NDArray[np.int8]:
        """0 or 1 for the lens each direction (panorama axes, unit) is stitched from alone; -1 in the band."""
        theta0 = np.degrees(np.arccos(np.clip(directions @ LENS0_AXIS, -1.0, 1.0)))
        theta1 = np.degrees(np.arccos(np.clip(directions @ self.lens1_axis, -1.0, 1.0)))
        return np.where(theta1 - theta0 > self.blend_deg, 0, np.where(theta0 - theta1 > self.blend_deg, 1, -1)).astype(
            np.int8
        )

    def view_lens(self, view: View, fov_deg: float, size: int = 256) -> int:
        """The lens that covers most of a view's image circle."""
        rays, inside = view_rays(view, size, fov_deg)
        lens = self.lens_of(rays[inside])
        return int((lens == 1).sum() > (lens == 0).sum())

    def view_mask(self, view: View, fov_deg: float, size: int, lens: int) -> NDArray[np.bool_]:
        """Pixels of a size x size view stitched from `lens` alone (and inside the image circle)."""
        rays, inside = view_rays(view, size, fov_deg)
        return inside & (self.lens_of(rays) == lens)


def view_rays(view: View, size: int, fov_deg: float) -> tuple[NDArray[np.float64], NDArray[np.bool_]]:
    """Each pixel's ray in panorama axes for an equidistant fisheye view, and whether it is in the image circle.

    The same geometry as panorama.projection.view_map's fisheye branch, which renders the view.
    """
    focal = focal_length(size, fov_deg, "fisheye")
    centre = (size - 1) / 2
    px, py = np.meshgrid(np.arange(size, dtype=np.float64), np.arange(size, dtype=np.float64))
    dx, dy = px - centre, py - centre
    radius = np.hypot(dx, dy)
    theta = radius / focal
    phi = np.arctan2(dy, dx)
    cam = np.stack([np.sin(theta) * np.cos(phi), np.sin(theta) * np.sin(phi), np.cos(theta)], axis=-1)
    return cam @ pano_from_cam(view).T, radius <= size / 2


def view_centre_in_rig(view_lens: int, dual: DualFisheye | None, reference: View) -> NDArray[np.float64]:
    """A view's optical centre in the rig frame (the reference view's camera frame), in map units."""
    if dual is None or view_lens == 0:
        return np.zeros(3)
    # pano_from_cam is orthogonal (a rotation composed with the y flip), so its transpose inverts it.
    return pano_from_cam(reference).T @ dual.lens1_offset_map


def offset_angle_deg(offset_m: float, distance_m: float) -> float:
    """How far a point `distance_m` away moves, in degrees, between two centres `offset_m` apart (at most)."""
    return math.degrees(math.atan2(offset_m, distance_m))


__all__ = ["DUAL_FISHEYE_MEMBER", "DualFisheye", "view_centre_in_rig", "view_rays"]
