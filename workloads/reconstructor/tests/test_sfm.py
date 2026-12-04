from __future__ import annotations

from pathlib import Path
from uuid import UUID, uuid4

import pytest
from numpy import arange, float32, float64, intp, stack
from numpy.random import default_rng
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from placeframe_lease_server_client import ProgressUpdate, ReconstructionPhase
from pycolmap import (
    GeometricVerifierOptions,
    IncrementalPipelineOptions,
    TwoViewGeometryConfiguration,
    TwoViewGeometryOptions,
)
from pycolmap import Camera as ColmapCamera
from pycolmap import Image as pycolmapImage
from pycolmap._core import geometric_verification, incremental_mapping  # noqa: PLC2701 — no public API

from reconstructor.pairs import Pair, PairSource
from reconstructor.progress_publisher import LeaseLostError, ReconstructionPublisher, RefusalCallback
from reconstructor.sfm import IncrementalMappingProgress
from reconstructor.verification import open_colmap_database, write_match_rows

FOCAL_LENGTH = 320.0
PRINCIPAL_POINT_X = 320.0
PRINCIPAL_POINT_Y = 240.0
CAMERA_BASELINE_M = 0.6
POINT_COUNT = 150


class RefusingFlusher:
    def __init__(self, reason: str) -> None:
        self._reason = reason

    def flush(self, reconstruction_id: UUID, update: ProgressUpdate, on_refusal: RefusalCallback) -> None:
        on_refusal(self._reason)


class AcceptingFlusher:
    def __init__(self) -> None:
        self.updates: list[ProgressUpdate] = []

    def flush(self, reconstruction_id: UUID, update: ProgressUpdate, on_refusal: RefusalCallback) -> None:
        self.updates.append(update)


def _projected_keypoints(points: NDArray[float64], camera_x: float) -> NDArray[float32]:
    return stack(
        (
            FOCAL_LENGTH * (points[:, 0] - camera_x) / points[:, 2] + PRINCIPAL_POINT_X,
            FOCAL_LENGTH * points[:, 1] / points[:, 2] + PRINCIPAL_POINT_Y,
        ),
        axis=1,
    ).astype(float32)


def _build_mapping_database(database_path: Path, keypoints_by_name: dict[str, NDArray[float32]]) -> dict[str, int]:
    database = open_colmap_database(database_path)
    camera = ColmapCamera(
        width=640,
        height=480,
        model="PINHOLE",
        params=[FOCAL_LENGTH, FOCAL_LENGTH, PRINCIPAL_POINT_X, PRINCIPAL_POINT_Y],
    )
    camera_id = database.write_camera(camera)
    image_ids = {
        image_name: database.write_image(pycolmapImage(name=image_name, camera_id=camera_id))
        for image_name in keypoints_by_name
    }
    for image_name, image_keypoints in keypoints_by_name.items():
        database.write_keypoints(image_ids[image_name], image_keypoints)
    database.close()
    return image_ids


def test_callbacks_raise_lease_lost_after_a_refused_progress_write() -> None:
    publisher = ReconstructionPublisher(RefusingFlusher("paused"), uuid4(), lease_attempt=1)
    publisher.set_phase(ReconstructionPhase.RECONSTRUCTING)
    progress = IncrementalMappingProgress(publisher)

    with pytest.raises(LeaseLostError, match="paused"):
        progress.on_initial_image_pair()

    with pytest.raises(LeaseLostError, match="paused"):
        progress.on_next_image()


def test_seeded_publisher_reaffirms_the_remembered_position() -> None:
    flusher = AcceptingFlusher()
    publisher = ReconstructionPublisher(
        flusher,
        uuid4(),
        lease_attempt=1,
        phase=ReconstructionPhase.EXTRACTING_FEATURES,
        progress_current=125,
        progress_total=1968,
    )

    publisher.set_phase(ReconstructionPhase.EXTRACTING_FEATURES)

    last_update = flusher.updates[-1]
    assert last_update.phase == ReconstructionPhase.EXTRACTING_FEATURES
    assert last_update.progress_current == 125
    assert last_update.progress_total == 1968


def test_set_phase_to_a_different_phase_clears_the_numbers() -> None:
    flusher = AcceptingFlusher()
    publisher = ReconstructionPublisher(
        flusher,
        uuid4(),
        lease_attempt=1,
        phase=ReconstructionPhase.MATCHING_FEATURES,
        progress_current=612,
        progress_total=9434,
    )

    publisher.set_phase(ReconstructionPhase.EXTRACTING_FEATURES)

    last_update = flusher.updates[-1]
    assert last_update.phase == ReconstructionPhase.EXTRACTING_FEATURES
    assert last_update.progress_current is None
    assert last_update.progress_total is None


def test_callbacks_publish_progress_while_the_lease_holds() -> None:
    flusher = AcceptingFlusher()
    publisher = ReconstructionPublisher(flusher, uuid4(), lease_attempt=1)
    publisher.set_phase(ReconstructionPhase.RECONSTRUCTING)
    publisher.set_total(POINT_COUNT)
    progress = IncrementalMappingProgress(publisher)

    progress.on_initial_image_pair()
    progress.on_next_image()
    publisher.heartbeat()

    last_update = flusher.updates[-1]
    assert last_update.progress_current == 3
    assert last_update.progress_attempt == 1


def test_lease_lost_raises_from_inside_incremental_mapping(tmp_path: Path) -> None:
    generator = default_rng(11)
    points = generator.uniform([-0.25, -0.2, 0.7], [0.25, 0.2, 1.0], size=(POINT_COUNT, 3))
    keypoints_by_name = {
        "rig0/cam0/1000.jpg": _projected_keypoints(points, 0.0),
        "rig0/cam0/1001.jpg": _projected_keypoints(points, CAMERA_BASELINE_M),
    }
    database_path = tmp_path / "database.db"
    image_ids = _build_mapping_database(database_path, keypoints_by_name)
    pair = Pair(image_a="rig0/cam0/1000.jpg", image_b="rig0/cam0/1001.jpg", source=PairSource.SEQUENTIAL)
    identity_indices = arange(POINT_COUNT, dtype=intp)
    database = open_colmap_database(database_path)
    write_match_rows(database, image_ids, [pair], {(pair.image_a, pair.image_b): (identity_indices, identity_indices)})
    database.close()
    two_view_geometry_options = TwoViewGeometryOptions()
    two_view_geometry_options.compute_relative_pose = True
    geometric_verification(
        database_path=str(database_path),
        verifier_options=GeometricVerifierOptions(),
        two_view_geometry_options=two_view_geometry_options,
    )
    database = open_colmap_database(database_path)
    stored_geometry = database.read_two_view_geometry(image_ids[pair.image_a], image_ids[pair.image_b])
    database.close()
    assert stored_geometry.config != TwoViewGeometryConfiguration.UNDEFINED
    assert len(stored_geometry.inlier_matches) == POINT_COUNT

    publisher = ReconstructionPublisher(RefusingFlusher("paused"), uuid4(), lease_attempt=1)
    publisher.set_phase(ReconstructionPhase.RECONSTRUCTING)
    progress = IncrementalMappingProgress(publisher)
    output_path = tmp_path / "sfm_model"
    output_path.mkdir()

    options = IncrementalPipelineOptions()
    # A two-image database has only two-view tracks, which the triangulator skips by default
    options.triangulation.ignore_two_view_tracks = False

    with pytest.raises(LeaseLostError, match="paused"):
        incremental_mapping(
            database_path=str(database_path),
            image_path=str(tmp_path),
            output_path=str(output_path),
            options=options,
            initial_image_pair_callback=progress.on_initial_image_pair,
            next_image_callback=progress.on_next_image,
        )
