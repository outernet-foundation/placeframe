from __future__ import annotations

from dataclasses import dataclass
from functools import partial
from shutil import rmtree
from typing import List, Optional, Sequence

from numpy import (
    asarray,
    concatenate,
    diag,
    empty,
    float32,
    float64,
    median,
    percentile,
    savez_compressed,
    sign,
    stack,
    uint8,
)
from numpy.linalg import det, norm, svd
from numpy.typing import NDArray  # noqa: TID251
from pycolmap import (
    Point3DMap,
    Reconstruction,
    Rigid3d,
    Sim3d,
)
from pycolmap._core import incremental_mapping  # noqa: PLC2701  # pyright: ignore[reportUnknownVariableType]
from scipy.spatial.transform import Rotation

from reconstructor.colmap_database import COLMAP_DB_FILE, DatabaseBuild
from reconstructor.job_context import JobContext
from reconstructor.progress_publisher import PublisherState, on_progress, raise_if_lease_lost
from reconstructor.pycolmap_types import (
    frame_rig_from_world,
    frames_values,
    image_frame_pose,
    images_values,
    points3d_values,
)
from reconstructor.uploader import put_artifact
from reconstructor.stages.prepare_capture import FramePose, PreparedCapture

COLMAP_SFM_DIRECTORY = "sfm_model"
UINT64_MAX = 18446744073709551615


@dataclass
class IncrementalMappingProgress:
    publisher: PublisherState
    registered: int = 0
    attempt: int = 1


def reconstruct(
    context: JobContext,
    prepared: PreparedCapture,
    build: DatabaseBuild,
) -> Reconstruction | None:
    # Prepare the output directories for the mapping and the artifacts
    sfm_output_path = context.work_dir / "sfm_output"
    sfm_output_path.mkdir(parents=True, exist_ok=True)
    colmap_sfm_directory = context.work_dir / COLMAP_SFM_DIRECTORY
    if colmap_sfm_directory.exists():
        rmtree(colmap_sfm_directory)
    colmap_sfm_directory.mkdir(parents=True)

    # Run incremental mapping over the verified database with the lease-checked progress callbacks
    progress = IncrementalMappingProgress(context.publisher)
    reconstructions = incremental_mapping(
        database_path=str(build.colmap_db_path),
        image_path=str(prepared.capture_session_directory),
        output_path=str(colmap_sfm_directory),
        options=prepared.options.incremental_pipeline_options(build.constant_rigs),
        initial_image_pair_callback=partial(on_initial_image_pair, progress),
        next_image_callback=partial(on_next_image, progress),
    )

    # Return no model when incremental mapping produced none
    if len(reconstructions) == 0:
        return None

    # Pick the reconstruction with the most registered images
    best_reconstruction = max(reconstructions.values(), key=lambda r: r.num_reg_images())

    # Gather the point count, track lengths, and reprojection errors from the best reconstruction
    points3d: Point3DMap = best_reconstruction.points3D
    track_lengths = [len(p.track.elements) for p in points3d_values(best_reconstruction)]
    point_count = len(points3d)
    reproject_errors: List[float] = []
    for image in images_values(best_reconstruction):
        for point2d in image.points2D:
            if point2d.point3D_id == UINT64_MAX or point2d.point3D_id not in points3d:
                continue
            projection: Optional[NDArray[float64]] = image.project_point(points3d[point2d.point3D_id].xyz)
            if projection is None:
                continue
            reproject_errors.append(
                float(
                    norm(asarray(projection, dtype=float64).reshape(2) - asarray(point2d.xy, dtype=float64).reshape(2))
                )
            )

    # Record the track-length percentile onto the metrics
    context.metrics.track_length_50th_percentile = _percentile([float(L) for L in track_lengths], 50.0)

    # Round a value to the nearest quantum
    def q(x: float, eps: float = 1e-9) -> float:
        return float(round(x / eps) * eps)

    # Record the reprojection error percentiles onto the metrics
    context.metrics.reprojection_pixel_error_50th_percentile = q(_percentile(reproject_errors, 50.0))
    context.metrics.reprojection_pixel_error_90th_percentile = q(_percentile(reproject_errors, 90.0))

    # Average the frame viewing directions
    view_dirs: List[NDArray[float64]] = []
    for frame in frames_values(best_reconstruction):
        rig_from_world = frame_rig_from_world(frame)
        view_dirs.append(rig_from_world.rotation.matrix().T[:, 2])
    view_dirs_arr = asarray(view_dirs, dtype=float64)
    mean_dir: NDArray[float64] = view_dirs_arr.mean(axis=0)

    # Record the map's size, average track length, and viewpoint diversity onto the metrics
    context.metrics.map_image_count = int(best_reconstruction.num_reg_images())
    context.metrics.map_point_count = point_count
    context.metrics.map_avg_track_length = float(sum(track_lengths) / point_count) if point_count else 0.0
    context.metrics.map_viewpoint_diversity = float(1.0 - norm(mean_dir)) if len(view_dirs_arr) else 0.0

    # Collect the registered frames with their prior and reconstruction poses in frame id order
    registered: list[tuple[int, FramePose, Rigid3d]] = []
    for rig_id, rig in prepared.rigs.items():
        for frame_id, transform in rig.frame_poses.items():
            rig_from_world = next(
                (
                    image_frame_pose(best_reconstruction, image_id)
                    for camera_id in rig.cameras
                    if (image_id := build.colmap_image_ids[f"{rig_id}/{camera_id}/{frame_id}.jpg"])
                    in best_reconstruction.images
                ),
                None,
            )
            if rig_from_world is None:
                continue
            registered.append((int(frame_id), transform, rig_from_world))
    registered.sort(key=lambda entry: entry[0])

    # Fail when no anchor frame registered
    if not registered:
        raise RuntimeError("Could not find anchor frame in best reconstruction")

    # Estimate the gravity direction in reconstruction world from the registered frames
    gravity_samples_in_recon_world = [
        rig_from_world.rotation.matrix().T @ transform.gravity_in_rig_local
        for _frame_id, transform, rig_from_world in registered
    ]
    gravity_stack = stack(gravity_samples_in_recon_world)
    gravity_in_recon_world_estimate = median(gravity_stack, axis=0)
    gravity_in_recon_world_estimate /= norm(gravity_in_recon_world_estimate)

    # Solve the rotation that turns the gravity estimate onto the map's down axis
    alignment_rotation, _ = Rotation.align_vectors([[0.0, 1.0, 0.0]], [gravity_in_recon_world_estimate])
    rotation_align = alignment_rotation.as_matrix()

    # Record the gravity alignment and its sample count onto the metrics
    context.metrics.gravity_aligned_in_map_frame = True
    context.metrics.gravity_sample_count = len(gravity_samples_in_recon_world)

    # Transform the best reconstruction into the map frame with the first anchor at the origin
    _first_frame_id, _first_transform, first_rig_from_world = registered[0]
    first_camera_position = -first_rig_from_world.rotation.matrix().T @ first_rig_from_world.translation
    translation_align = -rotation_align @ first_camera_position
    best_reconstruction.transform(Sim3d(concatenate([rotation_align, translation_align.reshape(3, 1)], axis=1)))

    # Measure the prior drift on monocular captures with at least three registered frames
    if not prepared.options.is_multi_camera_capture and len(registered) >= 3:
        truth_centers_list: list[NDArray[float64]] = [
            transform.translation.astype(float64) for _frame_id, transform, _ in registered
        ]
        map_centers_list: list[NDArray[float64]] = [
            -rig_from_world.rotation.matrix().T @ rig_from_world.translation
            for _frame_id, _transform, rig_from_world in registered
        ]
        truth_centers = asarray(truth_centers_list, dtype=float64)
        map_centers = asarray(map_centers_list, dtype=float64)
        truth_mean, map_mean = truth_centers.mean(axis=0), map_centers.mean(axis=0)
        u, _, vt = svd((map_centers - map_mean).T @ (truth_centers - truth_mean))
        fit_rotation = vt.T @ diag([1.0, 1.0, sign(det(vt.T @ u.T))]) @ u.T
        fit_translation = truth_mean - fit_rotation @ map_mean
        residuals = norm((fit_rotation @ map_centers.T).T + fit_translation - truth_centers, axis=1)
        context.metrics.prior_drift_residual_rms_m = float((residuals**2).mean() ** 0.5)
        context.metrics.prior_drift_residual_max_m = float(residuals.max())

    # Average the point colors over every observation because per-image extraction misses late-triangulated points
    best_reconstruction.extract_colors_for_all_images(str(prepared.capture_session_directory))  # pyright: ignore[reportUnknownMemberType]

    # Write the COLMAP text model
    best_reconstruction.write_text(str(sfm_output_path))  # pyright: ignore[reportUnknownMemberType]

    # Write the point cloud npz artifact
    point_cloud_point_count = len(best_reconstruction.points3D)
    point_cloud_positions = empty((point_cloud_point_count, 3), dtype=float32)
    point_cloud_colors = empty((point_cloud_point_count, 3), dtype=uint8)
    for point_cloud_point_index, point_cloud_point in enumerate(points3d_values(best_reconstruction)):
        point_cloud_positions[point_cloud_point_index] = point_cloud_point.xyz
        point_cloud_colors[point_cloud_point_index] = point_cloud_point.color
    point_cloud_npz_file_path = sfm_output_path / "points3D.npz"
    savez_compressed(str(point_cloud_npz_file_path), positions=point_cloud_positions, colors=point_cloud_colors)

    # Write the frame poses npz artifact
    frame_count = len(best_reconstruction.frames)
    frame_positions = empty((frame_count, 3), dtype=float32)
    frame_orientations = empty((frame_count, 4), dtype=float32)
    for frame_index, frame in enumerate(frames_values(best_reconstruction)):
        rig_from_world = frame_rig_from_world(frame)
        world_from_rig_rotation_matrix = rig_from_world.rotation.matrix().T
        world_from_rig_translation = -world_from_rig_rotation_matrix @ rig_from_world.translation
        frame_positions[frame_index] = world_from_rig_translation
        frame_orientations[frame_index] = Rotation.from_matrix(world_from_rig_rotation_matrix).as_quat()
    frame_poses_npz_file_path = sfm_output_path / "frame_poses.npz"
    savez_compressed(str(frame_poses_npz_file_path), positions=frame_positions, orientations=frame_orientations)

    # Upload every file from the output directory under the sfm_model prefix
    for file_path in sfm_output_path.rglob("*"):
        if not file_path.is_file():
            continue
        put_artifact(
            context.uploader,
            f"sfm_model/{file_path.relative_to(sfm_output_path)}",
            file_path.read_bytes(),
        )

    # Upload the COLMAP database last
    put_artifact(context.uploader, COLMAP_DB_FILE, build.colmap_db_path.read_bytes())
    return best_reconstruction


def on_initial_image_pair(progress: IncrementalMappingProgress) -> None:
    # Raise when the lease is lost
    raise_if_lease_lost(progress.publisher)

    # Record the initial pair and count a new attempt when the last one registered images
    if progress.registered > 0:
        progress.attempt += 1
    progress.registered = 2

    # Publish the initial pair's registration
    on_progress(progress.publisher, progress.registered, progress.attempt)


def on_next_image(progress: IncrementalMappingProgress) -> None:
    # Raise when the lease is lost
    raise_if_lease_lost(progress.publisher)

    # Publish the next registered image
    progress.registered += 1
    on_progress(progress.publisher, progress.registered, progress.attempt)


def _percentile(xs: Sequence[float], q: float):
    arr = asarray(xs, dtype=float64)
    if arr.size == 0:
        raise ValueError("Cannot compute percentile of empty array")
    return float(percentile(arr, q))
