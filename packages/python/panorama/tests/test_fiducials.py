"""Tag-based metric scale, against walks past tags whose size and the map's scale are known.

The world is in metres, OpenCV axes (y down). The map is the world shrunk by METRES_PER_UNIT, as
SfM would leave it in arbitrary units; frame poses are handed to the fit in map units.
"""

from __future__ import annotations

import math

import numpy as np
import pytest
from scipy.spatial.transform import Rotation

from panorama import fiducials
from panorama.projection import DODECAHEDRON, HEXRING, pano_from_cam

METRES_PER_UNIT = 2.5
TAG_SIZE_M = 0.30


def _tag_pose(centre: list[float], facing_yaw_deg: float) -> tuple[np.ndarray, np.ndarray]:
    """world_from_tag rotation of an upright tag whose printed face looks along `facing_yaw_deg`."""
    facing = Rotation.from_euler("y", facing_yaw_deg, degrees=True).apply([0.0, 0.0, 1.0])
    z_into_tag = -facing
    y_down = np.array([0.0, 1.0, 0.0])
    x_right = np.cross(y_down, z_into_tag)
    return np.column_stack([x_right, y_down, z_into_tag]), np.array(centre, dtype=float)


def _walk(n: int, start: list[float], end: list[float], yaw_deg: float = 20.0) -> list[tuple[np.ndarray, np.ndarray]]:
    """world_from_rig rotations and rig centres (metres) along a straight walk, slowly turning."""
    positions = np.linspace(start, end, n)
    return [(Rotation.from_euler("y", yaw_deg + 7.0 * k, degrees=True).as_matrix(), positions[k]) for k in range(n)]


def _bearings(world_from_rig: np.ndarray, centre: np.ndarray, points: np.ndarray) -> np.ndarray:
    rays = (points - centre) @ world_from_rig
    return rays / np.linalg.norm(rays, axis=1, keepdims=True)


def _corners(world_from_tag: np.ndarray, tag_centre: np.ndarray, size_m: float) -> np.ndarray:
    return tag_centre + (fiducials.UNIT_SQUARE * size_m) @ world_from_tag.T


def _map_poses(walk: list[tuple[np.ndarray, np.ndarray]]) -> dict[int, fiducials.Pose]:
    return {k: (rotation, centre / METRES_PER_UNIT) for k, (rotation, centre) in enumerate(walk)}


def _sightings(
    walk: list[tuple[np.ndarray, np.ndarray]], tag_id: int, corners: np.ndarray, noise_px: float, seed: int
) -> list[fiducials.TagSighting]:
    rng = np.random.default_rng(seed)
    pixel_rad = 1.0 / 1000.0
    sightings: list[fiducials.TagSighting] = []
    for frame_id, (rotation, centre) in enumerate(walk):
        bearings = _bearings(rotation, centre, corners)
        bearings += rng.normal(scale=noise_px * pixel_rad, size=bearings.shape)
        bearings /= np.linalg.norm(bearings, axis=1, keepdims=True)
        sightings.append(fiducials.TagSighting(frame_id, tag_id, bearings, "n000", pixel_rad, 60.0))
    return sightings


def test_a_tag_seen_along_a_walk_gives_the_maps_scale() -> None:
    walk = _walk(8, [-3.0, 0.0, 0.0], [3.0, 0.0, 0.5])
    rotation, centre = _tag_pose([0.0, -0.2, 4.0], 180.0)
    sightings = _sightings(walk, 7, _corners(rotation, centre, TAG_SIZE_M), noise_px=0.3, seed=1)

    fit = fiducials.fit_tag(sightings, _map_poses(walk), TAG_SIZE_M)

    assert not isinstance(fit, str)
    assert abs(fit.metres_per_unit / METRES_PER_UNIT - 1) < 0.01
    # The error it reports is the error it makes, give or take.
    assert abs(math.log(fit.metres_per_unit / METRES_PER_UNIT)) < 4 * fit.log_sigma
    assert np.allclose(fit.centre, centre / METRES_PER_UNIT, atol=0.01)
    assert fit.normal @ np.array([0.0, 0.0, -1.0]) > 0.99  # faces the walk
    assert fit.outliers == 0


def test_one_viewpoint_cannot_size_a_tag() -> None:
    walk = [_walk(1, [0.0, 0.0, 0.0], [0.0, 0.0, 0.0])[0]] * 4  # four frames, one place
    rotation, centre = _tag_pose([0.0, 0.0, 4.0], 180.0)
    sightings = _sightings(walk, 1, _corners(rotation, centre, TAG_SIZE_M), noise_px=0.3, seed=2)

    reason = fiducials.fit_tag(sightings, _map_poses(walk), TAG_SIZE_M)
    assert isinstance(reason, str)
    assert "parallax" in reason


def test_one_bad_sighting_is_dropped_and_the_tag_still_fits() -> None:
    walk = _walk(10, [-3.0, 0.0, 0.0], [3.0, 0.0, 0.5])
    rotation, centre = _tag_pose([0.0, -0.2, 4.0], 180.0)
    sightings = _sightings(walk, 7, _corners(rotation, centre, TAG_SIZE_M), noise_px=0.3, seed=7)
    # One frame's detection lands on something else, half a metre away.
    sightings[4] = _sightings(walk, 7, _corners(rotation, centre + [0.5, 0.0, 0.0], TAG_SIZE_M), 0.3, 8)[4]

    fit = fiducials.fit_tag(sightings, _map_poses(walk), TAG_SIZE_M)

    assert not isinstance(fit, str)
    assert fit.outliers == 4
    assert abs(fit.metres_per_unit / METRES_PER_UNIT - 1) < 0.01


def test_one_id_printed_twice_is_refused() -> None:
    walk = _walk(10, [-3.0, 0.0, 0.0], [3.0, 0.0, 0.5])
    here, there = _tag_pose([-1.0, -0.2, 4.0], 180.0), _tag_pose([2.0, -0.2, 4.5], 180.0)
    first = _sightings(walk[:5], 7, _corners(*here, TAG_SIZE_M), 0.3, 9)
    second = [
        fiducials.TagSighting(5 + s.frame_id, 7, s.bearings, s.view, s.pixel_rad, s.side_px)
        for s in _sightings(walk[5:], 7, _corners(*there, TAG_SIZE_M), 0.3, 10)
    ]

    reason = fiducials.fit_tag(first + second, _map_poses(walk), TAG_SIZE_M)

    assert isinstance(reason, str)
    assert "printed twice" in reason


def test_tags_of_different_measured_sizes() -> None:
    walk = _walk(8, [-3.0, 0.0, 0.0], [3.0, 0.0, 0.5])
    small, large = _tag_pose([-1.0, -0.2, 4.0], 180.0), _tag_pose([1.5, -0.2, 4.0], 180.0)
    sightings = _sightings(walk, 1, _corners(*small, 0.297), 0.3, 11) + _sightings(
        walk, 2, _corners(*large, 0.502), 0.3, 12
    )

    fits, unfitted = fiducials.fit_tags(sightings, _map_poses(walk), {1: 0.297, 2: 0.502})
    _, missing = fiducials.fit_tags(sightings, _map_poses(walk), {1: 0.297})

    assert not unfitted
    assert all(abs(fit.metres_per_unit / METRES_PER_UNIT - 1) < 0.01 for fit in fits)
    assert "no size" in missing[2]


def test_frames_are_added_around_the_frames_a_tag_was_seen_in() -> None:
    # Sampled every 30th frame; a tag seen in frames 300 and 330 of 1000.
    added = fiducials.dense_frame_indices([300, 330], base_stride=30, dense_stride=6, frame_count=1000)

    assert added[0] == 276 and added[-1] == 354  # from the sampled frame before to the one after
    assert all(index % 6 == 0 and index % 30 for index in added)
    assert fiducials.dense_frame_indices([0], 30, 6, 1000) == [6, 12, 18, 24]
    assert fiducials.dense_frame_indices([300], 5, 5, 1000) == []


def test_tags_at_either_end_of_a_drifting_map_disagree() -> None:
    walk_a = _walk(8, [-3.0, 0.0, 0.0], [3.0, 0.0, 0.0])
    walk_b = _walk(8, [37.0, 0.0, 0.0], [43.0, 0.0, 0.0])
    tag_a = _tag_pose([0.0, 0.0, 4.0], 180.0)
    tag_b = _tag_pose([40.0, 0.0, 4.0], 180.0)
    poses = _map_poses(walk_a)
    # SfM's scale has drifted 5% by the far end of the walk.
    poses.update({
        100 + k: (rotation, centre / (METRES_PER_UNIT * 1.05)) for k, (rotation, centre) in enumerate(walk_b)
    })
    sightings = _sightings(walk_a, 0, _corners(*tag_a, TAG_SIZE_M), 0.3, 3) + [
        fiducials.TagSighting(100 + s.frame_id, 1, s.bearings, s.view, s.pixel_rad, s.side_px)
        for s in _sightings(walk_b, 1, _corners(*tag_b, TAG_SIZE_M), 0.3, 4)
    ]

    fits, unfitted = fiducials.fit_tags(sightings, poses, TAG_SIZE_M)
    report = fiducials.combine(fits)

    assert not unfitted
    assert report["drift_p_value"] < fiducials.MIN_DRIFT_P_VALUE
    assert "disagree" in report["rejected_because"]


def test_a_measured_distance_between_tags_pins_the_scale() -> None:
    walk_a = _walk(8, [-3.0, 0.0, 0.0], [3.0, 0.0, 0.0])
    walk_b = _walk(8, [27.0, 0.0, 0.0], [33.0, 0.0, 0.0])
    tag_a = _tag_pose([0.0, 0.0, 4.0], 180.0)
    tag_b = _tag_pose([30.0, 0.0, 4.0], 180.0)
    poses = _map_poses(walk_a) | {100 + k: pose for k, pose in _map_poses(walk_b).items()}
    sightings = _sightings(walk_a, 0, _corners(*tag_a, TAG_SIZE_M), 1.0, 5) + [
        fiducials.TagSighting(100 + s.frame_id, 1, s.bearings, s.view, s.pixel_rad, s.side_px)
        for s in _sightings(walk_b, 1, _corners(*tag_b, TAG_SIZE_M), 1.0, 6)
    ]
    fits, _ = fiducials.fit_tags(sightings, poses, TAG_SIZE_M)

    tags_only = fiducials.combine(fits)
    with_tape = fiducials.combine(fits, [fiducials.MeasuredDistance(0, 1, 30.0, sigma_m=0.01)])

    # 1 cm over 30 m beats any one tag's 30 cm edge by far.
    assert with_tape["relative_sigma"] < tags_only["relative_sigma"] / 3
    assert abs(with_tape["scale"] / METRES_PER_UNIT - 1) < 0.002
    assert with_tape["rejected_because"] is None


# --- end to end, through rendered spheres and OpenCV's detector -----------------------------------


def _equirect(
    width: int,
    world_from_rig: np.ndarray,
    rig_centre: np.ndarray,
    world_from_tag: np.ndarray,
    tag_centre: np.ndarray,
    texture: np.ndarray,
    printed_m: float,
) -> np.ndarray:
    """An equirectangular frame of a grey world with one printed tag on a wall, by ray casting."""
    height = width // 2
    u, v = np.meshgrid(np.arange(width) + 0.5, np.arange(height) + 0.5)
    lon, lat = (u / width - 0.5) * 2 * np.pi, (0.5 - v / height) * np.pi
    pano = np.stack([np.cos(lat) * np.sin(lon), np.sin(lat), np.cos(lat) * np.cos(lon)], axis=-1)
    rig = pano @ pano_from_cam(DODECAHEDRON[0])  # rig = the reference view's camera frame
    world = rig @ world_from_rig.T
    normal = world_from_tag[:, 2]
    denominator = world @ normal
    with np.errstate(divide="ignore", invalid="ignore"):
        distance = ((tag_centre - rig_centre) @ normal) / denominator
    hit = rig_centre + distance[..., None] * world
    local = (hit - tag_centre) @ world_from_tag  # tag frame, metres
    side = texture.shape[0]
    tx = np.floor((local[..., 0] / printed_m + 0.5) * side).astype(int)
    ty = np.floor((local[..., 1] / printed_m + 0.5) * side).astype(int)
    on_tag = (distance > 0) & (tx >= 0) & (tx < side) & (ty >= 0) & (ty < side)
    frame = np.full((height, width), 128, dtype=np.uint8)
    frame[on_tag] = texture[ty[on_tag], tx[on_tag]]
    return frame


def test_tags_are_found_in_rendered_spheres_and_give_the_scale() -> None:
    cv2 = pytest.importorskip("cv2")
    cells = 20
    marker = cv2.aruco.generateImageMarker(
        cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_APRILTAG_36h11), 3, 8 * cells
    )
    texture = np.pad(marker, cells, constant_values=255)  # a white quiet zone of one cell
    printed_m = TAG_SIZE_M * texture.shape[0] / marker.shape[0]

    width = 3072
    world_from_tag, tag_centre = _tag_pose([0.5, -0.3, 3.0], 190.0)
    walk = _walk(6, [-1.5, 0.0, 0.0], [1.5, 0.0, 0.3])
    detector = fiducials.TagDetector(width, width // 2)
    sightings: list[fiducials.TagSighting] = []
    for frame_id, (rotation, centre) in enumerate(walk):
        frame = _equirect(width, rotation, centre, world_from_tag, tag_centre, texture, printed_m)
        found = detector.detect(frame, frame_id)
        assert [s.tag_id for s in found] == [3]
        sightings += found

    fits, unfitted = fiducials.fit_tags(sightings, _map_poses(walk), TAG_SIZE_M)

    assert not unfitted
    (fit,) = fits
    assert abs(fit.metres_per_unit / METRES_PER_UNIT - 1) < 0.02
    assert np.allclose(fit.centre * METRES_PER_UNIT, tag_centre, atol=0.03)


def test_sightings_stored_in_the_spheres_axes_reframe_to_any_layout() -> None:
    cv2 = pytest.importorskip("cv2")
    marker = cv2.aruco.generateImageMarker(cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_APRILTAG_36h11), 5, 160)
    texture = np.pad(marker, 20, constant_values=255)
    printed_m = TAG_SIZE_M * texture.shape[0] / marker.shape[0]
    world_from_tag, tag_centre = _tag_pose([0.5, -0.3, 3.0], 190.0)
    rotation, centre = _walk(1, [0.0, 0.0, 0.0], [0.0, 0.0, 0.0])[0]
    frame = _equirect(3072, rotation, centre, world_from_tag, tag_centre, texture, printed_m)

    (stored,) = fiducials.TagDetector(3072, 1536, reference=None).detect(frame, 0)
    (stored,) = fiducials.sightings_from_record(fiducials.sightings_record([stored]))
    for reference in (DODECAHEDRON[0], HEXRING[0]):
        (direct,) = fiducials.TagDetector(3072, 1536, reference=reference).detect(frame, 0)
        (moved,) = fiducials.reframe([stored], reference)
        assert np.allclose(moved.bearings, direct.bearings, atol=1e-8)


def _pinhole_image(
    width: int,
    height: int,
    focal: float,
    world_from_cam: np.ndarray,
    cam_centre: np.ndarray,
    world_from_tag: np.ndarray,
    tag_centre: np.ndarray,
    texture: np.ndarray,
    printed_m: float,
) -> np.ndarray:
    u, v = np.meshgrid(np.arange(width), np.arange(height))
    rays = np.stack([(u - (width - 1) / 2) / focal, (v - (height - 1) / 2) / focal, np.ones_like(u, float)], -1)
    world = rays @ world_from_cam.T
    normal = world_from_tag[:, 2]
    distance = ((tag_centre - cam_centre) @ normal) / (world @ normal)
    local = (cam_centre + distance[..., None] * world - tag_centre) @ world_from_tag
    side = texture.shape[0]
    tx = np.floor((local[..., 0] / printed_m + 0.5) * side).astype(int)
    ty = np.floor((local[..., 1] / printed_m + 0.5) * side).astype(int)
    on_tag = (distance > 0) & (tx >= 0) & (tx < side) & (ty >= 0) & (ty < side)
    image = np.full((height, width), 128, dtype=np.uint8)
    image[on_tag] = texture[ty[on_tag], tx[on_tag]]
    return image


def test_tags_in_a_pinhole_cameras_images_give_the_scale() -> None:
    cv2 = pytest.importorskip("cv2")
    marker = cv2.aruco.generateImageMarker(cv2.aruco.getPredefinedDictionary(cv2.aruco.DICT_APRILTAG_36h11), 9, 160)
    texture = np.pad(marker, 20, constant_values=255)
    printed_m = TAG_SIZE_M * texture.shape[0] / marker.shape[0]
    world_from_tag, tag_centre = _tag_pose([0.3, -0.1, 3.0], 185.0)
    width, height, focal = 1280, 720, 700.0
    detector = fiducials.PinholeTagDetector(width, height, focal, focal, (width - 1) / 2, (height - 1) / 2)
    walk = [
        (Rotation.from_euler("y", yaw, degrees=True).as_matrix(), np.array([x, 0.0, 0.0]))
        for x, yaw in zip(
            np.linspace(-1.2, 1.2, 6), np.linspace(15, -15, 6), strict=True
        )  # turning to keep the tag in view
    ]
    sightings: list[fiducials.TagSighting] = []
    for frame_id, (rotation, centre) in enumerate(walk):
        image = _pinhole_image(width, height, focal, rotation, centre, world_from_tag, tag_centre, texture, printed_m)
        found = detector.detect(image, frame_id)
        assert [s.tag_id for s in found] == [9]
        sightings += found

    fits, unfitted = fiducials.fit_tags(sightings, _map_poses(walk), TAG_SIZE_M)

    assert not unfitted
    assert abs(fits[0].metres_per_unit / METRES_PER_UNIT - 1) < 0.02
