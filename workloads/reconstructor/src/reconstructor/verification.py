from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from io import BytesIO
from json import dumps, loads
from math import acos, pi
from pathlib import Path

from numpy import (
    array,
    asarray,
    concatenate,
    empty,
    eye,
    float64,
    full,
    int32,
    int64,
    isnan,
    load,
    nan,
    savez_compressed,
    stack,
    uint32,
)
from numpy.linalg import norm
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from placeframe_core.lightglue import MatchIndices
from pycolmap import Camera as ColmapCamera
from pycolmap import (
    Database,
    GeometricVerifierOptions,
    PosePrior,
    PosePriorCoordinateSystem,
    Rigid3d,
    Rotation3d,
    SensorType,
    TwoViewGeometry,
    TwoViewGeometryConfiguration,
    data_t,
    sensor_t,
)
from pycolmap import Image as pycolmapImage
from pycolmap._core import apply_rig_config, geometric_verification  # noqa: PLC2701 — no public API  # pyright: ignore[reportUnknownVariableType] — upstream stub uses unparameterized os.PathLike

from .feature_extraction import Features
from .job_context import JobContext
from .metrics_builder import MetricsBuilder
from .options_builder import PairVioEssentialMatrixOptions
from .pairs import Pair, PairSource
from .prepare import PreparedCapture
from .rig import Rig
from .shards import (
    SHARD_PAIRS_FILE,
    TWO_VIEW_GEOMETRIES_FILE,
    VERIFICATION_SHARD_PREFIX,
    fetch_valid_shard_indexes,
    get_object_bytes,
)

COLMAP_DB_FILE = "database.db"

VERIFY_SHARD_MAX_PAIRS = 4096


@dataclass(frozen=True)
class VerifiedGeometry:
    colmap_image_ids: dict[str, int]
    constant_rigs: set[int]

    @property
    def image_count(self) -> int:
        return len(self.colmap_image_ids)


def verify_geometry(
    context: JobContext,
    prepared: PreparedCapture,
    features: Features,
    pairs: list[Pair],
    matches: MatchIndices,
    metrics_builder: MetricsBuilder,
) -> VerifiedGeometry:
    # Rebuild state from shard markers that match this lease, so every shard loop starts at the first unmarked shard
    valid_verification_indexes = fetch_valid_shard_indexes(
        context.s3_client,
        context.reconstructions_bucket,
        context.reconstruction_id,
        VERIFICATION_SHARD_PREFIX,
        context.options_hash,
        context.pipeline_version,
    )

    # Download each completed verification shard for replay into the rebuilt database
    for shard_index in sorted(valid_verification_indexes):
        shard_prefix = f"{context.reconstruction_id}/{VERIFICATION_SHARD_PREFIX}/{shard_index:05d}"
        shard_directory = context.work_dir / VERIFICATION_SHARD_PREFIX / f"{shard_index:05d}"
        shard_directory.mkdir(parents=True, exist_ok=True)
        for shard_file_name in (SHARD_PAIRS_FILE, TWO_VIEW_GEOMETRIES_FILE):
            shard_file_body = get_object_bytes(
                context.s3_client, context.reconstructions_bucket, f"{shard_prefix}/{shard_file_name}"
            )
            (shard_directory / shard_file_name).write_bytes(shard_file_body)

    verification_shards = partition_verification_shards(pairs)
    # Replayed shards are durably complete scratch-rebuilds, so the bar enters at the valid count
    # instead of re-climbing from 0 through the replay loop
    context.publisher.set_total(len(verification_shards), initial=len(valid_verification_indexes))

    colmap_db_path = context.work_dir / COLMAP_DB_FILE
    if colmap_db_path.exists():
        colmap_db_path.unlink()

    position_covariance = (prepared.options.pose_prior_position_sigma_m() ** 2) * eye(3, dtype=float64)

    # Create COLMAP database
    database = open_colmap_database(colmap_db_path)
    # Write cameras, images, keypoints, and pose priors to database
    colmap_image_ids: dict[str, int] = {}
    image_cameras: dict[str, ColmapCamera] = {}
    for rig_id, rig in prepared.rigs.items():
        for camera_id, camera in rig.cameras.items():
            colmap_camera_id = database.write_camera(camera[1])

            for frame_id, transform in rig.frame_poses.items():
                image_name = f"{rig_id}/{camera_id}/{frame_id}.jpg"

                colmap_image_ids[image_name] = database.write_image(
                    pycolmapImage(name=image_name, camera_id=colmap_camera_id)
                )
                image_cameras[image_name] = camera[1]
                database.write_keypoints(colmap_image_ids[image_name], features.keypoints[image_name])

                if camera[0].ref_sensor:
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

    # Apply rig configuration to database (must be done after writing cameras and images)
    apply_rig_config([rig.colmap_rig_config for rig in prepared.rigs.values()], database)

    # COLMAP assigns rig_t IDs at apply_rig_config time; harvest them so the
    # incremental BA loop can pin every rig's sensor_from_rig transform.
    constant_rigs = {rig.rig_id for rig in database.read_all_rigs()}

    database.close()

    # Run the kernel once per shard with only that shard's match rows present, because the
    # stock verifier never skips a pair that already has a two-view geometry
    for shard_index, shard_pairs in enumerate(verification_shards):
        context.publisher.raise_if_lease_lost()
        if shard_index in valid_verification_indexes:
            database = open_colmap_database(colmap_db_path)
            replay_verification_shard(context.work_dir, shard_index, database, colmap_image_ids)
            database.close()
            continue

        database = open_colmap_database(colmap_db_path)
        write_match_rows(database, colmap_image_ids, shard_pairs, matches)
        database.close()
        geometric_verification(
            database_path=str(colmap_db_path),
            verifier_options=GeometricVerifierOptions(rig_verification=True),
            two_view_geometry_options=prepared.options.two_view_geometry_options(),
        )
        database = open_colmap_database(colmap_db_path)
        shard_files = harvest_verification_shard_files(database, colmap_image_ids, shard_pairs)
        context.uploader.put_shard(
            f"{VERIFICATION_SHARD_PREFIX}/{shard_index:05d}",
            shard_files,
            {"shard_index": shard_index, "shard_count": len(verification_shards)},
        )
        database.close()
        delete_match_rows(colmap_db_path)
        context.publisher.on_progress(shard_index + 1)

    # Restore every match row so the archived database.db keeps raw matches beside the two-view geometries
    database = open_colmap_database(colmap_db_path)
    write_match_rows(database, colmap_image_ids, pairs, matches)
    database.close()

    _apply_vio_em_check(
        colmap_db_path, colmap_image_ids, pairs, prepared.rigs, prepared.options.pair_vio_essential_matrix_options()
    )

    # Compute and store verified matches metrics
    metrics_builder.build_verified_matches_metrics(colmap_db_path, [(pair.image_a, pair.image_b) for pair in pairs])

    return VerifiedGeometry(colmap_image_ids=colmap_image_ids, constant_rigs=constant_rigs)


def partition_verification_shards(pairs: list[Pair]) -> list[list[Pair]]:
    # Pack frame-pair groups into shards of at most VERIFY_SHARD_MAX_PAIRS pairs without ever
    # splitting a group, because the kernel's rig pass aggregates every camera pair of a frame pair
    groups: dict[tuple[tuple[str, str], tuple[str, str]], list[Pair]] = {}
    for pair in pairs:
        frame_a = _image_frame_key(pair.image_a)
        frame_b = _image_frame_key(pair.image_b)
        key = (frame_a, frame_b) if frame_a <= frame_b else (frame_b, frame_a)
        groups.setdefault(key, []).append(pair)

    shards: list[list[Pair]] = []
    shard: list[Pair] = []
    shard_pair_count = 0
    for group in groups.values():
        if shard and shard_pair_count + len(group) > VERIFY_SHARD_MAX_PAIRS:
            shards.append(shard)
            shard = []
            shard_pair_count = 0
        shard.extend(group)
        shard_pair_count += len(group)
    if shard:
        shards.append(shard)
    return shards


def _image_frame_key(image_name: str) -> tuple[str, str]:
    rig_id, _camera_id, frame_file = image_name.split("/", 2)
    return rig_id, frame_file.rsplit(".", 1)[0]


def replay_verification_shard(
    root_path: Path,
    shard_index: int,
    database: Database,
    colmap_image_ids: dict[str, int],
) -> None:
    # Insert each harvested geometry rather than update, because the database was rebuilt from
    # scratch and update is a no-op on a missing row
    shard_directory = root_path / VERIFICATION_SHARD_PREFIX / f"{shard_index:05d}"
    shard_pairs: list[list[str]] = loads((shard_directory / SHARD_PAIRS_FILE).read_text())
    with load(shard_directory / TWO_VIEW_GEOMETRIES_FILE) as data:
        configs = asarray(data["config"], dtype=int32)
        qvecs = asarray(data["qvec"], dtype=float64)
        tvecs = asarray(data["tvec"], dtype=float64)
        e_matrices = asarray(data["E"], dtype=float64)
        f_matrices = asarray(data["F"], dtype=float64)
        h_matrices = asarray(data["H"], dtype=float64)
        inlier_matches = asarray(data["inlier_matches"], dtype=uint32).reshape(-1, 2)
        inlier_offsets = asarray(data["inlier_offsets"], dtype=int64)
        for row_index, (image_a, image_b) in enumerate(shard_pairs):
            # Leave each NaN field unset, because the pose and each of E/F/H are independently optional
            qvec = qvecs[row_index]
            tvec = tvecs[row_index]
            e_matrix = e_matrices[row_index]
            f_matrix = f_matrices[row_index]
            h_matrix = h_matrices[row_index]
            tvg = TwoViewGeometry()
            tvg.config = TwoViewGeometryConfiguration(int(configs[row_index]))
            if not isnan(qvec).any():
                tvg.cam2_from_cam1 = Rigid3d(rotation=Rotation3d(qvec), translation=tvec)
            if not isnan(e_matrix).any():
                tvg.E = e_matrix
            if not isnan(f_matrix).any():
                tvg.F = f_matrix
            if not isnan(h_matrix).any():
                tvg.H = h_matrix
            tvg.inlier_matches = inlier_matches[int(inlier_offsets[row_index]) : int(inlier_offsets[row_index + 1])]
            database.write_two_view_geometry(colmap_image_ids[image_a], colmap_image_ids[image_b], tvg)


def write_match_rows(
    database: Database,
    colmap_image_ids: dict[str, int],
    pairs: list[Pair],
    match_indices: MatchIndices,
) -> None:
    for pair in pairs:
        (image_a_indices, image_b_indices) = match_indices[(pair.image_a, pair.image_b)]
        database.write_matches(
            colmap_image_ids[pair.image_a],
            colmap_image_ids[pair.image_b],
            stack((image_a_indices, image_b_indices), axis=1).astype(uint32, copy=False),
        )


def harvest_verification_shard_files(
    database: Database,
    colmap_image_ids: dict[str, int],
    shard_pairs: list[Pair],
) -> dict[str, bytes]:
    pair_count = len(shard_pairs)
    configs = empty(pair_count, dtype=int32)
    qvecs = full((pair_count, 4), nan)
    tvecs = full((pair_count, 3), nan)
    e_matrices = full((pair_count, 3, 3), nan)
    f_matrices = full((pair_count, 3, 3), nan)
    h_matrices = full((pair_count, 3, 3), nan)
    inlier_parts: list[NDArray[uint32]] = []
    inlier_offsets = [0]
    for row_index, pair in enumerate(shard_pairs):
        tvg = database.read_two_view_geometry(colmap_image_ids[pair.image_a], colmap_image_ids[pair.image_b])
        configs[row_index] = int(tvg.config)
        if tvg.cam2_from_cam1 is not None:
            qvecs[row_index] = asarray(tvg.cam2_from_cam1.rotation.quat, dtype=float64).reshape(4)
            tvecs[row_index] = asarray(tvg.cam2_from_cam1.translation, dtype=float64).reshape(3)
        if tvg.E is not None:
            e_matrices[row_index] = asarray(tvg.E, dtype=float64).reshape(3, 3)
        if tvg.F is not None:
            f_matrices[row_index] = asarray(tvg.F, dtype=float64).reshape(3, 3)
        if tvg.H is not None:
            h_matrices[row_index] = asarray(tvg.H, dtype=float64).reshape(3, 3)
        inliers = asarray(tvg.inlier_matches, dtype=uint32).reshape(-1, 2)  # pyright: ignore[reportUnknownMemberType] — upstream stub leaves the inlier_matches row dimension unknown
        inlier_parts.append(inliers)
        inlier_offsets.append(inlier_offsets[-1] + len(inliers))

    buffer = BytesIO()
    savez_compressed(
        buffer,
        config=configs,
        qvec=qvecs,
        tvec=tvecs,
        E=e_matrices,
        F=f_matrices,
        H=h_matrices,
        inlier_matches=concatenate(inlier_parts),
        inlier_offsets=array(inlier_offsets, dtype=int64),
    )
    return {
        TWO_VIEW_GEOMETRIES_FILE: buffer.getvalue(),
        SHARD_PAIRS_FILE: dumps([[pair.image_a, pair.image_b] for pair in shard_pairs]).encode("utf-8"),
    }


def delete_match_rows(colmap_db_path: Path) -> None:
    # Clear the matches table between kernel calls, because the match shards are the record
    connection = sqlite3.connect(str(colmap_db_path))
    try:
        connection.execute("DELETE FROM matches")
        connection.commit()
    finally:
        connection.close()


def _apply_vio_em_check(
    colmap_db_path: Path,
    colmap_image_ids: dict[str, int],
    pairs: list[Pair],
    rigs: dict[str, Rig],
    vio_em_options: PairVioEssentialMatrixOptions,
) -> None:
    rotation_threshold_rad = vio_em_options.max_rotation_disagreement_deg * pi / 180.0
    translation_threshold_rad = vio_em_options.max_translation_direction_deg * pi / 180.0
    if vio_em_options.max_rotation_disagreement_deg <= 0 and vio_em_options.max_translation_direction_deg <= 0:
        return

    sequential_pairs = [pair for pair in pairs if pair.source == PairSource.SEQUENTIAL]

    cam_from_rig_by_image_prefix: dict[str, Rigid3d] = {
        camera.image_prefix: camera.cam_from_rig
        for rig in rigs.values()
        for camera in rig.colmap_rig_config.cameras
        if camera.cam_from_rig is not None
    }
    world_from_rig_by_rig_and_frame: dict[tuple[str, str], Rigid3d] = {
        (rig_id, frame_id): Rigid3d(rotation=pose.rotation, translation=pose.translation)
        for rig_id, rig in rigs.items()
        for frame_id, pose in rig.frame_poses.items()
    }

    database = open_colmap_database(colmap_db_path)
    checked = 0
    skipped_no_vio = 0
    rejected_rotation = 0
    rejected_translation = 0
    empty_tvg = TwoViewGeometry()
    for pair in sequential_pairs:
        a, b = pair.image_a, pair.image_b
        tvg: TwoViewGeometry = database.read_two_view_geometry(colmap_image_ids[a], colmap_image_ids[b])
        if tvg.config == TwoViewGeometryConfiguration.UNDEFINED:
            continue
        if tvg.cam2_from_cam1 is None:
            continue

        rig_a, _, frame_a_dot = a.split("/", 2)
        rig_b, _, frame_b_dot = b.split("/", 2)
        frame_a = frame_a_dot.rsplit(".", 1)[0]
        frame_b = frame_b_dot.rsplit(".", 1)[0]
        cam_a_from_rig = cam_from_rig_by_image_prefix.get(a.rsplit("/", 1)[0] + "/")
        cam_b_from_rig = cam_from_rig_by_image_prefix.get(b.rsplit("/", 1)[0] + "/")
        world_from_rig_a = world_from_rig_by_rig_and_frame.get((rig_a, frame_a))
        world_from_rig_b = world_from_rig_by_rig_and_frame.get((rig_b, frame_b))
        if cam_a_from_rig is None or cam_b_from_rig is None or world_from_rig_a is None or world_from_rig_b is None:
            skipped_no_vio += 1
            continue

        recon_translation = asarray(tvg.cam2_from_cam1.translation, dtype=float64).reshape(3)
        recon_baseline = float(norm(recon_translation))

        vio_cam2_from_cam1 = cam_b_from_rig * world_from_rig_b.inverse() * world_from_rig_a * cam_a_from_rig.inverse()
        checked += 1

        rotation_bad = (
            vio_em_options.max_rotation_disagreement_deg > 0
            and tvg.cam2_from_cam1.rotation.angle_to(vio_cam2_from_cam1.rotation) > rotation_threshold_rad
        )
        translation_bad = False
        if vio_em_options.max_translation_direction_deg > 0:
            vio_translation = asarray(vio_cam2_from_cam1.translation, dtype=float64).reshape(3)
            vio_baseline = float(norm(vio_translation))
            if vio_baseline >= vio_em_options.min_baseline_m:
                cosine = float((recon_translation @ vio_translation) / (recon_baseline * vio_baseline))
                cosine = max(-1.0, min(1.0, cosine))
                translation_angle = acos(cosine)
                translation_bad = translation_angle > translation_threshold_rad

        if rotation_bad:
            rejected_rotation += 1
        if translation_bad:
            rejected_translation += 1
        if rotation_bad or translation_bad:
            database.update_two_view_geometry(colmap_image_ids[a], colmap_image_ids[b], empty_tvg)

    database.close()
    print(
        f"[vio_em_check] checked={checked} rejected_rotation={rejected_rotation} "
        f"rejected_translation={rejected_translation} skipped_no_vio={skipped_no_vio}"
    )


def open_colmap_database(colmap_db_path: Path) -> Database:
    return Database.open(str(colmap_db_path))  # pyright: ignore[reportUnknownMemberType] — upstream stub uses unparameterized os.PathLike
