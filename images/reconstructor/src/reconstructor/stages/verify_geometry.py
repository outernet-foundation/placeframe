from __future__ import annotations
import sqlite3
from io import BytesIO
from json import dumps, loads
from math import acos, pi
from statistics import mean, median
from typing import List, Optional

from numpy import (
    array,
    asarray,
    concatenate,
    empty,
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
from numpy.typing import NDArray  # noqa: TID251
from placeframe_core.lightglue import MatchIndices
from pycolmap import (
    Database,
    GeometricVerifierOptions,
    Rigid3d,
    Rotation3d,
    TwoViewGeometry,
    TwoViewGeometryConfiguration,
)
from pycolmap import Image as ColmapImage
from pycolmap._core import geometric_verification  # noqa: PLC2701  # pyright: ignore[reportUnknownVariableType]

from reconstructor.colmap_database import DatabaseBuild, open_colmap_database
from reconstructor.job_context import JobContext
from reconstructor.progress_publisher import on_progress, raise_if_lease_lost
from reconstructor.shards import (
    SHARD_PAIRS_FILE,
    TWO_VIEW_GEOMETRIES_FILE,
    VERIFICATION_SHARD_PREFIX,
    ShardOutcome,
)
from reconstructor.uploader import put_shard
from reconstructor.stages.generate_pairs import Pair, PairSource
from reconstructor.stages.prepare_capture import PreparedCapture

VERIFY_SHARD_MAX_PAIRS = 4096


def verify_geometry(
    context: JobContext,
    prepared: PreparedCapture,
    build: DatabaseBuild,
    pairs: list[Pair],
    matches: MatchIndices,
    outcome: ShardOutcome,
    verification_shards: list[list[Pair]],
) -> None:
    # Rehydrate each replayable shard's files to disk
    for shard_index in sorted(outcome.rehydratable_indexes):
        context.fetch_shard_files(VERIFICATION_SHARD_PREFIX, shard_index, (SHARD_PAIRS_FILE, TWO_VIEW_GEOMETRIES_FILE))

    # Verify each shard
    colmap_db_path = build.colmap_db_path
    colmap_image_ids = build.colmap_image_ids
    for shard_index, shard_pairs in enumerate(verification_shards):
        # Stop when the lease was lost
        raise_if_lease_lost(context.publisher)

        # Replay the stored two-view geometries into the database when the shard is already valid
        if shard_index in outcome.rehydratable_indexes:
            database = open_colmap_database(colmap_db_path)
            shard_directory = context.work_dir / VERIFICATION_SHARD_PREFIX / f"{shard_index:05d}"
            shard_pair_names: list[list[str]] = loads((shard_directory / SHARD_PAIRS_FILE).read_text())
            with load(shard_directory / TWO_VIEW_GEOMETRIES_FILE) as data:
                configs = asarray(data["config"], dtype=int32)
                qvecs = asarray(data["qvec"], dtype=float64)
                tvecs = asarray(data["tvec"], dtype=float64)
                e_matrices = asarray(data["E"], dtype=float64)
                f_matrices = asarray(data["F"], dtype=float64)
                h_matrices = asarray(data["H"], dtype=float64)
                inlier_matches = asarray(data["inlier_matches"], dtype=uint32).reshape(-1, 2)
                inlier_offsets = asarray(data["inlier_offsets"], dtype=int64)
                for row_index, (image_a, image_b) in enumerate(shard_pair_names):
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
                    tvg.inlier_matches = inlier_matches[
                        int(inlier_offsets[row_index]) : int(inlier_offsets[row_index + 1])
                    ]
                    database.write_two_view_geometry(colmap_image_ids[image_a], colmap_image_ids[image_b], tvg)
            database.close()
            continue

        # Write the shard's match rows and run the geometric verification kernel
        database = open_colmap_database(colmap_db_path)
        write_match_rows(database, colmap_image_ids, shard_pairs, matches)
        database.close()
        geometric_verification(
            database_path=str(colmap_db_path),
            verifier_options=GeometricVerifierOptions(rig_verification=True),
            two_view_geometry_options=prepared.options.two_view_geometry_options(),
        )

        # Harvest the verified two-view geometries into per-pair arrays
        database = open_colmap_database(colmap_db_path)
        pair_count = len(shard_pairs)
        configs = empty(pair_count, dtype=int32)
        qvecs = full((pair_count, 4), nan)
        tvecs = full((pair_count, 3), nan)
        e_matrices = full((pair_count, 3, 3), nan)
        f_matrices = full((pair_count, 3, 3), nan)
        h_matrices = full((pair_count, 3, 3), nan)
        inlier_parts: List[NDArray[uint32]] = []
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
            inliers = asarray(tvg.inlier_matches, dtype=uint32).reshape(-1, 2)  # pyright: ignore[reportUnknownMemberType]
            inlier_parts.append(inliers)
            inlier_offsets.append(inlier_offsets[-1] + len(inliers))

        # Pack and upload the verification shard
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
        shard_files = {
            TWO_VIEW_GEOMETRIES_FILE: buffer.getvalue(),
            SHARD_PAIRS_FILE: dumps([[pair.image_a, pair.image_b] for pair in shard_pairs]).encode("utf-8"),
        }
        put_shard(
            context.uploader,
            f"{VERIFICATION_SHARD_PREFIX}/{shard_index:05d}",
            shard_files,
            {"shard_index": shard_index, "shard_count": len(verification_shards)},
        )

        # Clear the shard's match rows from the database
        database.close()
        connection = sqlite3.connect(str(colmap_db_path))
        try:
            connection.execute("DELETE FROM matches")
            connection.commit()
        finally:
            connection.close()

        # Report the completed shard as progress
        on_progress(context.publisher, shard_index + 1)

    # Rewrite every pair's match rows into the database
    database = open_colmap_database(colmap_db_path)
    write_match_rows(database, colmap_image_ids, pairs, matches)
    database.close()

    # Run the VIO essential-matrix check when either disagreement threshold is set
    vio_em_options = prepared.options.pair_vio_essential_matrix_options()
    rotation_threshold_rad = vio_em_options.max_rotation_disagreement_deg * pi / 180.0
    translation_threshold_rad = vio_em_options.max_translation_direction_deg * pi / 180.0
    if vio_em_options.max_rotation_disagreement_deg > 0 or vio_em_options.max_translation_direction_deg > 0:
        # Collect the sequential pairs and their VIO poses
        sequential_pairs = [pair for pair in pairs if pair.source == PairSource.SEQUENTIAL]
        cam_from_rig_by_image_prefix: dict[str, Rigid3d] = {
            camera.image_prefix: camera.cam_from_rig
            for rig in prepared.rigs.values()
            for camera in rig.colmap_rig_config.cameras
            if camera.cam_from_rig is not None
        }
        world_from_rig_by_rig_and_frame: dict[tuple[str, str], Rigid3d] = {
            (rig_id, frame_id): Rigid3d(rotation=pose.rotation, translation=pose.translation)
            for rig_id, rig in prepared.rigs.items()
            for frame_id, pose in rig.frame_poses.items()
        }
        database = open_colmap_database(colmap_db_path)
        checked = 0
        skipped_no_vio = 0
        rejected_rotation = 0
        rejected_translation = 0
        empty_tvg = TwoViewGeometry()

        # Compare each sequential pair's geometry with its VIO prediction
        for pair in sequential_pairs:
            # Read the pair's geometry and skip it when unverified or poseless
            a, b = pair.image_a, pair.image_b
            tvg: TwoViewGeometry = database.read_two_view_geometry(colmap_image_ids[a], colmap_image_ids[b])
            if tvg.config == TwoViewGeometryConfiguration.UNDEFINED:
                continue
            if tvg.cam2_from_cam1 is None:
                continue

            # Look up the pair's VIO poses and skip the pair when any is missing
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

            # Evaluate the rotation and translation disagreements against the thresholds
            recon_translation = asarray(tvg.cam2_from_cam1.translation, dtype=float64).reshape(3)
            recon_baseline = float(norm(recon_translation))
            vio_cam2_from_cam1 = (
                cam_b_from_rig * world_from_rig_b.inverse() * world_from_rig_a * cam_a_from_rig.inverse()
            )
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

            # Blank the pair's geometry when either check rejects it
            if rotation_bad:
                rejected_rotation += 1
            if translation_bad:
                rejected_translation += 1
            if rotation_bad or translation_bad:
                database.update_two_view_geometry(colmap_image_ids[a], colmap_image_ids[b], empty_tvg)

        # Report the check's counters
        database.close()
        print(
            f"[vio_em_check] checked={checked} rejected_rotation={rejected_rotation} "
            f"rejected_translation={rejected_translation} skipped_no_vio={skipped_no_vio}"
        )

    # Open the database and index the images by name
    database = open_colmap_database(colmap_db_path)
    all_images: List[ColmapImage] = database.read_all_images()
    name_to_id: dict[str, int] = {img.name: img.image_id for img in all_images}

    # Parse an image name into rig, camera, and frame
    def _parse_name(name: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
        try:
            rig_id, cam_id, rest = name.split("/", 2)
            frame_id = rest.rsplit(".", 1)[0]
            return rig_id, cam_id, frame_id
        except Exception:
            return None, None, None

    # Count the verified matches over all pairs and the stereo subset
    total: int = 0
    verified: int = 0
    inliers_all: List[int] = []
    st_total = st_verified = 0
    st_inliers: List[int] = []
    for a, b in [(pair.image_a, pair.image_b) for pair in pairs]:
        # Count the pair as verified when its geometry has inliers and a configuration
        total += 1
        ida: int = name_to_id[a]
        idb: int = name_to_id[b]
        stored_geometry = database.read_two_view_geometry(ida, idb)
        ninl: int = len(getattr(stored_geometry, "inlier_matches", []))
        ok: bool = ninl > 0 and int(getattr(stored_geometry, "config", 0)) != 0
        if ok:
            verified += 1
            inliers_all.append(ninl)

        # Count the stereo subset when the pair's images share a rig and frame
        ra, ca, fa = _parse_name(a)
        rb, cb, fb = _parse_name(b)
        if None in (ra, ca, fa, rb, cb, fb) or ra != rb or fa != fb or ca == cb:
            continue
        st_total += 1
        if ok:
            st_verified += 1
            st_inliers.append(ninl)

    # Record the verified-match metrics and return the verified geometry
    context.metrics.all_verified_matches = verified
    context.metrics.all_verified_match_rate = (100.0 * verified / total) if total else 0.0
    context.metrics.all_verified_match_inliers_mean = mean(inliers_all) if inliers_all else 0.0
    context.metrics.all_verified_match_inliers_median = median(inliers_all) if inliers_all else 0.0
    context.metrics.stereo_verified_matches = st_verified
    context.metrics.stereo_verified_match_rate = (100.0 * st_verified / st_total) if st_total else 0.0
    context.metrics.stereo_verified_match_inliers_mean = mean(st_inliers) if st_inliers else 0.0
    context.metrics.stereo_verified_match_inliers_median = median(st_inliers) if st_inliers else 0.0
    database.close()


def partition_verification_shards(pairs: list[Pair]) -> list[list[Pair]]:
    # Group the pairs by their frame-pair keys in sorted order
    groups: dict[tuple[tuple[str, str], tuple[str, str]], list[Pair]] = {}
    for pair in pairs:
        frame_a = _image_frame_key(pair.image_a)
        frame_b = _image_frame_key(pair.image_b)
        key = (frame_a, frame_b) if frame_a <= frame_b else (frame_b, frame_a)
        groups.setdefault(key, []).append(pair)

    # Pack the groups into shards without splitting a group or exceeding the pair limit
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
