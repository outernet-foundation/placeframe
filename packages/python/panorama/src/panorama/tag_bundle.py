"""Metric scale inside bundle adjustment: AprilTags of measured size as squares in a final global BA.

`fiducials.combine` turns tags into one scale factor for the whole map. That fixes the average,
but monocular SfM lets scale drift along a walk, and one factor cannot undo that. Here the tags
go into the bundle adjustment itself, run once after SfM:

- Each tag is a square in the map with its own pose, and an edge that is a parameter held to the
  measured size by a prior (`size_sigma_m`), so the size's own error is not treated as exact.
- Each corner of each sighting is a residual: the angle between the ray the frame saw it on and
  the ray to the square's corner, in pixels of the image that measured it, over `corner_sigma_px`.
- Each measured distance between two tags' centres is a residual over its own sigma.
- These are added to COLMAP's own Ceres problem for the reconstruction (every frame, point and
  observation), so the image measurements and the tags are solved together.

Gauge. The image residuals say nothing about the map's size: they fix it only up to a similarity.
COLMAP normally pins that by holding two cameras' distance fixed; here one frame is held fixed
instead (the map's origin frame: its position and its gravity-aligned orientation), and the
scale is left free for the tags to set. With tags at both ends of a walk the solve then has to
stretch or shrink the map between them, which is what corrects drift. With one tag, or tags
together, it can only set the overall scale.

Start. The map is first scaled to roughly metres by `fiducials.combine`, about the origin, and the
tags start where `fiducials.fit_tags` put them. Sightings `fit_tags` would call inconsistent are
left out, so a false detection never enters the solve.

Judging it. `adjust` reports the image reprojection error before and after (the tags should
barely raise it), each tag's corner error, each tag's scale refitted against the adjusted map
with the per-tag fit (all should now be 1), and how much the map's scale changed along the walk.

Needs pycolmap and pyceres built against the same Ceres (the `bundle` extra).
"""

from __future__ import annotations

import importlib
import os
from collections import defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233

from .fiducials import (
    DEFAULT_SIZE_SIGMA_M,
    OUTLIER_PX,
    ROBUST_SCALE_PX,
    UNIT_SQUARE,
    MeasuredDistance,
    Pose,
    TagSighting,
    combine,
    fit_tags,
)


# A pycolmap.Reconstruction. pycolmap's stubs leave much of its API untyped, so it is handled as
# Any here rather than casting at every use.
Reconstruction = Any


def _module(name: str) -> Any:
    """pycolmap or pyceres, imported when needed: both are the `bundle` extra."""
    return importlib.import_module(name)


# Corner noise the tag residuals are weighted by, in pixels of the detection image. The edge-line
# corners measured 0.1 px RMS on renders; real prints, rolling shutter and stitching add to that.
DEFAULT_CORNER_SIGMA_PX = 0.5
# The image residuals are left as COLMAP weights them (one pixel, unwhitened), so a tag corner at
# `corner_sigma_px` counts as much as an image observation off by a pixel per corner_sigma_px.
# The adjustment is refused when it raises the images' mean reprojection error by more than this.
MAX_REPROJECTION_RISE = 0.10
# ...or leaves the tags' corners this far, RMS, from their squares.
MAX_TAG_RMS_PX = 2.0
# Window over which the map's scale change along the walk is measured, in frames.
SCALE_WINDOW_FRAMES = 10
FINITE_STEP = 1e-7
# Above this many frames the solve uses an iterative Schur solver, as COLMAP does.
MAX_DIRECT_SOLVER_FRAMES = 1000
# Stiffness holding each frame quaternion at unit length (see image_problem).
UNIT_QUATERNION_WEIGHT = 1e6
# ...and how far from unit length a quaternion may end the solve before the result is refused: at
# 1e-4 the hidden per-frame scale is 0.01%. On the Rainbow Park map the weight leaves 6e-7. (1e4
# left enough slack for the solve to rescale frames, raising reprojection error 0.82 -> 1.50 px.)
MAX_QUATERNION_DEVIATION = 1e-4


@dataclass(frozen=True)
class TagSizes:
    """Each tag's measured edge by ID, the edge of every tag not named, and how well they were measured."""

    by_id: Mapping[int, float] = field(default_factory=dict[int, float])
    default: float | None = None
    sigma_m: float = DEFAULT_SIZE_SIGMA_M

    def of(self, tag_id: int) -> float | None:
        return self.by_id.get(tag_id, self.default)

    def record(self) -> dict[str, Any]:
        return {"by_id": {str(k): v for k, v in self.by_id.items()}, "default": self.default, "sigma": self.sigma_m}


@dataclass
class _Tag:
    tag_id: int
    measured_m: float
    rotation: NDArray[np.float64]  # xyzw, world_from_tag; a Ceres parameter block
    centre: NDArray[np.float64]  # a Ceres parameter block
    size: NDArray[np.float64]  # (1,), metres; a Ceres parameter block
    sightings: list[TagSighting]


def matrix_from_xyzw(q: NDArray[np.float64]) -> NDArray[np.float64]:
    x, y, z, w = q / np.linalg.norm(q)
    return np.array([
        [1 - 2 * (y * y + z * z), 2 * (x * y - z * w), 2 * (x * z + y * w)],
        [2 * (x * y + z * w), 1 - 2 * (x * x + z * z), 2 * (y * z - x * w)],
        [2 * (x * z - y * w), 2 * (y * z + x * w), 1 - 2 * (x * x + y * y)],
    ])


def _xyzw_from_matrix(matrix: NDArray[np.float64]) -> NDArray[np.float64]:
    from scipy.spatial.transform import Rotation

    return np.asarray(Rotation.from_matrix(matrix).as_quat(), dtype=np.float64)


def _tangent_basis(bearing: NDArray[np.float64]) -> NDArray[np.float64]:
    helper = np.array([1.0, 0.0, 0.0]) if abs(bearing[0]) < 0.9 else np.array([0.0, 1.0, 0.0])
    first = np.cross(bearing, helper)
    first /= np.linalg.norm(first)
    return np.stack([first, np.cross(bearing, first)])


def _corner_errors(
    bearings: NDArray[np.float64],
    bases: NDArray[np.float64],
    rig_rotation: NDArray[np.float64],
    rig_translation: NDArray[np.float64],
    tag_rotation: NDArray[np.float64],
    tag_centre: NDArray[np.float64],
    size: float,
) -> NDArray[np.float64]:
    """(4, 2) tangent-plane errors, in radians, of a square's corners against one sighting's rays."""
    corners_world = (tag_rotation @ (UNIT_SQUARE * size).T).T + tag_centre
    predicted = (rig_rotation @ corners_world.T).T + rig_translation
    predicted /= np.linalg.norm(predicted, axis=1, keepdims=True)
    along = np.maximum(np.einsum("ni,ni->n", predicted, bearings), 1e-6)
    return np.einsum("nki,ni->nk", bases, predicted) / along[:, None]


def _size_prior(measured_m: float, sigma_m: float) -> Callable[[NDArray[np.float64]], NDArray[np.float64]]:
    def residual(size: NDArray[np.float64]) -> NDArray[np.float64]:
        return np.array([(float(size[0]) - measured_m) / sigma_m])

    return residual


def _distance_residual(
    distance: MeasuredDistance,
) -> Callable[[NDArray[np.float64], NDArray[np.float64]], NDArray[np.float64]]:
    def residual(a: NDArray[np.float64], b: NDArray[np.float64]) -> NDArray[np.float64]:
        return np.array([(float(np.linalg.norm(a - b)) - distance.metres) / distance.sigma_m])

    return residual


def _unit_quaternion(pose: NDArray[np.float64]) -> NDArray[np.float64]:
    return np.array([UNIT_QUATERNION_WEIGHT * (float(pose[:4] @ pose[:4]) - 1.0)])


def numeric_cost(residual_fn: Any, num_residuals: int, block_sizes: Sequence[int]) -> Any:
    """A pyceres cost function from a residual function, with forward-difference Jacobians.

    Tags add a few hundred residual blocks against millions from the images, so their Jacobians
    need not be fast.
    """
    pyceres = _module("pyceres")

    class Cost(pyceres.CostFunction):
        def __init__(self) -> None:
            pyceres.CostFunction.__init__(self)
            self.set_num_residuals(num_residuals)
            self.set_parameter_block_sizes(list(block_sizes))

        def Evaluate(
            self, parameters: list[NDArray[np.float64]], residuals: NDArray[np.float64], jacobians: Any
        ) -> bool:  # noqa: N802 — pyceres's name
            blocks = [np.array(p, dtype=np.float64) for p in parameters]
            base = residual_fn(*blocks)
            residuals[:] = base
            if jacobians is None:
                return True
            for index, block in enumerate(blocks):
                if jacobians[index] is None:
                    continue
                jacobian = np.empty((num_residuals, block.size))
                for k in range(block.size):
                    step = FINITE_STEP * max(1.0, abs(block[k]))
                    moved = [b.copy() for b in blocks]
                    moved[index][k] += step
                    jacobian[:, k] = (residual_fn(*moved) - base) / step
                jacobians[index][:] = jacobian.ravel()
            return True

    return Cost()


@dataclass(frozen=True)
class TagAdjustment:
    """What the tag bundle adjustment did, and whether its result should be kept."""

    report: dict[str, Any]

    @property
    def rejected_because(self) -> str | None:
        return self.report["rejected_because"]


def frame_poses(reconstruction: Reconstruction, frame_ids: Mapping[int, int]) -> dict[int, Pose]:
    """world_from_rig (rotation, centre) for each capture frame id, from its COLMAP frame id."""
    poses: dict[int, Pose] = {}
    for capture_id, colmap_id in frame_ids.items():
        rig_from_world = reconstruction.frames[colmap_id].rig_from_world
        rotation = np.asarray(rig_from_world.rotation.matrix(), dtype=np.float64)
        poses[capture_id] = (rotation.T, -rotation.T @ np.asarray(rig_from_world.translation, dtype=np.float64))
    return poses


def adjust(
    reconstruction: Reconstruction,
    frame_ids: Mapping[int, int],
    sightings: Iterable[TagSighting],
    sizes: TagSizes,
    distances: Sequence[MeasuredDistance] = (),
    fixed_frame: int | None = None,
    corner_sigma_px: float = DEFAULT_CORNER_SIGMA_PX,
    max_iterations: int = 100,
) -> TagAdjustment:
    """Scale the reconstruction to metres and adjust it with the tags as constraints, in place.

    `frame_ids` maps each capture frame id the sightings name to its COLMAP frame id, and
    `sightings` are in the rig frame (the reference sensor's). `fixed_frame` is the capture frame
    held fixed for the gauge; by default the earliest, which is the map's origin. When no tag can
    be fitted the reconstruction is left as it was; otherwise it is changed even when the result
    is rejected, so a caller keeping the original should pass a copy.
    """
    pycolmap = _module("pycolmap")
    pyceres = _module("pyceres")

    sightings = [s for s in sightings if s.frame_id in frame_ids]
    poses = frame_poses(reconstruction, frame_ids)
    size_m: dict[int, float] = {}
    for tag_id in {s.tag_id for s in sightings}:
        size = sizes.of(tag_id)
        if size is not None:
            size_m[tag_id] = size
    fits, unfitted = fit_tags(sightings, poses, size_m, sizes.default, sizes.sigma_m)
    initial = combine(fits, distances)
    report: dict[str, Any] = {
        "initial_scale": initial,
        "unfitted": {str(tag_id): reason for tag_id, reason in unfitted.items()},
    }
    if not fits:
        report["rejected_because"] = "no tag could be fitted"
        return TagAdjustment(report)

    # Into metres, about the origin, so the tags' squares start at their measured size.
    scale0 = float(initial["scale"])
    reconstruction.transform(pycolmap.Sim3d(scale0, pycolmap.Rotation3d(), np.zeros(3)))
    poses = {k: (rotation, scale0 * centre) for k, (rotation, centre) in poses.items()}
    centres_before = _ordered_centres(poses)
    reconstruction.update_point_3d_errors()
    reprojection_before = float(reconstruction.compute_mean_reprojection_error())

    tags, dropped = tags_from_fits(fits, sightings, poses, scale0)

    fixed_capture = min(frame_ids) if fixed_frame is None else fixed_frame
    problem, keep_alive = image_problem(reconstruction, frame_ids[fixed_capture])

    used_distances = add_tag_residuals(
        problem, keep_alive, reconstruction, frame_ids, tags, sizes, distances, corner_sigma_px
    )

    solver_options = pyceres.SolverOptions()
    solver_options.linear_solver_type = (
        pyceres.LinearSolverType.SPARSE_SCHUR
        if len(frame_ids) <= MAX_DIRECT_SOLVER_FRAMES
        else pyceres.LinearSolverType.ITERATIVE_SCHUR
    )
    solver_options.preconditioner_type = pyceres.PreconditionerType.SCHUR_JACOBI
    solver_options.max_num_iterations = max_iterations
    solver_options.num_threads = os.cpu_count() or 1
    summary = pyceres.SolverSummary()
    pyceres.solve(solver_options, problem, summary)
    # COLMAP's costs rotate by an unnormalised quaternion as if it were unit, so any length the
    # solve left it with acted as a per-frame scale; recorded, then normalised away.
    quaternion_deviation = 0.0
    for frame_id in set(frame_ids.values()):
        pose = reconstruction.frames[frame_id].rig_from_world.params
        norm = float(np.linalg.norm(pose[:4]))
        quaternion_deviation = max(quaternion_deviation, abs(norm - 1.0))
        pose[:4] /= norm
    del keep_alive, problem

    poses_after = frame_poses(reconstruction, frame_ids)
    centres_after = _ordered_centres(poses_after)
    reconstruction.update_point_3d_errors()
    reprojection_after = float(reconstruction.compute_mean_reprojection_error())
    tag_records, tag_rms, distance_records = tag_report_records(tags, poses_after, sizes, used_distances)
    scale_along = scale_along_walk(centres_before, centres_after)

    report.update({
        "initial_metres_per_unit": scale0,
        "fixed_frame": fixed_capture,
        "corner_sigma_px": corner_sigma_px,
        "size_sigma_m": sizes.sigma_m,
        "sightings_used": sum(len(t.sightings) for t in tags),
        "sightings_dropped": dropped,
        "tags": tag_records,
        "distances": distance_records,
        "tag_rms_px": tag_rms,
        "reprojection_error_px": {"before": reprojection_before, "after": reprojection_after},
        "scale_change_along_walk": scale_along,
        "max_quaternion_deviation": quaternion_deviation,
        "solver": {
            "termination": str(summary.termination_type),
            "iterations": int(summary.num_successful_steps + summary.num_unsuccessful_steps),
            "initial_cost": float(summary.initial_cost),
            "final_cost": float(summary.final_cost),
            "seconds": float(summary.total_time_in_seconds),
        },
    })
    report["rejected_because"] = _rejection(report, summary)
    return TagAdjustment(report)


def tags_from_fits(
    fits: Sequence[Any], sightings: Iterable[TagSighting], poses: Mapping[int, Pose], scale0: float = 1.0
) -> tuple[list[_Tag], int]:
    """Each fitted tag as parameter blocks, with its sightings that start within OUTLIER_PX of its
    square; and how many were dropped. `poses` are already in the units the tags will be solved in,
    `scale0` times the fits' units."""
    by_tag: dict[int, list[TagSighting]] = defaultdict(list)
    for sighting in sightings:
        by_tag[sighting.tag_id].append(sighting)
    tags: list[_Tag] = []
    dropped = 0
    for fit in fits:
        rotation = fit.rotation
        centre = scale0 * fit.centre
        kept: list[TagSighting] = []
        for sighting in by_tag[fit.tag_id]:
            world_from_rig, origin = poses[sighting.frame_id]
            bases = np.stack([_tangent_basis(b) for b in sighting.bearings])
            start_errors = _corner_errors(
                sighting.bearings, bases, world_from_rig.T, -world_from_rig.T @ origin, rotation, centre, fit.size_m
            )
            if np.median(np.linalg.norm(start_errors, axis=1)) / sighting.pixel_rad < OUTLIER_PX:
                kept.append(sighting)
        dropped += len(by_tag[fit.tag_id]) - len(kept)
        tags.append(
            _Tag(fit.tag_id, fit.size_m, _xyzw_from_matrix(rotation), centre.copy(), np.array([fit.size_m]), kept)
        )
    return tags, dropped


def add_tag_residuals(
    problem: Any,
    keep_alive: list[Any],
    reconstruction: Reconstruction,
    frame_ids: Mapping[int, int],
    tags: Sequence[_Tag],
    sizes: TagSizes,
    distances: Sequence[MeasuredDistance],
    corner_sigma_px: float,
) -> list[MeasuredDistance]:
    """Add the tags' corner, size and measured-distance residuals to a problem that already holds
    the frames' pose blocks; returns the distances used."""
    pyceres = _module("pyceres")
    quaternion = pyceres.EigenQuaternionManifold()
    weight = 1.0 / corner_sigma_px
    loss = pyceres.SoftLOneLoss(ROBUST_SCALE_PX / corner_sigma_px)
    keep_alive += [quaternion, loss]
    for tag in tags:
        problem.add_parameter_block(tag.rotation, 4, quaternion)
        problem.add_parameter_block(tag.centre, 3)
        problem.add_parameter_block(tag.size, 1)
        size_prior = numeric_cost(_size_prior(tag.measured_m, sizes.sigma_m), 1, [1])
        keep_alive.append(size_prior)
        problem.add_residual_block(size_prior, None, [tag.size])
        for sighting in tag.sightings:
            # The frame's pose block (quaternion xyzw, then translation), shared with its images.
            frame_pose = reconstruction.frames[frame_ids[sighting.frame_id]].rig_from_world.params
            keep_alive.append(frame_pose)
            bases = np.stack([_tangent_basis(b) for b in sighting.bearings])

            def corner_residuals(
                frame_pose: NDArray[np.float64],
                tag_q: NDArray[np.float64],
                tag_c: NDArray[np.float64],
                size: NDArray[np.float64],
                bearings: NDArray[np.float64] = sighting.bearings,
                bases: NDArray[np.float64] = bases,
                scale: float = weight / sighting.pixel_rad,
            ) -> NDArray[np.float64]:
                errors = _corner_errors(
                    bearings,
                    bases,
                    matrix_from_xyzw(frame_pose[:4]),
                    frame_pose[4:],
                    matrix_from_xyzw(tag_q),
                    tag_c,
                    size[0],
                )
                return (errors * scale).ravel()

            cost = numeric_cost(corner_residuals, 8, [7, 4, 3, 1])
            keep_alive.append(cost)
            problem.add_residual_block(cost, loss, [frame_pose, tag.rotation, tag.centre, tag.size])

    by_id = {tag.tag_id: tag for tag in tags}
    used_distances = [d for d in distances if d.tag_a in by_id and d.tag_b in by_id]
    for distance in used_distances:
        cost = numeric_cost(_distance_residual(distance), 1, [3, 3])
        keep_alive.append(cost)
        problem.add_residual_block(cost, None, [by_id[distance.tag_a].centre, by_id[distance.tag_b].centre])
    return used_distances


def tag_report_records(
    tags: Sequence[_Tag], poses_after: Mapping[int, Pose], sizes: TagSizes, used_distances: Sequence[MeasuredDistance]
) -> tuple[list[dict[str, Any]], float, list[dict[str, Any]]]:
    """Per tag, its adjusted square and how well its sightings fit it; the corners' RMS in pixels;
    and each measured distance against the adjusted one."""
    by_id = {tag.tag_id: tag for tag in tags}
    refits, refit_failed = fit_tags(
        [s for tag in tags for s in tag.sightings],
        poses_after,
        {t.tag_id: t.measured_m for t in tags},
        None,
        sizes.sigma_m,
    )
    refit_by_id = {fit.tag_id: fit for fit in refits}

    tag_records: list[dict[str, Any]] = []
    corner_errors_px: list[NDArray[np.float64]] = []
    for tag in tags:
        errors: list[NDArray[np.float64]] = []
        for sighting in tag.sightings:
            world_from_rig, origin = poses_after[sighting.frame_id]
            bases = np.stack([_tangent_basis(b) for b in sighting.bearings])
            corner = _corner_errors(
                sighting.bearings,
                bases,
                world_from_rig.T,
                -world_from_rig.T @ origin,
                matrix_from_xyzw(tag.rotation),
                tag.centre,
                float(tag.size[0]),
            )
            errors.append(np.asarray(np.linalg.norm(corner, axis=1) / sighting.pixel_rad, dtype=np.float64))
        tag_errors = np.concatenate(errors) if errors else np.zeros(0)
        corner_errors_px.append(tag_errors)
        refit = refit_by_id.get(tag.tag_id)
        tag_records.append({
            "tag_id": tag.tag_id,
            "measured_size_m": tag.measured_m,
            "adjusted_size_m": float(tag.size[0]),
            "centre": tag.centre.tolist(),
            "sightings": len(tag.sightings),
            "rms_px": float(np.sqrt((tag_errors**2).mean())) if tag_errors.size else None,
            "refit_scale": None if refit is None else refit.metres_per_unit,
            "refit_relative_sigma": None if refit is None else refit.log_sigma,
            "refit_failed": refit_failed.get(tag.tag_id),
        })
    all_errors = np.concatenate(corner_errors_px) if corner_errors_px else np.zeros(0)
    tag_rms = float(np.sqrt((all_errors**2).mean())) if all_errors.size else 0.0
    distance_records = [
        {
            "tag_a": d.tag_a,
            "tag_b": d.tag_b,
            "measured_m": d.metres,
            "adjusted_m": float(np.linalg.norm(by_id[d.tag_a].centre - by_id[d.tag_b].centre)),
        }
        for d in used_distances
    ]
    return tag_records, tag_rms, distance_records


def image_problem(reconstruction: Reconstruction, fixed_frame: int) -> tuple[Any, list[Any]]:
    """A Ceres problem with every image observation, as COLMAP's global bundle adjustment poses it,
    and the Python objects it points into.

    Points and frame poses are refined; intrinsics and each camera's pose in its rig are held, as
    they are in the reconstructor. One frame is held fixed, which pins the map's position and
    orientation but not its scale.

    COLMAP keeps a frame's pose as one block of seven (quaternion xyzw, translation), and pyceres
    offers no manifold for that pair, so each quaternion is held to unit length by a stiff residual
    instead, and normalised after the solve.
    """
    pyceres = _module("pyceres")
    pycolmap = _module("pycolmap")
    cost_functions = _module("pycolmap.cost_functions")

    problem = pyceres.Problem()
    keep_alive: list[Any] = []
    camera_params: dict[int, NDArray[np.float64]] = {}
    for camera_id, camera in reconstruction.cameras.items():
        params = camera.params
        camera_params[camera_id] = params
        keep_alive.append(params)
    points: dict[int, NDArray[np.float64]] = {}
    poses: dict[int, NDArray[np.float64]] = {}
    for image_id in reconstruction.reg_image_ids():
        image = reconstruction.images[image_id]
        frame = reconstruction.frames[image.frame_id]
        pose = poses.get(image.frame_id)
        if pose is None:
            pose = poses[image.frame_id] = frame.rig_from_world.params
            keep_alive.append(pose)
        rig = reconstruction.rigs[frame.rig_id]
        sensor = image.camera.sensor_id
        cam_from_rig = pycolmap.Rigid3d() if rig.is_ref_sensor(sensor) else rig.sensor_from_rig(sensor)
        model = image.camera.model
        params = camera_params[image.camera_id]
        for point2D in image.points2D:
            if not point2D.has_point3D():
                continue
            xyz = points.get(point2D.point3D_id)
            if xyz is None:
                xyz = points[point2D.point3D_id] = reconstruction.points3D[point2D.point3D_id].xyz
                keep_alive.append(xyz)
            cost = cost_functions.RigReprojErrorCost(model, point2D.xy, cam_from_rig)
            problem.add_residual_block(cost, None, [xyz, pose, params])
    for params in camera_params.values():
        if problem.has_parameter_block(params):
            problem.set_parameter_block_constant(params)
    for frame_id, pose in poses.items():
        if frame_id == fixed_frame:
            problem.set_parameter_block_constant(pose)
            continue
        unit = numeric_cost(_unit_quaternion, 1, [7])
        keep_alive.append(unit)
        problem.add_residual_block(unit, None, [pose])
    return problem, keep_alive


def _ordered_centres(poses: Mapping[int, Pose]) -> NDArray[np.float64]:
    return np.stack([poses[k][1] for k in sorted(poses)])


def scale_along_walk(before: NDArray[np.float64], after: NDArray[np.float64]) -> dict[str, Any]:
    """How much the adjustment stretched the map along the walk: the ratio of path lengths, after
    over before, over windows of SCALE_WINDOW_FRAMES frames."""
    ratios: list[float] = []
    for start in range(0, len(before) - SCALE_WINDOW_FRAMES + 1, SCALE_WINDOW_FRAMES):
        span = slice(start, start + SCALE_WINDOW_FRAMES)
        length_before = float(np.linalg.norm(np.diff(before[span], axis=0), axis=1).sum())
        length_after = float(np.linalg.norm(np.diff(after[span], axis=0), axis=1).sum())
        if length_before > 0:
            ratios.append(length_after / length_before)
    total_before = float(np.linalg.norm(np.diff(before, axis=0), axis=1).sum())
    total_after = float(np.linalg.norm(np.diff(after, axis=0), axis=1).sum())
    return {
        "overall": total_after / total_before if total_before > 0 else None,
        "window_frames": SCALE_WINDOW_FRAMES,
        "windows": ratios,
        "min": min(ratios) if ratios else None,
        "max": max(ratios) if ratios else None,
    }


def _rejection(report: Mapping[str, Any], summary: Any) -> str | None:
    termination = str(summary.termination_type)
    if "FAILURE" in termination or "USER_FAILURE" in termination:
        return f"the solve failed ({termination})"
    before = report["reprojection_error_px"]["before"]
    after = report["reprojection_error_px"]["after"]
    if before > 0 and after > before * (1 + MAX_REPROJECTION_RISE):
        return (
            f"it raised the images' reprojection error from {before:.3f} to {after:.3f} px: "
            "the tags pull against the images"
        )
    if report["max_quaternion_deviation"] > MAX_QUATERNION_DEVIATION:
        return f"a frame rotation drifted {report['max_quaternion_deviation']:.1e} from unit length during the solve"
    if report["tag_rms_px"] > MAX_TAG_RMS_PX:
        return f"the tags' corners sit {report['tag_rms_px']:.2f} px RMS from their squares"
    return None


def adjusted_frame_ids(reconstruction: Reconstruction) -> dict[int, int]:
    """Capture frame id -> COLMAP frame id, from the frame's image names (<rig>/<camera>/<frame id>.jpg)."""
    from pathlib import PurePosixPath

    frame_ids: dict[int, int] = {}
    for frame_id, frame in reconstruction.frames.items():
        if not frame.has_pose:
            continue
        for data_id in frame.data_ids:
            image = reconstruction.images[data_id.id]
            stem = PurePosixPath(image.name).stem
            if stem.isdigit():
                frame_ids[int(stem)] = frame_id
                break
    return frame_ids
