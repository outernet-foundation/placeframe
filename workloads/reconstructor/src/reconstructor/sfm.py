from __future__ import annotations

from shutil import rmtree
from typing import Iterator, ValuesView, cast

from numpy import asarray, concatenate, diag, empty, float32, float64, median, savez_compressed, sign, stack, uint8
from numpy.linalg import det, norm, svd
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from pycolmap import (
    Frame,
    Point3D,
    Reconstruction,
    Rigid3d,
    Sim3d,
)

from pycolmap._core import incremental_mapping  # noqa: PLC2701 — no public API  # pyright: ignore[reportUnknownVariableType] — upstream stub uses unparameterized os.PathLike
from scipy.spatial.transform import Rotation

from .job_context import JobContext
from .metrics_builder import MetricsBuilder
from .prepare import PreparedCapture
from .progress_publisher import ReconstructionPublisher
from .rig import FramePose, Rig
from .verification import COLMAP_DB_FILE, VerifiedGeometry

COLMAP_SFM_DIRECTORY = "sfm_model"


class IncrementalMappingProgress:
    def __init__(self, publisher: ReconstructionPublisher) -> None:
        self._publisher = publisher
        self._registered = 0
        self._attempt = 1

    def on_initial_image_pair(self) -> None:
        self._publisher.raise_if_lease_lost()
        # If a previous model attempt registered images
        if self._registered > 0:
            self._attempt += 1
        self._registered = 2
        self._publisher.on_progress(self._registered, self._attempt)

    def on_next_image(self) -> None:
        self._publisher.raise_if_lease_lost()
        self._registered += 1
        self._publisher.on_progress(self._registered, self._attempt)


def reconstruct(
    context: JobContext,
    prepared: PreparedCapture,
    verified: VerifiedGeometry,
    metrics_builder: MetricsBuilder,
) -> Reconstruction | None:
    # Set the phase total as an upper bound because COLMAP may drop or filter images
    context.publisher.set_total(verified.image_count)

    sfm_output_path = context.work_dir / "sfm_output"
    sfm_output_path.mkdir(parents=True, exist_ok=True)

    colmap_sfm_directory = context.work_dir / COLMAP_SFM_DIRECTORY
    if colmap_sfm_directory.exists():
        rmtree(colmap_sfm_directory)
    colmap_sfm_directory.mkdir(parents=True)

    progress = IncrementalMappingProgress(context.publisher)

    reconstructions = incremental_mapping(
        database_path=str(context.work_dir / COLMAP_DB_FILE),
        image_path=str(prepared.capture_session_directory),
        output_path=str(colmap_sfm_directory),
        options=prepared.options.incremental_pipeline_options(verified.constant_rigs),
        initial_image_pair_callback=progress.on_initial_image_pair,
        next_image_callback=progress.on_next_image,
    )

    if len(reconstructions) == 0:
        return None

    best_reconstruction = max(reconstructions.values(), key=lambda r: r.num_reg_images())

    metrics_builder.build_reconstruction_metrics(best_reconstruction)

    registered = sorted(
        _registered_frames(prepared.rigs, verified.colmap_image_ids, best_reconstruction),
        key=lambda entry: entry[0],
    )
    if not registered:
        raise RuntimeError("Could not find anchor frame in best reconstruction")

    gravity_samples_in_recon_world = [
        rig_from_world.rotation.matrix().T @ transform.gravity_in_rig_local
        for _frame_id, transform, rig_from_world in registered
    ]
    gravity_stack = stack(gravity_samples_in_recon_world)
    gravity_in_recon_world_estimate = median(gravity_stack, axis=0)
    gravity_in_recon_world_estimate /= norm(gravity_in_recon_world_estimate)
    alignment_rotation, _ = Rotation.align_vectors([[0.0, 1.0, 0.0]], [gravity_in_recon_world_estimate])
    rotation_align = alignment_rotation.as_matrix()
    metrics_builder.metrics.gravity_aligned_in_map_frame = True
    metrics_builder.metrics.gravity_sample_count = len(gravity_samples_in_recon_world)

    _first_frame_id, _first_transform, first_rig_from_world = registered[0]
    first_camera_position = -first_rig_from_world.rotation.matrix().T @ first_rig_from_world.translation
    translation_align = -rotation_align @ first_camera_position
    best_reconstruction.transform(Sim3d(concatenate([rotation_align, translation_align.reshape(3, 1)], axis=1)))

    # Compute the Umeyama fit for the prior-drift residual only, because its transform is never applied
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
        metrics_builder.metrics.prior_drift_residual_rms_m = float((residuals**2).mean() ** 0.5)
        metrics_builder.metrics.prior_drift_residual_max_m = float(residuals.max())

    best_reconstruction.write_text(str(sfm_output_path))  # pyright: ignore[reportUnknownMemberType] — upstream stub uses unparameterized os.PathLike

    point_cloud_point_count = len(best_reconstruction.points3D)
    point_cloud_positions = empty((point_cloud_point_count, 3), dtype=float32)
    point_cloud_colors = empty((point_cloud_point_count, 3), dtype=uint8)

    for point_cloud_point_index, point_cloud_point in enumerate(
        cast(ValuesView[Point3D], best_reconstruction.points3D.values())  # type: ignore
    ):
        point_cloud_positions[point_cloud_point_index] = point_cloud_point.xyz
        point_cloud_colors[point_cloud_point_index] = point_cloud_point.color

    point_cloud_npz_file_path = sfm_output_path / "points3D.npz"
    savez_compressed(str(point_cloud_npz_file_path), positions=point_cloud_positions, colors=point_cloud_colors)

    frame_count = len(best_reconstruction.frames)
    frame_positions = empty((frame_count, 3), dtype=float32)
    frame_orientations = empty((frame_count, 4), dtype=float32)

    for frame_index, frame in enumerate(cast(ValuesView[Frame], best_reconstruction.frames.values())):  # type: ignore
        rig_from_world = cast(Rigid3d, frame.rig_from_world)
        world_from_rig_rotation_matrix = rig_from_world.rotation.matrix().T
        world_from_rig_translation = -world_from_rig_rotation_matrix @ rig_from_world.translation

        frame_positions[frame_index] = world_from_rig_translation
        frame_orientations[frame_index] = Rotation.from_matrix(world_from_rig_rotation_matrix).as_quat()

    frame_poses_npz_file_path = sfm_output_path / "frame_poses.npz"
    savez_compressed(str(frame_poses_npz_file_path), positions=frame_positions, orientations=frame_orientations)

    for file_path in sfm_output_path.rglob("*"):
        if not file_path.is_file():
            continue
        context.uploader.put_artifact(
            f"sfm_model/{file_path.relative_to(sfm_output_path)}",
            file_path.read_bytes(),
        )

    context.uploader.put_artifact(COLMAP_DB_FILE, (context.work_dir / COLMAP_DB_FILE).read_bytes())

    return best_reconstruction


def _registered_frames(
    rigs: dict[str, Rig],
    colmap_image_ids: dict[str, int],
    reconstruction: Reconstruction,
) -> Iterator[tuple[int, FramePose, Rigid3d]]:
    # Yield one pose per frame from any registered camera, because a frame's cameras share one rig_from_world
    for rig_id, rig in rigs.items():
        for frame_id, transform in rig.frame_poses.items():
            for camera_id in rig.cameras.keys():
                image_id = colmap_image_ids[f"{rig_id}/{camera_id}/{frame_id}.jpg"]
                if image_id in reconstruction.images:
                    rig_from_world = cast(Rigid3d, cast(Frame, reconstruction.images[image_id].frame).rig_from_world)
                    yield int(frame_id), transform, rig_from_world
                    break
