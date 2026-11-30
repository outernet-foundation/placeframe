from __future__ import annotations

from asyncio import new_event_loop, sleep
from functools import partial
from collections.abc import Coroutine
from json import dumps
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import pytest
from numpy import arange, float32, float64, intp, stack
from numpy.random import default_rng
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from placeframe_lease_server_client import ApiException, ProgressUpdate, ReconstructionPhase
from pycolmap import (
    GeometricVerifierOptions,
    IncrementalPipelineOptions,
    TwoViewGeometryConfiguration,
    TwoViewGeometryOptions,
)
from pycolmap import Camera as ColmapCamera
from pycolmap import Image as ColmapImage
from pycolmap._core import geometric_verification, incremental_mapping  # noqa: PLC2701 — no public API

from reconstructor.colmap_database import open_colmap_database
from reconstructor.stages.generate_pairs import Pair, PairSource
from reconstructor.progress_publisher import LeaseLostError, PublisherState, declare, flush
from reconstructor.stages.reconstruct import IncrementalMappingProgress, on_initial_image_pair, on_next_image
from reconstructor.stages.verify_geometry import write_match_rows

FOCAL_LENGTH = 320.0
PRINCIPAL_POINT_X = 320.0
PRINCIPAL_POINT_Y = 240.0
CAMERA_BASELINE_M = 0.6
POINT_COUNT = 150


class RefusingApi:
    def __init__(self, reason: str) -> None:
        self._body = dumps({"reason": reason})

    def update_progress(self, reconstruction_id: UUID, update: ProgressUpdate) -> Coroutine[Any, Any, None]:
        async def refuse() -> None:
            raise ApiException(status=409, body=self._body)

        return refuse()


class AcceptingApi:
    def __init__(self) -> None:
        self.updates: list[ProgressUpdate] = []

    def update_progress(self, reconstruction_id: UUID, update: ProgressUpdate) -> Coroutine[Any, Any, None]:
        self.updates.append(update)

        async def recorded() -> None:
            pass

        return recorded()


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
        image_name: database.write_image(ColmapImage(name=image_name, camera_id=camera_id))
        for image_name in keypoints_by_name
    }
    for image_name, image_keypoints in keypoints_by_name.items():
        database.write_keypoints(image_ids[image_name], image_keypoints)
    database.close()
    return image_ids


def test_callbacks_raise_lease_lost_after_a_refused_progress_write() -> None:
    loop = new_event_loop()
    publisher = PublisherState(
        api=RefusingApi("superseded"),
        loop=loop,
        reconstruction_id=uuid4(),
        lease_attempt=1,
    )
    declare(publisher, ReconstructionPhase.RECONSTRUCTING, POINT_COUNT, 0)
    loop.run_until_complete(sleep(0.05))
    progress = IncrementalMappingProgress(publisher)

    with pytest.raises(LeaseLostError, match="superseded"):
        on_initial_image_pair(progress)

    with pytest.raises(LeaseLostError, match="superseded"):
        on_next_image(progress)


def test_callbacks_publish_progress_while_the_lease_holds() -> None:
    flusher = AcceptingApi()
    loop = new_event_loop()
    publisher = PublisherState(api=flusher, loop=loop, reconstruction_id=uuid4(), lease_attempt=1)
    declare(publisher, ReconstructionPhase.RECONSTRUCTING, POINT_COUNT, 0)
    progress = IncrementalMappingProgress(publisher)

    on_initial_image_pair(progress)
    on_next_image(progress)
    flush(publisher)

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

    loop = new_event_loop()
    publisher = PublisherState(
        api=RefusingApi("superseded"),
        loop=loop,
        reconstruction_id=uuid4(),
        lease_attempt=1,
    )
    declare(publisher, ReconstructionPhase.RECONSTRUCTING, POINT_COUNT, 0)
    loop.run_until_complete(sleep(0.05))
    progress = IncrementalMappingProgress(publisher)
    output_path = tmp_path / "sfm_model"
    output_path.mkdir()

    options = IncrementalPipelineOptions()
    # A two-image database has only two-view tracks, which the triangulator skips by default
    options.triangulation.ignore_two_view_tracks = False

    with pytest.raises(LeaseLostError, match="superseded"):
        incremental_mapping(
            database_path=str(database_path),
            image_path=str(tmp_path),
            output_path=str(output_path),
            options=options,
            initial_image_pair_callback=partial(on_initial_image_pair, progress),
            next_image_callback=partial(on_next_image, progress),
        )
