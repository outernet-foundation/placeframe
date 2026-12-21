"""Rendering a spherical capture's frames into the views COLMAP can model.

A spherical capture holds one whole-sphere (equirectangular) frame per instant,
which no COLMAP camera model represents: its fisheye models only cover rays
under 90 degrees off axis. `Rig` expands such a camera into several narrower
views (see rig.SphericalExpansion and the panorama package); this module writes
those views to disk, beside the sphere they came from, under the derived camera
ids the rest of the pipeline uses as image folders:

    rig0/camera0/<frame>.jpg          the sphere, as captured
    rig0/camera0_A/<frame>.jpg        the views rendered from it
    rig0/camera0_B/<frame>.jpg        ...

Only the kept keyframes are rendered, so this runs after keyframe selection.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from numpy import asarray, bool_, uint8
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from panorama.projection import ViewMap, render, view_map
from PIL import Image as PILImage
from scipy.ndimage import binary_erosion
from torch import Tensor
from torch import from_numpy  # type: ignore -- torch's stub leaves its numpy parameter unknown

from .rig import Rig, SphericalExpansion

# Keypoints nearer the rim than this (in pixels of the rendered view) are
# dropped: the image circle's edge against black is a strong, frame-invariant
# feature that would otherwise match like a pattern stuck to the lens.
IMAGE_CIRCLE_MARGIN_PX = 12


def inside_image_circle(keypoints: Tensor, width: int) -> Tensor:
    """Mask of the keypoints far enough inside a rendered view's image circle."""
    centre = (width - 1) / 2
    radius = ((keypoints[:, 0] - centre) ** 2 + (keypoints[:, 1] - centre) ** 2).sqrt()
    return radius <= width / 2 - IMAGE_CIRCLE_MARGIN_PX


def lens_mask(expansion: SphericalExpansion, camera_id: str, size: int) -> NDArray[bool_] | None:
    """Pixels of a view (at `size`) stitched from its own lens alone, or None when the capture names no lenses."""
    if expansion.dual_fisheye is None:
        return None
    return _lens_mask(expansion, camera_id, size)


# Keyed by the expansion's identity: it holds numpy arrays, so it cannot be hashed, and one job
# uses one expansion per rig for its whole run.
_MASKS: dict[tuple[int, str, int, bool], NDArray[bool_]] = {}


def _lens_mask(expansion: SphericalExpansion, camera_id: str, size: int) -> NDArray[bool_]:
    key = (id(expansion), camera_id, size, False)
    if key not in _MASKS:
        view = next(v for v in expansion.views if expansion.camera_id(v) == camera_id)
        assert expansion.dual_fisheye is not None
        _MASKS[key] = expansion.dual_fisheye.view_mask(view, expansion.fov_deg, size, expansion.lens_of_view(view))
    return _MASKS[key]


def inside_own_lens(expansion: SphericalExpansion, camera_id: str, keypoints: Tensor, width: int) -> Tensor | None:
    """Mask of the keypoints far enough inside the part of a view stitched from its own lens.

    The other lens's part is blacked out when the view is rendered, and that edge is fixed in the
    frame just as the image circle's is, so keypoints are kept the same margin away from it.
    """
    mask = lens_mask(expansion, camera_id, width)
    if mask is None:
        return None
    kept = _eroded(expansion, camera_id, width)
    x = keypoints[:, 0].round().long().clamp(0, width - 1).cpu()
    y = keypoints[:, 1].round().long().clamp(0, width - 1).cpu()
    return from_numpy(kept)[y, x].to(keypoints.device)


def _eroded(expansion: SphericalExpansion, camera_id: str, size: int) -> NDArray[bool_]:
    key = (id(expansion), camera_id, size, True)
    if key not in _MASKS:
        mask = _lens_mask(expansion, camera_id, size)
        _MASKS[key] = asarray(binary_erosion(mask, iterations=IMAGE_CIRCLE_MARGIN_PX), dtype=bool_)
    return _MASKS[key]


def spherical_frame_count(rig: Rig) -> int:
    """How many frames render_spherical_views will render for this rig: its kept keyframes, or none."""
    return len(rig.frame_poses) if rig.spherical_expansion is not None else 0


def render_spherical_views(
    rig: Rig, capture_session_directory: Path, on_frame: Callable[[], None] | None = None
) -> int:
    """Write every view of every kept frame of this rig's spherical camera.

    Returns the number of view images written; zero for a rig that has no
    spherical camera, which is every capture from a phone or a ZED. `on_frame`
    is called after each frame's views are written, so a long render reports
    progress (and can be cancelled) like the per-image work that follows it.
    """
    expansion = rig.spherical_expansion
    if expansion is None:
        return 0

    source_directory = capture_session_directory / rig.id / expansion.source_camera_id
    maps: dict[str, ViewMap] = {}
    written = 0
    for frame_id in rig.frame_poses:
        frame_path = source_directory / f"{frame_id}.jpg"
        with PILImage.open(frame_path) as opened:
            frame = asarray(opened.convert("RGB"), dtype=uint8)
        if not maps:
            height, width = frame.shape[:2]
            if width != 2 * height:
                raise ValueError(
                    f"{frame_path} is {width}x{height}; an equirectangular frame is twice as wide as it is high"
                )
            maps = {
                view.name: view_map(width, height, view, expansion.size, expansion.fov_deg) for view in expansion.views
            }
            print(
                f"Rig {rig.id}: rendering {len(expansion.views)} views of {len(rig.frame_poses)} spherical frames "
                f"({width}x{height} -> {expansion.size}px at {expansion.fov_deg} degrees)"
            )
            if expansion.dual_fisheye is not None:
                lens1 = [v.name for v in expansion.views if expansion.lens_of_view(v) == 1]
                print(
                    f"Rig {rig.id}: views masked to their own lens; lens 1 ({', '.join(lens1)}) offset "
                    f"{expansion.dual_fisheye.lens1_offset_m.round(5).tolist()} m "
                    f"= {expansion.dual_fisheye.lens1_offset_map.round(6).tolist()} map units"
                )

        for view in expansion.views:
            view_directory = capture_session_directory / rig.id / expansion.camera_id(view)
            view_directory.mkdir(parents=True, exist_ok=True)
            rendered: NDArray[uint8] = render(frame, maps[view.name])
            mask = lens_mask(expansion, expansion.camera_id(view), expansion.size)
            if mask is not None:  # only this view's own lens: black out the other and the band between
                rendered = rendered * mask[..., None].astype(uint8)
            PILImage.fromarray(rendered).save(view_directory / f"{frame_id}.jpg", quality=95)
            written += 1
        if on_frame is not None:
            on_frame()
    return written


__all__ = [
    "IMAGE_CIRCLE_MARGIN_PX",
    "inside_image_circle",
    "inside_own_lens",
    "lens_mask",
    "render_spherical_views",
    "spherical_frame_count",
]
