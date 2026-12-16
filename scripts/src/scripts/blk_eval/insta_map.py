"""The Insta360 map's images, as registration needs them.

For each database image: its camera, its pose in the map, and its SfM keypoints with the 3D point
each one triangulated to. A keypoint matched against a BLK crop is linked to the map by snapping it
to the nearest SfM keypoint, which is how one matched pixel becomes a 3D-3D pair (the map's point,
the laser's point).

The reconstruction tar is the one howard-test caches under data/reconstructions/<id>.tar. Its
images are not in the tar -- a spherical capture's are rendered from its spheres -- so they are
read from a directory that `howard-test map-images` (or export-views) has filled, by COLMAP name
or by that name with `/` flattened to `__`.
"""

from __future__ import annotations

import re
import tarfile
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

import numpy as np
import pycolmap
from numpy.typing import NDArray  # noqa: TID251 -- keypoint sets of varying length
from PIL import Image
from scipy.spatial import cKDTree

from .geometry import Floats

SFM_MEMBERS = ("cameras.txt", "images.txt", "points3D.txt", "rigs.txt", "frames.txt")
LINK_RADIUS_PX = 2.0
_TIMESTAMP = re.compile(r"(\d+)\.\w+$")


@dataclass(frozen=True)
class MapImage:
    name: str
    camera: pycolmap.Camera
    rotation: Floats  # world_from_camera, map frame
    centre: Floats  # map frame
    keypoints: Floats  # (K, 2) SfM keypoints that have a 3D point
    points: Floats  # (K, 3) their 3D points, map frame

    @property
    def timestamp(self) -> int | None:
        match = _TIMESTAMP.search(self.name)
        return int(match.group(1)) if match else None

    def link(self, pixels: Floats, radius_px: float = LINK_RADIUS_PX) -> tuple[Floats, NDArray[np.bool_]]:
        """The map point of the SfM keypoint nearest each pixel, where one lies within the radius."""
        points = np.full((len(pixels), 3), np.nan)
        if len(self.keypoints) == 0 or len(pixels) == 0:
            return points, np.zeros(len(pixels), dtype=bool)
        distance, nearest = cast("tuple[Floats, NDArray[np.intp]]", cKDTree(self.keypoints).query(pixels))
        found = distance <= radius_px
        points[found] = self.points[nearest[found]]
        return points, found


def read_reconstruction(source: Path) -> pycolmap.Reconstruction:
    """A COLMAP model from a reconstruction tar (its sfm_model/) or a directory holding one."""
    if source.is_dir():
        return pycolmap.Reconstruction(str(source))
    with TemporaryDirectory() as scratch, tarfile.open(source, mode="r:*") as tar:
        wanted = {f"sfm_model/{name}" for name in SFM_MEMBERS}
        for member in tar:
            if member.name in wanted:
                handle = tar.extractfile(member)
                if handle is not None:
                    (Path(scratch) / Path(member.name).name).write_bytes(handle.read())
        return pycolmap.Reconstruction(scratch)


def map_images(reconstruction: pycolmap.Reconstruction) -> list[MapImage]:
    """Every posed image, without keypoints: a map holds thousands, and registration uses a few."""
    images: list[MapImage] = []
    for image in cast("dict[int, Any]", reconstruction.images).values():
        if not image.has_pose:
            continue
        pose = image.cam_from_world()
        rotation = np.asarray(pose.rotation.matrix(), dtype=np.float64)
        translation = np.asarray(pose.translation, dtype=np.float64)
        images.append(
            MapImage(
                image.name,
                reconstruction.cameras[image.camera_id],
                rotation.T,
                -rotation.T @ translation,
                np.zeros((0, 2)),
                np.zeros((0, 3)),
            )
        )
    images.sort(key=lambda m: (m.timestamp or 0, m.name))
    return images


def with_keypoints(reconstruction: pycolmap.Reconstruction, image: MapImage) -> MapImage:
    """The image with its triangulated SfM keypoints and their 3D points filled in."""
    found = cast("Any", reconstruction.find_image_with_name(image.name))  # None for a name it lacks
    if found is None:
        return image
    points3d = cast("Any", reconstruction.points3D)
    linked = [p for p in found.points2D if p.has_point3D()]
    keypoints = np.asarray([p.xy for p in linked], dtype=np.float64).reshape(-1, 2)
    points = np.asarray([points3d[p.point3D_id].xyz for p in linked], dtype=np.float64).reshape(-1, 3)
    return MapImage(image.name, image.camera, image.rotation, image.centre, keypoints, points)


def image_path(directory: Path, name: str) -> Path | None:
    for candidate in (directory / name, directory / name.replace("/", "__")):
        if candidate.is_file():
            return candidate
    return None


def load_image(directory: Path, image: MapImage) -> NDArray[np.uint8] | None:
    path = image_path(directory, image.name)
    if path is None:
        return None
    pixels = np.asarray(Image.open(path).convert("RGB"))
    if (pixels.shape[1], pixels.shape[0]) != (image.camera.width, image.camera.height):
        raise ValueError(
            f"{path} is {pixels.shape[1]}x{pixels.shape[0]} but the map's camera is "
            f"{image.camera.width}x{image.camera.height}; resolve it at the map's size (map-images --size)"
        )
    return pixels
