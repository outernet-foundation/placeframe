# noqa-wrapper: pycolmap's Reconstruction container maps leave values() partially unknown and frame poses optional, so reading them typed requires a suppression boundary

from __future__ import annotations

from typing import ValuesView, cast

from pycolmap import Frame, Point3D, Reconstruction, Rigid3d
from pycolmap import Image as ColmapImage


def points3d_values(reconstruction: Reconstruction) -> ValuesView[Point3D]:
    return cast(ValuesView[Point3D], reconstruction.points3D.values())  # pyright: ignore[reportUnknownMemberType]


def frames_values(reconstruction: Reconstruction) -> ValuesView[Frame]:
    return cast(ValuesView[Frame], reconstruction.frames.values())  # pyright: ignore[reportUnknownMemberType]


def images_values(reconstruction: Reconstruction) -> ValuesView[ColmapImage]:
    return cast(ValuesView[ColmapImage], reconstruction.images.values())  # pyright: ignore[reportUnknownMemberType]


def frame_rig_from_world(frame: Frame) -> Rigid3d:
    return cast(Rigid3d, frame.rig_from_world)


def image_frame_pose(reconstruction: Reconstruction, image_id: int) -> Rigid3d:
    frame = cast(Frame, reconstruction.images[image_id].frame)
    return cast(Rigid3d, frame.rig_from_world)
