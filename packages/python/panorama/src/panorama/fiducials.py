"""Metric scale from AprilTags of known size, seen in a spherical capture's frames.

A spherical map comes out of SfM in arbitrary units. `imu_scale` sets them from the camera's IMU,
which has agreed with the Zed to 0.5% on one site and disagreed by 7% on another, and has nothing
independent to check it against. A printed tag of known size is that check: its edge is a ruler
lying in the scene, and a map that sees it says how many map units that ruler spans.

Tags go at the extremes of the site, so the scale is measured where SfM's drift has carried it
furthest from the start, and a disagreement between tags measures that drift directly.

Detection. AprilTag detectors assume straight edges, which an equirectangular frame bends, so each
sphere is cut into rectilinear (pinhole) views along the dodecahedron's twelve axes, 90 degrees
wide: the dodecahedron covers the sphere at 75 degrees, so every direction lands well inside some
view, and a tag cut by one view's edge is whole in a neighbour's. The views are sized so their
centre resolves the sphere's own pixels. A tag seen in several views of one frame keeps the
sighting nearest a view's centre, where the pinhole magnifies least. Each corner becomes a unit
ray in the rig frame (the reference view's camera frame, as the reconstructor models the sphere),
so a sighting depends on no camera model beyond the sphere itself.

Fit. With the map's frame poses held fixed, each tag is fitted as a rigid square: its pose in the
map and its size in map units, by least squares on the corners' rays (residuals in pixels of the
view that saw them, soft-L1 against the odd bad corner). Its known size in metres then gives
metres per map unit at that tag. One frame cannot separate a tag's size from its distance -- a
tag twice as big and twice as far looks the same -- so the scale rests on parallax between frames:
a tag seen from fewer than MIN_SIGHTINGS frames, or across less than MIN_PARALLAX_DEG, is not
fitted.

Precision. One tag's edge is short against the walk, so a few millimetres of corner error is
already a percent. Many sightings average that down; a measured distance between two tags (taped
or laser-ranged, tens of metres apart) does far better, and `combine` takes those too.

Sampling. An importer keeps one sphere every second or so, which leaves a brisk pass two or three
sightings of a tag. `dense_frame_indices` turns the frames a tag was found in at that rate into
the extra frames worth adding around them, so the tag is seen from many closely spaced places;
those frames are measured on the full-resolution sphere and stored in the capture
(`sightings_record`) in the sphere's own axes, which `reframe` turns into any layout's rig frame.

Consistency. A tag is one square in one place. When a large share of its sightings cannot be
explained by a single square -- one ID printed twice, or a false detection -- it is not fitted.
Corners. OpenCV's corner refinements are biased when what matters is a tag's size, by up to 2%
of a small tag's edge (see _refine_edges), so the corners here are the intersections of lines
fitted to each edge's sub-pixel profile: on supersampled, blurred, noisy renders the edge comes
out within 0.03% on average, 0.1 px RMS per corner. The least-squares standard error then matches
the error made (RMS of error over claimed 0.9-1.2 over 75 random walks); SIGMA_INFLATION leaves a
margin for what renders do not model (print flatness, rolling shutter, stitch seams). The tag's
measured size carries its own error, `size_sigma_m`, which no number of sightings averages away
and which is added to each tag's.

Size convention: `size_m` is the edge of the tag's outer black square, the corners OpenCV's
detector returns -- not the white margin printed around it. It is measured on the printed board,
not taken from the file it was printed from: printers scale.

Detection needs OpenCV (the package's `video` extra); fitting needs scipy (the `imu` extra).
"""

from __future__ import annotations

import dataclasses
import math
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233

from .projection import DODECAHEDRON, View, ViewMap, focal_length, pano_from_cam, view_map

TAG_FAMILY = "tag36h11"
# Where an importer stores a capture's full-resolution sightings, beside each rig's frames.csv.
SIGHTINGS_MEMBER = "tag_sightings.json"
DETECTION_FOV_DEG = 90.0
# A detection whose corners come nearer a view's edge than this is left to a neighbouring view,
# which sees the tag whole and less magnified.
EDGE_MARGIN_PX = 8
# Detections smaller than this are too coarse to measure a size from: 0.5 px of corner error is
# already 2.5% of a 20 px edge.
MIN_SIDE_PX = 20.0
# Edge refinement (see _refine_edges): samples per side, kept clear of the corners by this share of
# the side at each end, each searched across the edge for the black-to-white crossing.
EDGE_SAMPLES = 24
EDGE_END_MARGIN = 0.12
# How far either side of an edge to look, as a share of the side: inside, the tag's black border is
# one cell of its eight, so the search must stay well within it.
EDGE_REACH = 0.09
EDGE_STEP_PX = 0.25
EDGE_ITERATIONS = 2
# An edge whose two sides differ by less than this (grey levels) is not a printed border.
MIN_EDGE_CONTRAST = 30.0

MIN_SIGHTINGS = 3
# Widest angle between two sightings' rays to the tag's centre. Below it the tag's distance, and
# so its size in map units, rests on its apparent size alone.
MIN_PARALLAX_DEG = 5.0
ROBUST_SCALE_PX = 1.0
OUTLIER_PX = 3.0
# A sighting whose corners sit further than OUTLIER_PX from the fitted square (median over its
# four) is dropped and the tag refitted; more than this share dropped, and the tag is refused.
MAX_INCONSISTENT_FRACTION = 0.25
# Raw least-squares standard errors are multiplied by this (see the module notes); revisit once
# real tagged captures have been checked against a taped length.
SIGMA_INFLATION = 1.2
# How well a printed tag's edge is measured by hand with a steel rule, when the caller says nothing.
DEFAULT_SIZE_SIGMA_M = 0.0005

# combine's acceptance, as for imu_scale: the scale known to 1%, the tags agreeing (p >= 0.01).
MAX_SCALE_SIGMA = 0.01
MIN_DRIFT_P_VALUE = 0.01
# The tape's own error on a measured inter-tag distance, when the caller gives none.
DEFAULT_DISTANCE_SIGMA_M = 0.01

# Tag corners in the tag's frame, per metre of edge, in the order OpenCV returns them: clockwise
# from the top-left as the tag is read (x right, y down, z into the tag).
UNIT_SQUARE = 0.5 * np.array([[-1.0, -1.0, 0.0], [1.0, -1.0, 0.0], [1.0, 1.0, 0.0], [-1.0, 1.0, 0.0]])


@dataclass(frozen=True)
class TagSighting:
    """One tag, seen in one frame: its four corners as unit rays in the rig frame.

    For a sphere stored in a capture the frame is the sphere's own axes until `reframe` moves it
    into a layout's rig frame; for a pinhole camera it is that camera's own frame.
    """

    frame_id: int
    tag_id: int
    bearings: NDArray[np.float64]  # (4, 3), OpenCV's corner order
    view: str
    pixel_rad: float  # radians per pixel at the view's centre, to report residuals in pixels
    side_px: float  # mean edge length in the view, in pixels


@dataclass(frozen=True)
class TagFit:
    tag_id: int
    metres_per_unit: float
    log_sigma: float  # standard error of ln(metres_per_unit), i.e. relative, size measurement included
    centre: NDArray[np.float64]  # in map units
    centre_covariance: NDArray[np.float64]  # (3, 3), map units^2
    normal: NDArray[np.float64]  # unit, pointing out of the printed face
    rotation: NDArray[np.float64]  # (3, 3) world_from_tag, corners as in UNIT_SQUARE
    sightings: int
    frames: int
    parallax_deg: float
    rms_px: float
    outliers: int
    size_m: float

    def record(self) -> dict[str, Any]:
        return {
            "tag_id": self.tag_id,
            "metres_per_unit": self.metres_per_unit,
            "relative_sigma": self.log_sigma,
            "size_m": self.size_m,
            "centre": self.centre.tolist(),
            "normal": self.normal.tolist(),
            "sightings": self.sightings,
            "frames": self.frames,
            "parallax_deg": self.parallax_deg,
            "rms_px": self.rms_px,
            "outliers": self.outliers,
        }


# --- detection ------------------------------------------------------------------------------------


def detection_size(pano_width: int, fov_deg: float = DETECTION_FOV_DEG) -> int:
    """Pixels across a rectilinear view whose centre resolves the sphere's own pixels."""
    sphere_px_per_rad = pano_width / (2 * math.pi)
    return round(2 * sphere_px_per_rad * math.tan(math.radians(fov_deg) / 2))


def detection_maps(pano_width: int, pano_height: int, fov_deg: float = DETECTION_FOV_DEG) -> list[ViewMap]:
    """Rectilinear views along the dodecahedron's axes, for finding tags in a sphere this size."""
    size = detection_size(pano_width, fov_deg)
    return [view_map(pano_width, pano_height, view, size, fov_deg, "rectilinear") for view in DODECAHEDRON]


class _MarkerFinder:
    """OpenCV's tag36h11 detector, returning each tag's corners and edge in one rectilinear image."""

    def __init__(self) -> None:
        import cv2

        self.cv2 = cv2
        parameters = cv2.aruco.DetectorParameters()
        parameters.cornerRefinementMethod = cv2.aruco.CORNER_REFINE_NONE  # see _refine_edges
        self._detector = cv2.aruco.ArucoDetector(
            cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_APRILTAG_36h11), parameters
        )

    def grey(self, frame: NDArray[np.uint8]) -> NDArray[np.uint8]:
        if frame.ndim == 2:
            return frame
        return np.asarray(self.cv2.cvtColor(frame, self.cv2.COLOR_RGB2GRAY), dtype=np.uint8)

    def find(self, image: NDArray[np.uint8], width: int, height: int) -> list[tuple[int, NDArray[np.float64], float]]:
        """(tag id, corner pixels (4, 2), mean edge in pixels) for each whole, large-enough tag."""
        corners, ids, _ = self._detector.detectMarkers(image)
        if len(corners) == 0:  # ids is None then, whatever the stubs say
            return []
        found: list[tuple[int, NDArray[np.float64], float]] = []
        for tag_corners, tag_id in zip(corners, np.asarray(ids).ravel(), strict=True):
            refined = _refine_edges(self.cv2, image, np.asarray(tag_corners, dtype=np.float64).reshape(4, 2))
            if refined is None:
                continue
            pixels = refined
            if (
                pixels[:, 0].min() < EDGE_MARGIN_PX
                or pixels[:, 1].min() < EDGE_MARGIN_PX
                or pixels[:, 0].max() > width - 1 - EDGE_MARGIN_PX
                or pixels[:, 1].max() > height - 1 - EDGE_MARGIN_PX
            ):
                continue
            side = float(np.linalg.norm(pixels - np.roll(pixels, -1, axis=0), axis=1).mean())
            if side >= MIN_SIDE_PX:
                found.append((int(tag_id), pixels, side))
        return found


def _refine_edges(cv2: Any, image: NDArray[np.uint8], corners: NDArray[np.float64]) -> NDArray[np.float64] | None:
    """Corners as the intersections of the four edges, each a line fitted through sub-pixel edge points.

    OpenCV's corner refinements are biased for measuring a tag's size: its sub-pixel search is made
    for the X corners of a chessboard, not the L corner of a filled square, and on exact renders
    erred by -1.4% to +0.7% of the edge with distance and blur; its AprilTag refinement read edges
    0.7% long throughout. Here, along each side, the profile across the edge is sampled and the
    point where it crosses halfway between the black border and the white margin is taken as the
    edge, which a symmetric blur does not move; a line through those points, and the corners
    where adjacent lines meet. None when an edge has no clear black-to-white step.
    """
    grey = image.astype(np.float32)
    current = corners.copy()
    for _ in range(EDGE_ITERATIONS):
        centre = current.mean(axis=0)
        side = float(np.linalg.norm(current - np.roll(current, -1, axis=0), axis=1).mean())
        reach = max(1.5, EDGE_REACH * side)
        offsets = np.arange(-reach, reach + 1e-9, EDGE_STEP_PX)
        lines: list[tuple[NDArray[np.float64], NDArray[np.float64]]] = []
        for k in range(4):
            start, end = current[k], current[(k + 1) % 4]
            along = end - start
            length = float(np.linalg.norm(along))
            direction = along / length
            normal = np.array([-direction[1], direction[0]])
            if normal @ (start - centre) < 0:  # outwards, from the black border to the white margin
                normal = -normal
            share = np.linspace(EDGE_END_MARGIN, 1 - EDGE_END_MARGIN, EDGE_SAMPLES)
            bases = start + share[:, None] * along
            points = bases[:, None, :] + offsets[None, :, None] * normal  # (samples, offsets, 2)
            profile = np.asarray(
                cv2.remap(
                    grey,
                    points[..., 0].astype(np.float32),
                    points[..., 1].astype(np.float32),
                    cv2.INTER_LINEAR,
                    borderMode=cv2.BORDER_REPLICATE,
                ),
                dtype=np.float64,
            )
            quarter = max(1, len(offsets) // 4)
            dark, light = profile[:, :quarter].mean(axis=1), profile[:, -quarter:].mean(axis=1)
            edge_points: list[NDArray[np.float64]] = []
            for row, low, high, base in zip(profile, dark, light, bases, strict=True):
                if high - low < MIN_EDGE_CONTRAST:
                    continue
                above = np.nonzero(row >= (low + high) / 2)[0]
                if len(above) == 0 or above[0] == 0:
                    continue
                i = int(above[0])  # first sample past halfway, walking out of the border
                fraction = ((low + high) / 2 - row[i - 1]) / (row[i] - row[i - 1])
                edge_points.append(base + (offsets[i - 1] + fraction * EDGE_STEP_PX) * normal)
            if len(edge_points) < EDGE_SAMPLES // 2:
                return None
            pts = np.stack(edge_points)
            mean = pts.mean(axis=0)
            _, _, vt = np.linalg.svd(pts - mean)
            lines.append((mean, vt[0]))
        refined = np.empty_like(current)
        for k in range(4):
            (p, u), (q, v) = lines[(k - 1) % 4], lines[k]  # corner k joins side k-1 and side k
            matrix = np.column_stack([u, -v])
            if abs(np.linalg.det(matrix)) < 1e-6:
                return None
            t = np.linalg.solve(matrix, q - p)
            refined[k] = p + t[0] * u
        if np.abs(refined - current).max() > 0.25 * side:  # wandered off the tag
            return None
        current = refined
    return current


class TagDetector:
    """Finds tags in equirectangular frames of one size.

    Bearings come out in the rig frame of `reference` (the view a reconstruction models the sphere
    through), or in the sphere's own axes when `reference` is None, for storing in a capture before
    any layout is chosen.
    """

    def __init__(
        self,
        pano_width: int,
        pano_height: int,
        reference: View | None = DODECAHEDRON[0],
        fov_deg: float = DETECTION_FOV_DEG,
    ) -> None:
        self._finder = _MarkerFinder()
        self.pano_width = pano_width
        self.maps = detection_maps(pano_width, pano_height, fov_deg)
        self.size = self.maps[0].size
        self.focal = focal_length(self.size, fov_deg, "rectilinear")
        self.centre = (self.size - 1) / 2
        out_from_pano = np.eye(3) if reference is None else pano_from_cam(reference).T
        self.out_from_cam = {m.view.name: out_from_pano @ pano_from_cam(m.view) for m in self.maps}

    def detect(self, frame: NDArray[np.uint8], frame_id: int) -> list[TagSighting]:
        """Every tag in one frame (H x W x 3 RGB, or H x W grey), once each."""
        cv2 = self._finder.cv2
        grey = self._finder.grey(frame)
        best: dict[int, tuple[float, TagSighting]] = {}
        for tables in self.maps:
            view = np.asarray(
                cv2.remap(grey, tables.map_x, tables.map_y, cv2.INTER_LINEAR, borderMode=cv2.BORDER_WRAP),
                dtype=np.uint8,
            )
            for tag_id, pixels, side in self._finder.find(view, self.size, self.size):
                off_axis = float(np.linalg.norm(pixels.mean(axis=0) - self.centre))
                rays = np.column_stack([(pixels - self.centre) / self.focal, np.ones(4)])
                rays /= np.linalg.norm(rays, axis=1, keepdims=True)
                sighting = TagSighting(
                    frame_id=frame_id,
                    tag_id=tag_id,
                    bearings=rays @ self.out_from_cam[tables.view.name].T,
                    view=tables.view.name,
                    pixel_rad=1.0 / self.focal,
                    side_px=side,
                )
                if tag_id not in best or off_axis < best[tag_id][0]:
                    best[tag_id] = (off_axis, sighting)
        return [sighting for _, sighting in best.values()]


class PinholeTagDetector:
    """Finds tags in an undistorted pinhole camera's images (a Zed's rectified left camera, say).

    Bearings come out in that camera's frame, which is the rig frame when it is the rig's reference
    camera; sightings from the rig's other cameras would need their offset, so are not supported.
    """

    def __init__(self, width: int, height: int, fx: float, fy: float, cx: float, cy: float) -> None:
        self._finder = _MarkerFinder()
        self.width, self.height = width, height
        self.focal = np.array([fx, fy])
        self.principal = np.array([cx, cy])

    def detect(self, frame: NDArray[np.uint8], frame_id: int) -> list[TagSighting]:
        grey = self._finder.grey(frame)
        sightings: list[TagSighting] = []
        for tag_id, pixels, side in self._finder.find(grey, self.width, self.height):
            rays = np.column_stack([(pixels - self.principal) / self.focal, np.ones(4)])
            rays /= np.linalg.norm(rays, axis=1, keepdims=True)
            pixel_rad = float(1.0 / self.focal.mean())
            sightings.append(TagSighting(frame_id, tag_id, rays, "pinhole", pixel_rad, side))
        return sightings


def reframe(sightings: Iterable[TagSighting], reference: View) -> list[TagSighting]:
    """Sightings stored in a sphere's own axes, moved into the rig frame of `reference`."""
    rig_from_pano = pano_from_cam(reference).T
    return [
        TagSighting(s.frame_id, s.tag_id, s.bearings @ rig_from_pano.T, s.view, s.pixel_rad, s.side_px)
        for s in sightings
    ]


def sightings_record(sightings: Iterable[TagSighting]) -> list[dict[str, Any]]:
    return [
        {
            "frame_id": s.frame_id,
            "tag_id": s.tag_id,
            "bearings": s.bearings.round(9).tolist(),
            "view": s.view,
            "pixel_rad": s.pixel_rad,
            "side_px": round(s.side_px, 3),
        }
        for s in sightings
    ]


def sightings_from_record(record: Iterable[Mapping[str, Any]]) -> list[TagSighting]:
    return [
        TagSighting(
            int(r["frame_id"]),
            int(r["tag_id"]),
            np.asarray(r["bearings"], dtype=np.float64).reshape(4, 3),
            str(r["view"]),
            float(r["pixel_rad"]),
            float(r["side_px"]),
        )
        for r in record
    ]


# --- sampling -------------------------------------------------------------------------------------


def dense_frame_indices(hit_indices: Iterable[int], base_stride: int, dense_stride: int, frame_count: int) -> list[int]:
    """Video frames to add around the frames a tag was found in, at `dense_stride`.

    `hit_indices` are frames sampled every `base_stride` in which a tag was seen. Each gets the
    frames from the previous sampled frame to the next, every `dense_stride`: the tag may already
    be in view, too small or too oblique to be found, on either side. Frames the base sampling
    already holds are left out.
    """
    if dense_stride >= base_stride:
        return []
    wanted: set[int] = set()
    for hit in hit_indices:
        start, stop = max(0, hit - base_stride), min(frame_count - 1, hit + base_stride)
        wanted.update(range(start - start % dense_stride, stop + 1, dense_stride))
    return sorted(index for index in wanted if 0 <= index < frame_count and index % base_stride)


# --- fit ------------------------------------------------------------------------------------------


Pose = tuple[NDArray[np.float64], NDArray[np.float64]]  # world_from_rig rotation (3, 3), rig centre (3,)


def _triangulate(origins: NDArray[np.float64], directions: NDArray[np.float64]) -> NDArray[np.float64]:
    """The point nearest a bundle of rays, in least squares."""
    projectors = np.eye(3) - directions[:, :, None] * directions[:, None, :]
    normal_matrix: NDArray[np.float64] = projectors.sum(axis=0)
    right_hand: NDArray[np.float64] = np.einsum("nij,nj->i", projectors, origins)
    return np.asarray(np.linalg.solve(normal_matrix, right_hand), dtype=np.float64)


def _tangent_bases(bearings: NDArray[np.float64]) -> NDArray[np.float64]:
    """Two unit vectors perpendicular to each bearing: (n, 2, 3)."""
    helper = np.where(np.abs(bearings[:, [0]]) < 0.9, np.array([[1.0, 0.0, 0.0]]), np.array([[0.0, 1.0, 0.0]]))
    first = np.cross(bearings, helper)
    first /= np.linalg.norm(first, axis=1, keepdims=True)
    return np.stack([first, np.cross(bearings, first)], axis=1).astype(np.float64)


def _umeyama(source: NDArray[np.float64], target: NDArray[np.float64]) -> tuple[float, NDArray[np.float64]]:
    """Scale and rotation of the similarity taking `source` onto `target` (both (n, 3))."""
    source_centred = source - source.mean(axis=0)
    target_centred = target - target.mean(axis=0)
    u, singular, vt = np.linalg.svd(target_centred.T @ source_centred)
    signs = np.diag([1.0, 1.0, np.sign(np.linalg.det(u @ vt))])
    rotation = u @ signs @ vt
    scale = float((singular * np.diag(signs)).sum() / (source_centred**2).sum())
    return scale, rotation


def fit_tag(
    sightings: Sequence[TagSighting],
    poses: Mapping[int, Pose],
    size_m: float,
    size_sigma_m: float = DEFAULT_SIZE_SIGMA_M,
) -> TagFit | str:
    """One tag's pose and size in the map, from its sightings in registered frames.

    When the sightings cannot fix its size (too few frames, too little parallax) or do not agree
    on one square, the reason instead.
    """
    fit = _consistent_fit([s for s in sightings if s.frame_id in poses], poses, size_m)
    if isinstance(fit, str):
        return fit
    return dataclasses.replace(fit, log_sigma=math.hypot(fit.log_sigma, size_sigma_m / size_m))


def _consistent_fit(seen: Sequence[TagSighting], poses: Mapping[int, Pose], size_m: float) -> TagFit | str:
    """The fit, refitted once without the sightings one square does not explain."""
    first = _fit_square(seen, poses, size_m)
    if isinstance(first, str):
        return first
    fit, sighting_error = first
    consistent = [s for s, error in zip(seen, sighting_error, strict=True) if error < OUTLIER_PX]
    dropped = len(seen) - len(consistent)
    if dropped == 0:
        return fit
    if dropped > MAX_INCONSISTENT_FRACTION * len(seen):
        return (
            f"{dropped} of {len(seen)} sightings do not fit one square: the ID may be printed twice, "
            "or some detections are false"
        )
    second = _fit_square(consistent, poses, size_m)
    if isinstance(second, str):
        return second
    refit, _ = second
    return dataclasses.replace(refit, outliers=refit.outliers + 4 * dropped)


def _fit_square(
    seen: Sequence[TagSighting], poses: Mapping[int, Pose], size_m: float
) -> tuple[TagFit, NDArray[np.float64]] | str:
    """The fit, and each sighting's median corner error in pixels; or why there is none."""
    from scipy.optimize import least_squares
    from scipy.spatial.transform import Rotation

    frames = len({s.frame_id for s in seen})
    if frames < MIN_SIGHTINGS:
        return f"seen in {frames} registered frames; needs {MIN_SIGHTINGS}"
    world_from_rig = np.stack([poses[s.frame_id][0] for s in seen])
    origins = np.stack([poses[s.frame_id][1] for s in seen])
    bearings_world = np.einsum("nij,nkj->nki", world_from_rig, np.stack([s.bearings for s in seen]))  # (n, 4, 3)

    centre_rays = bearings_world.mean(axis=1)
    centre_rays /= np.linalg.norm(centre_rays, axis=1, keepdims=True)
    too_little = f"seen across too little parallax; needs {MIN_PARALLAX_DEG:g} degrees"
    try:
        centre = _triangulate(origins, centre_rays)
    except np.linalg.LinAlgError:  # every ray parallel: one viewpoint, or none apart
        return too_little
    to_centre = centre - origins
    distances = np.linalg.norm(to_centre, axis=1, keepdims=True)
    if not np.all(distances > 0):
        return too_little
    to_centre /= distances
    parallax = float(np.degrees(np.arccos(np.clip((to_centre @ to_centre.T).min(), -1.0, 1.0))))
    if parallax < MIN_PARALLAX_DEG:
        return f"seen across {parallax:.1f} degrees of parallax; needs {MIN_PARALLAX_DEG:g}"
    if np.any(np.einsum("ni,ni->n", to_centre, centre_rays) < 0):
        return "its sightings do not meet in front of the cameras"

    # Start from each corner triangulated on its own, with a square fitted through the four.
    corners = np.stack([_triangulate(origins, bearings_world[:, k]) for k in range(4)])
    units_per_metre, rotation = _umeyama(UNIT_SQUARE * size_m, corners)
    if not units_per_metre > 0:
        return "its corners do not triangulate to a square"
    x0 = np.concatenate([
        Rotation.from_matrix(rotation).as_rotvec(),
        corners.mean(axis=0),
        [-math.log(units_per_metre)],
    ])

    rig_from_world = world_from_rig.transpose(0, 2, 1)
    observed = np.stack([s.bearings for s in seen]).reshape(-1, 3)
    bases = _tangent_bases(observed)
    pixel_rad = np.repeat([s.pixel_rad for s in seen], 4)
    corner_index = np.tile(np.arange(4), len(seen))
    frame_index = np.repeat(np.arange(len(seen)), 4)

    def residuals(x: NDArray[np.float64]) -> NDArray[np.float64]:
        square = Rotation.from_rotvec(x[:3]).as_matrix() @ (UNIT_SQUARE * size_m).T * math.exp(-x[6])
        corner_world = square.T[corner_index] + x[3:6]
        predicted = np.einsum("nij,nj->ni", rig_from_world[frame_index], corner_world - origins[frame_index])
        predicted /= np.linalg.norm(predicted, axis=1, keepdims=True)
        along = np.einsum("ni,ni->n", predicted, observed)
        tangent = np.einsum("nki,ni->nk", bases, predicted) / np.maximum(along, 1e-6)[:, None]
        return (tangent / pixel_rad[:, None]).ravel()

    solution = least_squares(residuals, x0, loss="soft_l1", f_scale=ROBUST_SCALE_PX, x_scale="jac")
    final = residuals(solution.x).reshape(-1, 2)
    per_corner = np.linalg.norm(final, axis=1)
    inliers = per_corner < OUTLIER_PX
    # Covariance from the robust loss's Gauss-Newton Hessian (scipy's `jac` is already reweighted),
    # scaled by the inliers' own scatter rather than an assumed corner noise.
    jacobian = np.asarray(solution.jac, dtype=np.float64)
    variance = float((final[inliers] ** 2).sum() / max(2 * int(inliers.sum()) - 7, 1)) if inliers.any() else 1.0
    try:
        covariance = np.asarray(np.linalg.inv(jacobian.T @ jacobian) * max(variance, 1e-12), dtype=np.float64)
    except np.linalg.LinAlgError:
        return "its fit is degenerate"
    covariance *= SIGMA_INFLATION**2

    rotation = Rotation.from_rotvec(solution.x[:3]).as_matrix()
    normal = -rotation[:, 2]  # z points into the tag, so its printed face looks along -z
    mean_ray = to_centre.mean(axis=0)
    if normal @ mean_ray > 0:  # face towards the cameras that read it
        normal = -normal
    sighting_error = np.median(per_corner.reshape(-1, 4), axis=1)
    fit = TagFit(
        tag_id=seen[0].tag_id,
        metres_per_unit=math.exp(float(solution.x[6])),
        log_sigma=float(math.sqrt(max(covariance[6, 6], 0.0))),
        centre=solution.x[3:6].copy(),
        centre_covariance=covariance[3:6, 3:6].copy(),
        normal=normal,
        rotation=rotation,
        sightings=len(seen),
        frames=len({s.frame_id for s in seen}),
        parallax_deg=parallax,
        rms_px=float(np.sqrt((per_corner[inliers] ** 2).mean())) if inliers.any() else float("inf"),
        outliers=int((~inliers).sum()),
        size_m=size_m,
    )
    return fit, np.asarray(sighting_error, dtype=np.float64)


def fit_tags(
    sightings: Iterable[TagSighting],
    poses: Mapping[int, Pose],
    size_m: float | Mapping[int, float],
    default_size_m: float | None = None,
    size_sigma_m: float = DEFAULT_SIZE_SIGMA_M,
) -> tuple[list[TagFit], dict[int, str]]:
    """Every tag's fit, and why each tag that was seen could not be fitted.

    `size_m` is one size for every tag, or each tag's own measured size by ID, with
    `default_size_m` for the IDs it does not name.
    """
    by_tag: dict[int, list[TagSighting]] = defaultdict(list)
    for sighting in sightings:
        by_tag[sighting.tag_id].append(sighting)
    fits: list[TagFit] = []
    unfitted: dict[int, str] = {}
    for tag_id, tag_sightings in sorted(by_tag.items()):
        size = size_m if isinstance(size_m, float | int) else size_m.get(tag_id, default_size_m)
        if size is None:
            unfitted[tag_id] = "no size given for this tag id"
            continue
        fit = fit_tag(tag_sightings, poses, float(size), size_sigma_m)
        if isinstance(fit, str):
            unfitted[tag_id] = fit
        else:
            fits.append(fit)
    return fits, unfitted


# --- combination ----------------------------------------------------------------------------------


@dataclass(frozen=True)
class MeasuredDistance:
    """A distance measured on site between two tags' centres."""

    tag_a: int
    tag_b: int
    metres: float
    sigma_m: float = DEFAULT_DISTANCE_SIGMA_M


def combine(fits: Sequence[TagFit], distances: Sequence[MeasuredDistance] = ()) -> dict[str, Any]:
    """The map's scale from every tag and measured distance, and whether they agree.

    Each tag and each distance is one estimate of ln(metres per unit) with its own error; the
    scale is their weighted mean, and a chi-square test on their scatter says whether one scale
    explains them all. Tags at opposite ends of a site that disagree are the map's drift.
    """
    from scipy.stats import chi2

    estimates: list[dict[str, Any]] = [
        {"source": f"tag {fit.tag_id}", "log_scale": math.log(fit.metres_per_unit), "log_sigma": fit.log_sigma}
        for fit in fits
        if fit.log_sigma > 0
    ]
    by_id = {fit.tag_id: fit for fit in fits}
    for distance in distances:
        a, b = by_id.get(distance.tag_a), by_id.get(distance.tag_b)
        if a is None or b is None:
            continue
        span = b.centre - a.centre
        length = float(np.linalg.norm(span))
        direction = span / length
        length_sigma = math.sqrt(float(direction @ (a.centre_covariance + b.centre_covariance) @ direction))
        estimates.append({
            "source": f"distance {distance.tag_a}-{distance.tag_b}",
            "log_scale": math.log(distance.metres / length),
            "log_sigma": math.hypot(distance.sigma_m / distance.metres, length_sigma / length),
        })
    if not estimates:
        return {"scale": None, "estimates": [], "rejected_because": "no tag could be fitted"}

    values = np.array([e["log_scale"] for e in estimates])
    weights = 1.0 / np.array([e["log_sigma"] for e in estimates]) ** 2
    mean = float((weights * values).sum() / weights.sum())
    sigma = float(1.0 / math.sqrt(weights.sum()))
    statistic = float((weights * (values - mean) ** 2).sum())
    p_value = float(chi2.sf(statistic, len(values) - 1)) if len(values) > 1 else None
    for estimate in estimates:
        estimate["metres_per_unit"] = math.exp(estimate["log_scale"])
        estimate["relative_sigma"] = estimate.pop("log_sigma")
        del estimate["log_scale"]
    report: dict[str, Any] = {
        "scale": math.exp(mean),
        "relative_sigma": sigma,
        "spread": float(np.std(values)) if len(values) > 1 else 0.0,
        "chi2": statistic,
        "drift_p_value": p_value,
        "estimates": estimates,
    }
    report["rejected_because"] = rejection(report)
    return report


def rejection(report: Mapping[str, Any]) -> str | None:
    """Why a combined tag scale should not be applied, or None."""
    if report.get("scale") is None:
        return "no tag could be fitted"
    if report["relative_sigma"] > MAX_SCALE_SIGMA:
        return f"scale only known to {100 * report['relative_sigma']:.1f}%"
    if report["drift_p_value"] is not None and report["drift_p_value"] < MIN_DRIFT_P_VALUE:
        return f"tags disagree on the scale (p = {report['drift_p_value']:.3g}): the map drifts between them"
    return None
