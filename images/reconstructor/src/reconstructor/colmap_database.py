from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from numpy import eye, float64
from pycolmap import (
    Database,
    PosePrior,
    PosePriorCoordinateSystem,
    SensorType,
    data_t,
    sensor_t,
)
from pycolmap import Image as ColmapImage
from pycolmap._core import apply_rig_config  # noqa: PLC2701  # pyright: ignore[reportUnknownVariableType]

from reconstructor.job_context import JobContext
from reconstructor.stages.extract_features import Features
from reconstructor.stages.prepare_capture import PreparedCapture

COLMAP_DB_FILE = "database.db"


@dataclass(frozen=True)
class DatabaseBuild:
    colmap_db_path: Path
    colmap_image_ids: dict[str, int]
    constant_rigs: set[int]

    @property
    def image_count(self) -> int:
        return len(self.colmap_image_ids)


def build_colmap_database(context: JobContext, prepared: PreparedCapture, features: Features) -> DatabaseBuild:
    # Discard any COLMAP database left by an earlier attempt
    colmap_db_path = context.work_dir / COLMAP_DB_FILE
    if colmap_db_path.exists():
        colmap_db_path.unlink()

    # Populate the COLMAP database with the rigs' cameras, images, and keypoints
    position_covariance = (prepared.options.pose_prior_position_sigma_m() ** 2) * eye(3, dtype=float64)
    database = open_colmap_database(colmap_db_path)
    colmap_image_ids: dict[str, int] = {}
    for rig_id, rig in prepared.rigs.items():
        for camera_id, camera in rig.cameras.items():
            colmap_camera_id = database.write_camera(camera[1])
            for frame_id, transform in rig.frame_poses.items():
                image_name = f"{rig_id}/{camera_id}/{frame_id}.jpg"
                colmap_image_ids[image_name] = database.write_image(
                    ColmapImage(name=image_name, camera_id=colmap_camera_id)
                )
                database.write_keypoints(colmap_image_ids[image_name], features.keypoints[image_name])
                if camera[0].ref_sensor:
                    # Write the image's VIO pose prior
                    database.write_pose_prior(
                        PosePrior(
                            position=transform.translation.reshape(3, 1),
                            position_covariance=position_covariance,
                            coordinate_system=PosePriorCoordinateSystem.CARTESIAN,
                            corr_data_id=data_t(
                                sensor_t(SensorType.CAMERA, colmap_camera_id),
                                colmap_image_ids[image_name],
                            ),
                        ),
                    )

    # Apply the rig config and collect the constant rig ids
    apply_rig_config([rig.colmap_rig_config for rig in prepared.rigs.values()], database)
    constant_rigs = {rig.rig_id for rig in database.read_all_rigs()}
    database.close()

    return DatabaseBuild(
        colmap_db_path=colmap_db_path,
        colmap_image_ids=colmap_image_ids,
        constant_rigs=constant_rigs,
    )


def open_colmap_database(colmap_db_path: Path) -> Database:
    return Database.open(str(colmap_db_path))  # pyright: ignore[reportUnknownMemberType]
