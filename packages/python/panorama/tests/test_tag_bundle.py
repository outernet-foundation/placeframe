"""The tags' bundle adjustment on a synthetic walk down a corridor, where the truth is known."""

from __future__ import annotations

from itertools import starmap

import numpy as np
import pytest
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233

from panorama import tag_bundle
from panorama.fiducials import UNIT_SQUARE, MeasuredDistance, TagSighting

# The bundle extra; tag_bundle itself imports these only when it runs.
pycolmap = pytest.importorskip("pycolmap")
pytest.importorskip("pyceres")

FOCAL = 700.0
WIDTH, HEIGHT = 1280, 960
TAG_SIZE = 0.5
FRAMES = 40
STEP_M = 0.8
# The map comes out of SfM in arbitrary units: this many units per metre.
UNITS_PER_METRE = 0.37
# Tags on opposite walls, near the start and near the end of the walk, facing the path.
TAGS = {
    1: (np.column_stack([[0, 0, -1], [0, 1, 0], [1, 0, 0]]).astype(np.float64), np.array([2.9, 0.0, 8.0])),
    2: (
        np.column_stack([[0, 0, 1], [0, 1, 0], [-1, 0, 0]]).astype(np.float64),
        np.array([-2.9, 0.0, (FRAMES - 1) * STEP_M - 2]),
    ),
}

Pose = tuple[NDArray[np.float64], NDArray[np.float64]]


def _yaw(angle: float) -> NDArray[np.float64]:
    c, s = np.cos(angle), np.sin(angle)
    return np.array([[c, 0, s], [0, 1, 0], [-s, 0, c]])


def _walk(drift: float, seed: int = 0) -> tuple[object, list[Pose], list[TagSighting]]:
    """A reconstruction of a corridor walk in map units, scale drifting by `drift` per metre walked,
    with image observations from the true geometry; the true camera poses; the tags' sightings."""
    rng = np.random.default_rng(seed)
    camera = pycolmap.Camera(
        model="PINHOLE", width=WIDTH, height=HEIGHT, params=[FOCAL, FOCAL, WIDTH / 2, HEIGHT / 2], camera_id=1
    )
    reconstruction = pycolmap.Reconstruction()
    reconstruction.add_camera_with_trivial_rig(camera)
    depths = np.arange(FRAMES) * STEP_M
    truth: list[Pose] = [
        (_yaw(0.15 * np.sin(i / 5)), np.array([0.3 * np.sin(i / 7), 0.0, z])) for i, z in enumerate(depths)
    ]
    count = 4000
    side = rng.choice([-1.0, 1.0], count)
    points = np.column_stack([
        side * 3.0 + rng.normal(0, 0.05, count),
        rng.uniform(-1.5, 1.5, count),
        rng.uniform(-2, depths[-1] + 15, count),
    ])

    def to_map(x: NDArray[np.float64]) -> NDArray[np.float64]:
        x = np.atleast_2d(x).copy()
        z = x[:, 2].copy()
        x[:, 2] = z * (1 + drift * z / 2)
        x[:, :2] *= (1 + drift * z)[:, None]
        return UNITS_PER_METRE * x

    tracks: dict[int, list[tuple[int, int]]] = {j: [] for j in range(count)}
    keypoints: list[NDArray[np.float64]] = []
    for i, (rotation, centre) in enumerate(truth):
        in_camera = (points - centre) @ rotation
        seen = (in_camera[:, 2] > 0.5) & (in_camera[:, 2] < 25)
        pixels = FOCAL * in_camera[:, :2] / in_camera[:, 2:3] + [WIDTH / 2, HEIGHT / 2] + rng.normal(0, 0.5, (count, 2))
        seen &= (pixels[:, 0] > 0) & (pixels[:, 0] < WIDTH) & (pixels[:, 1] > 0) & (pixels[:, 1] < HEIGHT)
        indices = np.flatnonzero(seen)
        keypoints.append(pixels[indices])
        for k, j in enumerate(indices):
            tracks[int(j)].append((i + 1, k))
    for i, (rotation, centre) in enumerate(truth):
        image = pycolmap.Image(name=f"rig0/cam/{1000 + i}.jpg", keypoints=keypoints[i], camera_id=1, image_id=i + 1)
        map_centre = to_map(centre)[0]
        reconstruction.add_image_with_trivial_frame(
            image, pycolmap.Rigid3d(pycolmap.Rotation3d(rotation.T), -rotation.T @ map_centre)
        )
    map_points = to_map(points)
    for j, track in tracks.items():
        if len(track) >= 2:
            reconstruction.add_point3D(map_points[j], pycolmap.Track(list(starmap(pycolmap.TrackElement, track))))

    sightings: list[TagSighting] = []
    for tag_id, (tag_rotation, tag_centre) in TAGS.items():
        corners = (tag_rotation @ (UNIT_SQUARE * TAG_SIZE).T).T + tag_centre
        face = -tag_rotation[:, 2]
        for i, (rotation, centre) in enumerate(truth):
            if face @ (centre - tag_centre) <= 0 or np.linalg.norm(centre - tag_centre) > 12:
                continue
            in_camera = (corners - centre) @ rotation
            if np.any(in_camera[:, 2] < 0.5):
                continue
            pixels = FOCAL * in_camera[:, :2] / in_camera[:, 2:3] + [WIDTH / 2, HEIGHT / 2]
            if np.any(pixels < 0) or np.any(pixels[:, 0] > WIDTH) or np.any(pixels[:, 1] > HEIGHT):
                continue
            pixels = pixels + rng.normal(0, 0.1, pixels.shape)
            bearings = np.column_stack([(pixels - [WIDTH / 2, HEIGHT / 2]) / FOCAL, np.ones(4)])
            bearings /= np.linalg.norm(bearings, axis=1, keepdims=True)
            side_px = float(np.linalg.norm(np.roll(pixels, -1, axis=0) - pixels, axis=1).mean())
            sightings.append(TagSighting(1000 + i, tag_id, bearings, "pinhole", 1 / FOCAL, side_px))
    return reconstruction, truth, sightings


def _errors(reconstruction: object, truth: list[Pose]) -> tuple[float, float]:
    """Largest camera position error in metres, and the walk's length over the true length."""
    poses = tag_bundle.frame_poses(reconstruction, tag_bundle.adjusted_frame_ids(reconstruction))
    centres = np.stack([poses[1000 + i][1] for i in range(len(truth))])
    true_centres = np.stack([centre for _, centre in truth])
    length = np.linalg.norm(np.diff(centres, axis=0), axis=1).sum()
    true_length = np.linalg.norm(np.diff(true_centres, axis=0), axis=1).sum()
    return float(np.linalg.norm(centres - true_centres, axis=1).max()), float(length / true_length)


def test_tags_put_the_map_into_metres() -> None:
    reconstruction, truth, sightings = _walk(drift=0.0)
    frame_ids = tag_bundle.adjusted_frame_ids(reconstruction)
    adjustment = tag_bundle.adjust(reconstruction, frame_ids, sightings, tag_bundle.TagSizes(default=TAG_SIZE))
    report = adjustment.report
    assert adjustment.rejected_because is None, report["rejected_because"]
    worst, length_ratio = _errors(reconstruction, truth)
    assert worst < 0.01
    assert abs(length_ratio - 1) < 0.001
    assert report["reprojection_error_px"]["after"] <= report["reprojection_error_px"]["before"] * 1.01
    for tag in report["tags"]:
        assert abs(tag["refit_scale"] - 1) < 0.003
        assert abs(tag["adjusted_size_m"] - TAG_SIZE) < 0.001


def test_tags_at_both_ends_undo_drift_one_factor_cannot() -> None:
    reconstruction, truth, sightings = _walk(drift=0.006)
    frame_ids = tag_bundle.adjusted_frame_ids(reconstruction)
    adjustment = tag_bundle.adjust(reconstruction, frame_ids, sightings, tag_bundle.TagSizes(default=TAG_SIZE))
    report = adjustment.report
    # One factor fitted to the tags finds them disagreeing: the map drifts between them.
    assert report["initial_scale"]["drift_p_value"] < 0.01
    assert adjustment.rejected_because is None, report["rejected_because"]
    worst, length_ratio = _errors(reconstruction, truth)
    assert worst < 0.03
    assert abs(length_ratio - 1) < 0.002
    along = report["scale_change_along_walk"]
    assert along["max"] - along["min"] > 0.05  # stretched more in some stretches than others


def test_a_measured_distance_tightens_the_adjustment() -> None:
    reconstruction, truth, sightings = _walk(drift=0.006)
    distance = float(np.linalg.norm(TAGS[1][1] - TAGS[2][1]))
    frame_ids = tag_bundle.adjusted_frame_ids(reconstruction)
    adjustment = tag_bundle.adjust(
        reconstruction,
        frame_ids,
        sightings,
        tag_bundle.TagSizes(default=TAG_SIZE),
        [MeasuredDistance(1, 2, distance, 0.01)],
    )
    assert adjustment.rejected_because is None
    worst, length_ratio = _errors(reconstruction, truth)
    assert worst < 0.01
    assert abs(length_ratio - 1) < 0.001
    (record,) = adjustment.report["distances"]
    assert abs(record["adjusted_m"] - distance) < 0.02


def test_no_fittable_tag_leaves_the_map_alone() -> None:
    reconstruction, _, sightings = _walk(drift=0.0)
    frame_ids = tag_bundle.adjusted_frame_ids(reconstruction)
    before = tag_bundle.frame_poses(reconstruction, frame_ids)
    adjustment = tag_bundle.adjust(reconstruction, frame_ids, sightings[:2], tag_bundle.TagSizes(default=TAG_SIZE))
    assert adjustment.rejected_because == "no tag could be fitted"
    after = tag_bundle.frame_poses(reconstruction, frame_ids)
    assert all(np.allclose(before[k][1], after[k][1]) for k in before)
