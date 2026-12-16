"""Pinhole crops of a BLK station, each pixel carrying a colour and a laser range.

A crop is a virtual pinhole camera at the scanner's centre. It is rendered from the station's own
returns: each one projected into the crop and the nearest kept per pixel. Because the camera sits
where the laser did, every direction holds one return, so nothing hidden from the scanner can show
through a gap -- and the colours, which the scanner took from the same centre, line up with the
ranges by construction, with no panorama-to-scan convention to get right.

Lifting a keypoint is then `Y = C + range * ray`. Most of the work is refusing keypoints whose
range cannot be trusted: on a depth edge a one-pixel slip moves the point from the foreground to
the background, and at a grazing angle a small angular error is a large error along the surface.
Matchers like corners, which sit on depth edges more often than not, so this filter matters.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from math import radians, tan
from pathlib import Path

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 -- image-shaped arrays of varying size
from PIL import Image

from .geometry import Floats, look_at_rotation
from .stations import Station

CROPS_SUFFIX = ".crops.npz"
DEFAULT_YAWS_DEG = tuple(float(y) for y in range(0, 360, 45))
DEFAULT_PITCHES_DEG = (-35.0, 0.0, 35.0)
DEFAULT_FOV_DEG = 90.0
DEFAULT_SIZE = 1024
MIN_RANGE_M = 0.3  # the tripod and anything brushing the scanner

# Lifting filters
EDGE_WINDOW = 2  # half-width: a 5x5 window around the keypoint
EDGE_RELATIVE = 0.03  # range spread in the window, as a fraction of the centre's range
MIN_VALID_FRACTION = 0.8  # of the window's pixels that must hold a return
MAX_INCIDENCE_DEG = 78.0  # between the viewing ray and the surface normal


@dataclass(frozen=True)
class Crop:
    station: str
    name: str
    centre: Floats  # the scanner's position, BLK frame
    rotation: Floats  # world_from_camera, OpenCV camera axes
    focal: float
    size: int
    color: NDArray[np.uint8]  # (size, size, 3)
    range: NDArray[np.float32]  # (size, size) metres along the ray, NaN where nothing returned

    @property
    def principal(self) -> float:
        return self.size / 2.0

    def rays(self, pixels: Floats) -> Floats:
        """Unit rays in the BLK frame through pixel coordinates (pixel centres at +0.5)."""
        c = self.principal
        cam = np.column_stack([(pixels[:, 0] - c) / self.focal, (pixels[:, 1] - c) / self.focal, np.ones(len(pixels))])
        cam /= np.linalg.norm(cam, axis=1, keepdims=True)
        return cam @ self.rotation.T

    def camera_params(self) -> list[float]:
        """COLMAP PINHOLE parameters: fx, fy, cx, cy."""
        return [self.focal, self.focal, self.principal, self.principal]


def crop_layout(
    up: Floats,
    yaws_deg: tuple[float, ...] = DEFAULT_YAWS_DEG,
    pitches_deg: tuple[float, ...] = DEFAULT_PITCHES_DEG,
    heading: Floats | None = None,
) -> list[tuple[str, Floats]]:
    """(name, world_from_camera) for every yaw x pitch, about the station's vertical axis."""
    u = up / np.linalg.norm(up)
    reference = heading if heading is not None else np.array([1.0, 0.0, 0.0])
    x = reference - (reference @ u) * u
    if np.linalg.norm(x) < 1e-6:
        x = np.array([0.0, 1.0, 0.0]) - u[1] * u
    x /= np.linalg.norm(x)
    y = np.cross(u, x)
    layout: list[tuple[str, Floats]] = []
    for pitch in pitches_deg:
        for yaw in yaws_deg:
            p, w = radians(pitch), radians(yaw)
            forward = np.cos(p) * (np.cos(w) * x + np.sin(w) * y) + np.sin(p) * u
            layout.append((f"y{yaw:03.0f}_p{pitch:+03.0f}", look_at_rotation(forward, u)))
    return layout


def _fill_holes(color: NDArray[np.uint8], ranges: NDArray[np.float32], passes: int) -> None:
    """Fill empty pixels with the mean of their 8-neighbours on the nearest surface, in place.

    A scan sparser than the crop's pixels leaves a pattern of empty pixels; `passes` rounds close
    gaps that many pixels wide. The mean is over the neighbours within EDGE_RELATIVE of the nearest
    one, so a foreground edge is not blended with the background behind it. It is a mean and not a
    pick: taking one neighbour by any rule (say the nearest range) copies from the same side every
    time on a slanted surface, shifting the texture there by up to half a scan step -- about 9 mm
    at 5 m for a 0.2 degree scan, a bias in every point lifted from it.
    """
    h, w = ranges.shape
    for _ in range(passes):
        empty = np.isnan(ranges)
        if not empty.any():
            return
        padded_range = np.pad(ranges, 1, constant_values=np.nan)
        padded_color = np.pad(color, ((1, 1), (1, 1), (0, 0))).astype(np.float32)
        shifts = [(dy, dx) for dy in (-1, 0, 1) for dx in (-1, 0, 1) if (dy, dx) != (0, 0)]
        neighbours = np.stack([padded_range[1 + dy : 1 + dy + h, 1 + dx : 1 + dx + w] for dy, dx in shifts])
        nearest = np.min(np.nan_to_num(neighbours, nan=np.inf), axis=0)
        same_surface = np.isfinite(neighbours) & (neighbours <= nearest * (1 + EDGE_RELATIVE))
        count = same_surface.sum(axis=0)
        fill = empty & (count > 0)
        if not fill.any():
            return
        weights = same_surface.astype(np.float32)
        range_sum = (np.nan_to_num(neighbours) * weights).sum(axis=0)
        color_sum = sum(
            padded_color[1 + dy : 1 + dy + h, 1 + dx : 1 + dx + w] * weights[k][..., None]
            for k, (dy, dx) in enumerate(shifts)
        )
        safe = np.maximum(count, 1)
        ranges[fill] = (range_sum / safe)[fill]
        color[fill] = (np.asarray(color_sum) / safe[..., None])[fill].round().astype(np.uint8)


def render_station(
    station: Station,
    size: int = DEFAULT_SIZE,
    fov_deg: float = DEFAULT_FOV_DEG,
    yaws_deg: tuple[float, ...] = DEFAULT_YAWS_DEG,
    pitches_deg: tuple[float, ...] = DEFAULT_PITCHES_DEG,
    fill_passes: int | None = None,
) -> list[Crop]:
    focal = (size / 2.0) / tan(radians(fov_deg) / 2.0)
    pixel_deg = fov_deg / size
    if fill_passes is None:
        # enough passes to bridge the scan's own spacing at this crop's pixel size
        fill_passes = int(np.clip(np.ceil(station.angular_step_deg() / pixel_deg), 1, 4))

    offsets = station.points - station.centre
    ranges = np.linalg.norm(offsets, axis=1)
    keep = ranges > MIN_RANGE_M
    directions = offsets[keep] / ranges[keep, None]
    ranges = ranges[keep]
    colors = station.colors[keep]
    # a point is in the crop only if it is within the half-diagonal of the optical axis
    cos_half_diagonal = np.cos(np.arctan(np.sqrt(2.0) * tan(radians(fov_deg) / 2.0)))

    crops: list[Crop] = []
    for name, rotation in crop_layout(station.up, yaws_deg, pitches_deg):
        cam = directions @ rotation  # camera coordinates of the unit rays
        ahead = cam[:, 2] > cos_half_diagonal
        cam_in = cam[ahead]
        u = focal * cam_in[:, 0] / cam_in[:, 2] + size / 2.0
        v = focal * cam_in[:, 1] / cam_in[:, 2] + size / 2.0
        col = np.floor(u).astype(np.int64)
        row = np.floor(v).astype(np.int64)
        inside = (col >= 0) & (col < size) & (row >= 0) & (row < size)
        pixel = (row * size + col)[inside]
        point_range = ranges[ahead][inside]
        point_color = colors[ahead][inside]
        # nearest return per pixel: sort by pixel then range and keep each pixel's first
        order = np.lexsort((point_range, pixel))
        pixel, point_range, point_color = pixel[order], point_range[order], point_color[order]
        first = np.ones(len(pixel), dtype=bool)
        first[1:] = pixel[1:] != pixel[:-1]
        range_image = np.full(size * size, np.nan, dtype=np.float32)
        color_image = np.zeros((size * size, 3), dtype=np.uint8)
        range_image[pixel[first]] = point_range[first]
        color_image[pixel[first]] = point_color[first]
        range_image = range_image.reshape(size, size)
        color_image = color_image.reshape(size, size, 3)
        _fill_holes(color_image, range_image, fill_passes)
        crops.append(Crop(station.name, name, station.centre.copy(), rotation, focal, size, color_image, range_image))
    return crops


def lift(crop: Crop, pixels: Floats) -> tuple[Floats, NDArray[np.bool_]]:
    """BLK-frame 3D points for keypoints in a crop, and which of them can be trusted."""
    n = len(pixels)
    points = np.full((n, 3), np.nan)
    if n == 0:
        return points, np.zeros(0, dtype=bool)
    size = crop.size
    w = EDGE_WINDOW
    col = np.floor(pixels[:, 0]).astype(np.int64)
    row = np.floor(pixels[:, 1]).astype(np.int64)
    valid = (col >= w) & (col < size - w) & (row >= w) & (row < size - w)
    col_c, row_c = np.where(valid, col, w), np.where(valid, row, w)

    offsets = np.arange(-w, w + 1)
    window = crop.range[row_c[:, None, None] + offsets[None, :, None], col_c[:, None, None] + offsets[None, None, :]]
    window = window.reshape(n, -1).astype(np.float64)
    centre_range = crop.range[row_c, col_c].astype(np.float64)
    finite = np.isfinite(window)
    valid &= np.isfinite(centre_range)
    valid &= finite.mean(axis=1) >= MIN_VALID_FRACTION
    spread = np.nanmax(np.where(finite, window, np.nan), axis=1, initial=-np.inf) - np.nanmin(
        np.where(finite, window, np.nan), axis=1, initial=np.inf
    )
    with np.errstate(invalid="ignore", divide="ignore"):
        valid &= spread <= EDGE_RELATIVE * centre_range

    # surface normal from the range image's neighbours, against the viewing ray
    def back_project(r: NDArray[np.int64], c: NDArray[np.int64]) -> Floats:
        rays = crop.rays(np.column_stack([c + 0.5, r + 0.5]).astype(np.float64))
        return crop.centre + crop.range[r, c].astype(np.float64)[:, None] * rays

    dx = back_project(row_c, col_c + 1) - back_project(row_c, col_c - 1)
    dy = back_project(row_c + 1, col_c) - back_project(row_c - 1, col_c)
    normal = np.cross(dx, dy)
    normal_length = np.linalg.norm(normal, axis=1)
    rays = crop.rays(pixels)
    with np.errstate(invalid="ignore", divide="ignore"):
        cos_incidence = np.abs((normal * rays).sum(1)) / normal_length
    valid &= np.nan_to_num(cos_incidence, nan=0.0) >= np.cos(np.radians(MAX_INCIDENCE_DEG))

    # Range at the keypoint itself, interpolated between the four pixel centres around it: on a
    # slanted surface the nearest pixel's range belongs to a slightly different ray, a bias the
    # split-half check cannot see. The window around it has already passed the edge test, so the
    # four are on one smooth surface.
    fu = pixels[:, 0] - 0.5
    fv = pixels[:, 1] - 0.5
    c0 = np.clip(np.floor(fu).astype(np.int64), 0, size - 2)
    r0 = np.clip(np.floor(fv).astype(np.int64), 0, size - 2)
    au = np.clip(fu - c0, 0.0, 1.0)
    av = np.clip(fv - r0, 0.0, 1.0)
    rng = crop.range.astype(np.float64)
    interpolated = (
        rng[r0, c0] * (1 - au) * (1 - av)
        + rng[r0, c0 + 1] * au * (1 - av)
        + rng[r0 + 1, c0] * (1 - au) * av
        + rng[r0 + 1, c0 + 1] * au * av
    )
    valid &= np.isfinite(interpolated)
    points[valid] = crop.centre + interpolated[valid, None] * rays[valid]
    return points, valid


def save_crops(directory: Path, station: str, crops: list[Crop]) -> Path:
    path = directory / f"{station}{CROPS_SUFFIX}"
    np.savez_compressed(
        path,
        names=np.asarray([c.name for c in crops]),
        centre=crops[0].centre,
        rotations=np.stack([c.rotation for c in crops]),
        focal=np.asarray(crops[0].focal),
        colors=np.stack([c.color for c in crops]),
        ranges=np.stack([c.range for c in crops]),
    )
    return path


def load_crops(directory: Path) -> list[Crop]:
    paths = sorted(directory.glob(f"*{CROPS_SUFFIX}"))
    if not paths:
        raise FileNotFoundError(f"no {CROPS_SUFFIX} files in {directory}; run render-crops first")
    crops: list[Crop] = []
    for path in paths:
        station = path.name.removesuffix(CROPS_SUFFIX)
        with np.load(path) as data:
            colors, ranges = data["colors"], data["ranges"]
            for k, name in enumerate(data["names"]):
                crops.append(
                    Crop(
                        station,
                        str(name),
                        data["centre"].astype(np.float64),
                        data["rotations"][k].astype(np.float64),
                        float(data["focal"]),
                        int(colors.shape[1]),
                        colors[k],
                        ranges[k],
                    )
                )
    return crops


def contact_sheet(crops: list[Crop], path: Path, tile: int = 256) -> None:
    """Every crop's colour above its range, so a bad import or layout shows at a glance."""
    columns = min(len(crops), 8)
    rows = (len(crops) + columns - 1) // columns
    sheet = Image.new("RGB", (columns * tile, rows * 2 * tile))
    for k, crop in enumerate(crops):
        x, y = (k % columns) * tile, (k // columns) * 2 * tile
        sheet.paste(Image.fromarray(crop.color).resize((tile, tile)), (x, y))
        finite = np.isfinite(crop.range)
        depth = np.zeros(crop.range.shape, dtype=np.uint8)
        if finite.any():
            near, far = np.percentile(crop.range[finite], [2, 98])
            depth[finite] = (255 * (1 - np.clip((crop.range[finite] - near) / max(far - near, 1e-6), 0, 1))).astype(
                np.uint8
            )
        sheet.paste(Image.fromarray(depth).convert("RGB").resize((tile, tile)), (x, y + tile))
    sheet.save(path)


def write_crop_index(directory: Path, crops: list[Crop]) -> None:
    index = [
        {
            "station": c.station,
            "name": c.name,
            "valid_fraction": float(np.isfinite(c.range).mean()),
            "range_median_m": float(np.nanmedian(c.range)) if np.isfinite(c.range).any() else None,
        }
        for c in crops
    ]
    (directory / "crops.json").write_text(json.dumps(index, indent=2))
