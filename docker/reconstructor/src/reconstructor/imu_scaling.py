"""Metric scale and true gravity for a map of a spherical capture that carries its own IMU.

A spherical video's map comes out in arbitrary units, levelled only by the assumption that the
sphere was held upright: an imported video has no poses, so its frames.csv is a made-up straight
line. An .insv's importer adds the camera's IMU and frame times (panorama.motion) beside frames.csv,
and panorama.imu_scale fits them against the finished map. When the fit passes its checks the map
is scaled to metres and turned so gravity is +y, about its origin -- so the first registered frame
stays the origin, as the map-frame contract requires.

Detectable drift alone does not refuse the scale. A good map with a good IMU fails the drift test
over a percent or two, and refusing left such a map with no scale at all. When the fit is sound and
its windows vary by no more than imu_scale.MAX_SCALE_VARIATION beyond their own errors, the one best
scale is applied and the variation is recorded (`imu_scale_variation`), to be corrected later
against a better ruler than the IMU where there is one.

With ReconstructionOptions.imu_refine_scale_drift (off by default: it can take hours), a map that
fails only the drift test has its keyframes refined against the IMU instead (`_refine`):
panorama.imu_refine solves them jointly with the accelerometer, so the scale is set locally, and
COLMAP's pose-prior bundle adjustment then carries the refined positions into the map with its
points. That runs on a copy, which replaces the map only if the images agree with it (`_judge`);
otherwise the one scale is applied. Only a drift failure is refined: on a synthetic walk whose map
did not drift, refinement made its scale worse (0.2% to ~2% per window, the IMU's own noise), so a
map that passes is not touched.

Either way the full report is written beside the model (imu_scale.json) and the headline numbers
land in the metrics, so a map that was not scaled says why. A failed fit or refinement never fails
the reconstruction: the map is as good as it would be without an IMU.
"""

from __future__ import annotations

import json
import math
import time
from collections import Counter
from itertools import combinations
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from panorama import imu_refine, imu_scale
from panorama.motion import MOTION_MEMBER, Motion, read_motion
from pycolmap import (
    BundleAdjustmentConfig,
    BundleAdjustmentOptions,
    PosePrior,
    PosePriorBundleAdjustmentOptions,
    PosePriorCoordinateSystem,
    Reconstruction,
    Rigid3d,
    Rotation3d,
    SensorType,
    Sim3d,
    create_pose_prior_bundle_adjuster,
    data_t,
    sensor_t,
)
from scipy.spatial.transform import Rotation

from .metrics_builder import MetricsBuilder

REPORT_FILE = "imu_scale.json"

# Refinement: graph, then bundle adjustment, this many times; the second round starts from a map
# whose points already follow the first round's poses, so its edges describe the refined shape.
REFINE_ROUNDS = 2
# A position prior is never held tighter than this, whatever the graph's own error says: the graph
# does not see the points, and a prior far tighter than the images can judge would only hide it.
PRIOR_FLOOR_M = 0.05
BA_MAX_ITERATIONS = 50
# Bundle adjustment reports no progress, so its wall clock is capped well inside the lease timeout
# (30 min, docker/lease-server). The map's pre-refinement BA ran ~2 s an iteration on 2M observations.
BA_MAX_SECONDS = 600.0
# Acceptance: the images must agree with the refined map. Reprojection error may rise only a little
# (the drifted map minimised it without the IMU), and the bundle adjustment, free to move every
# pose and point, must have stayed with the IMU's positions rather than pulled back to the drift.
MAX_REPROJECTION_RISE = 1.10  # times the map's own mean reprojection error
MAX_REPROJECTION_RISE_PX = 0.10  # ... plus this much
MAX_PRIOR_DEVIATION_SIGMA = 3.0  # median over keyframes of |BA - graph| / prior sigma
MAX_VALIDATION_SCALE_ERROR = 0.03  # imu_scale's scale on the refined map, against 1


Keyframe = tuple[str, int, Rigid3d]


def scale_from_imu(
    reconstruction: Reconstruction,
    registered: list[Keyframe],
    capture_path: Path,
    output_path: Path,
    metrics: MetricsBuilder,
    capture_from_rig: NDArray[np.float64] | None = None,
    *,
    refine_drift: bool = False,
) -> Reconstruction:
    """Fit and, if the fit is sound, apply the IMU's scale and gravity; returns the map to keep.

    `registered` is (rig id, frame id, rig_from_world) per registered frame, as the map now stands.
    `capture_from_rig` takes its rig axes to the stored frames' (its layout's first view), needed for
    a capture whose frames were levelled as they were stitched, whose rotations are then turned back
    to the camera body's before the gyro is synced to them.
    Only a single-rig capture is fitted: one sphere, one IMU. A plain fit scales `reconstruction`
    in place and returns it; a refinement returns a new map and leaves `reconstruction` as it was.
    """
    rig_ids = {rig_id for rig_id, _, _ in registered}
    if len(rig_ids) != 1:
        return reconstruction
    (rig_id,) = rig_ids
    motion_path = capture_path / rig_id / MOTION_MEMBER
    if not motion_path.is_file():
        return reconstruction

    try:
        motion = read_motion(motion_path)
        keys = _keyframes(motion, registered, capture_from_rig)
        report, sim3 = imu_scale.fit(keys, motion.imu)
    except Exception as error:  # noqa: BLE001 — any failure leaves the map unscaled, never fails the job
        reason = f"the fit could not run: {error}"
        print(f"IMU scale: {reason}")
        metrics.metrics.imu_scale_applied = False
        metrics.metrics.imu_scale_rejected_because = reason
        _write_report(output_path, {"applied": False, "rejected_because": reason})
        return reconstruction

    reason = imu_scale.rejection(report)
    # Drift is about the map's shape: refining is for a map that every check on the IMU itself passes.
    sound = imu_scale.rejection({**report, "drift_p_value": math.nan}) is None
    drifts = sound and report["drift_p_value"] < imu_scale.MIN_DRIFT_P_VALUE
    variation = report["scale_variation"]
    kept = reconstruction
    refined: Reconstruction | None = None
    refinement: dict[str, Any] | None = None
    if drifts and refine_drift:
        refined, refinement = _refine(reconstruction, rig_id, motion, report, sim3, capture_from_rig)
    if refined is not None:
        kept, reason = refined, None
    applied = reason is None
    if applied and refined is None:
        reconstruction.transform(_sim3d(float(sim3["scale"]), np.asarray(sim3["R"], dtype=np.float64)))
    print(
        f"IMU scale: {report['scale']:.4f} +- {report['scale_sigma']:.4f} m per map unit, "
        + (("refined against the IMU" if refined is not None else "applied") if applied else f"not applied: {reason}")
        + (f"; it varies by {100 * variation:.1f}% along the walk" if variation is not None else "")
    )

    m = metrics.metrics
    m.imu_scale_applied = applied
    m.imu_scale_rejected_because = reason
    m.imu_scale_variation = variation
    m.imu_scale_m_per_unit = float(report["scale"])
    m.imu_scale_sigma_m_per_unit = float(report["scale_sigma"])
    m.imu_sync_residual_deg = float(report["sync"]["residual_deg_median"])
    m.imu_free_gravity_mps2 = float(report["free_gravity_norm_mps2"])
    p_value = float(report["drift_p_value"])
    m.imu_scale_drift_p_value = None if math.isnan(p_value) else p_value
    _write_report(
        output_path,
        {**report, "sim3": sim3, "applied": applied, "rejected_because": reason, "vi_refinement": refinement},
    )
    return kept


# --- visual-inertial refinement --------------------------------------------------------------------


def _refine(
    reconstruction: Reconstruction,
    rig_id: str,
    motion: Motion,
    report: dict[str, Any],
    sim3: dict[str, Any],
    capture_from_rig: NDArray[np.float64] | None,
) -> tuple[Reconstruction | None, dict[str, Any]]:
    """The map refined against the IMU, or None with the reason it was not accepted."""
    started = time.monotonic()
    out: dict[str, Any] = {"applied": False, "rounds": []}
    try:
        work = Reconstruction(reconstruction)  # a deep copy: the original stays the fallback
        reprojection_before = float(work.compute_mean_reprojection_error())
        work.transform(_sim3d(float(sim3["scale"]), np.asarray(sim3["R"], dtype=np.float64)))
        sync = imu_scale.Sync(
            offset_s=float(report["sync"]["offset_s"]),
            cam_from_imu=Rotation.from_matrix(np.asarray(report["sync"]["cam_from_imu"], dtype=np.float64)),
            gyro_bias=np.radians(np.asarray(report["sync"]["gyro_bias_deg_s"], dtype=np.float64)),
            residual_deg=np.zeros(0),
        )
        accel_bias = np.asarray(report["accel_bias_mps2"], dtype=np.float64)
        deviation: NDArray[np.float64] = np.zeros(0)
        for _round in range(REFINE_ROUNDS):
            registered = _registered(work, rig_id)
            keys = _keyframes(motion, registered, capture_from_rig)
            frame_ids = [frame_id for _, frame_id, _ in sorted(registered, key=lambda entry: entry[1])]
            observers = _observing_keyframes(work, frame_ids)
            graph = imu_refine.refine(keys, motion.imu, sync, accel_bias, _covisible(observers))
            body_turns = _body_turns(motion, np.array(frame_ids, dtype=np.int64), capture_from_rig)
            _warp(work, frame_ids, keys, graph, observers, body_turns)
            sigma = np.maximum(graph.position_sigma_m, PRIOR_FLOOR_M)
            ba = _bundle_adjust(work, frame_ids, graph.position, sigma)
            adjusted = _keyframes(motion, _registered(work, rig_id), capture_from_rig).position
            deviation = np.linalg.norm(adjusted - graph.position, axis=1) / sigma
            out["rounds"].append({
                "graph": graph.report,
                "bundle_adjustment": ba,
                "prior_deviation_sigma": {"median": float(np.median(deviation)), "max": float(np.max(deviation))},
            })
            sync = imu_scale.Sync(sync.offset_s, sync.cam_from_imu, graph.gyro_bias, sync.residual_deg)
            accel_bias = graph.accel_bias
        _recentre(work, rig_id)
        validation, _ = imu_scale.fit(_keyframes(motion, _registered(work, rig_id), capture_from_rig), motion.imu)
        reprojection_after = float(work.compute_mean_reprojection_error())
        out |= {
            "reprojection_error_px": {"before": reprojection_before, "after": reprojection_after},
            "validation": {k: validation[k] for k in ("scale", "scale_sigma", "drift_p_value", "windows", "sync")},
        }
        out["rejected_because"] = _judge(reprojection_before, reprojection_after, deviation, validation)
    except Exception as error:  # noqa: BLE001 — a failed refinement leaves the map as it was
        out["rejected_because"] = f"it could not run: {error}"
        work = None
    out["seconds"] = time.monotonic() - started
    out["applied"] = out["rejected_because"] is None
    print(f"IMU refinement: {'applied' if out['applied'] else 'not applied: ' + out['rejected_because']}")
    return (work if out["applied"] else None), out


def _judge(
    reprojection_before: float,
    reprojection_after: float,
    deviation: NDArray[np.float64],
    validation: dict[str, Any],
) -> str | None:
    """Why the refined map should not replace the original, or None.

    The two image-side checks are the real tests. Refitting imu_scale to the refined map is not:
    the map has just been fitted to the same IMU, so its drift test passes almost by construction
    (a synthetic refinement that left 20% scale errors still scored p = 0.96). It is kept only as a
    sanity check that nothing came apart -- the sync, gravity and an overall scale of ~1.
    """
    limit = reprojection_before * MAX_REPROJECTION_RISE + MAX_REPROJECTION_RISE_PX
    if not reprojection_after <= limit:
        return f"mean reprojection error rose from {reprojection_before:.3f} to {reprojection_after:.3f} px"
    median_deviation = float(np.median(deviation))
    if median_deviation > MAX_PRIOR_DEVIATION_SIGMA:
        return (
            f"the images pulled the keyframes {median_deviation:.1f} sigma (median) from the IMU's positions: "
            "they support the map's own scale over the IMU's"
        )
    sanity = imu_scale.rejection({**validation, "drift_p_value": math.nan})
    if sanity is not None:
        return f"the refined map no longer fits the IMU: {sanity}"
    if abs(float(validation["scale"]) - 1.0) > MAX_VALIDATION_SCALE_ERROR:
        return f"the refined map's overall scale is {validation['scale']:.4f} m per metre"
    return None


def _bundle_adjust(
    reconstruction: Reconstruction, frame_ids: list[int], position: NDArray[np.float64], sigma: NDArray[np.float64]
) -> dict[str, Any]:
    """Points and poses together, each keyframe held towards `position` by a prior of `sigma`.

    The rendered views' intrinsics and their layout in the rig are exact, so neither is refined.
    """
    by_frame = {frame_id: index for index, frame_id in enumerate(frame_ids)}
    priors: list[PosePrior] = []
    seen: set[int] = set()
    for image_id, image in reconstruction.images.items():
        if not image.has_pose:
            continue
        frame_id = _frame_timestamp(image.name)
        index = by_frame.get(frame_id)
        if index is None or frame_id in seen or image.frame.rig.ref_sensor_id.id != image.camera_id:
            continue
        seen.add(frame_id)
        priors.append(
            PosePrior(
                position=position[index].reshape(3, 1),
                position_covariance=(sigma[index] ** 2) * np.eye(3),
                coordinate_system=PosePriorCoordinateSystem.CARTESIAN,
                corr_data_id=data_t(sensor_t(SensorType.CAMERA, image.camera_id), image_id),
            )
        )
    options = BundleAdjustmentOptions()
    options.refine_sensor_from_rig = False
    options.refine_focal_length = False
    options.refine_principal_point = False
    options.refine_extra_params = False
    options.print_summary = False
    options.ceres.solver_options.max_num_iterations = BA_MAX_ITERATIONS
    options.ceres.solver_options.max_solver_time_in_seconds = BA_MAX_SECONDS
    config = BundleAdjustmentConfig()
    for image_id in reconstruction.reg_image_ids():
        config.add_image(image_id)
    for camera_id in reconstruction.cameras:
        config.set_constant_cam_intrinsics(camera_id)
    for rig_id in reconstruction.rigs:
        for sensor in reconstruction.rig(rig_id).non_ref_sensors:
            config.set_constant_sensor_from_rig_pose(sensor)
    started = time.monotonic()
    adjuster = create_pose_prior_bundle_adjuster(
        options, PosePriorBundleAdjustmentOptions(), config, priors, reconstruction
    )
    summary = adjuster.solve()
    return {
        "priors": len(priors),
        "seconds": time.monotonic() - started,
        "termination": str(getattr(summary, "termination_type", summary)),
    }


def _warp(
    reconstruction: Reconstruction,
    frame_ids: list[int],
    keys: imu_scale.Keyframes,
    graph: imu_refine.Refined,
    observers: dict[int, list[int]],
    body_turns: Rotation | None,
) -> None:
    """Move every keyframe to the graph's pose, and every point with the keyframes that see it.

    A point follows each observing keyframe's own Sim(3) -- its turn, its move and its local scale
    -- averaged over them, so the bundle adjustment starts near the refined map rather than having
    to haul 300k points metres along a drifted walk. The keyframes are the camera body's; `body_turns`
    takes them back to the levelled frames the map holds.
    """
    turn = graph.world_from_cam * keys.world_from_cam.inv()  # world_new <- world_old, per keyframe
    point_ids = list(observers)
    counts = np.array([len(observers[p]) for p in point_ids])
    owner = np.repeat(np.arange(len(point_ids)), counts)  # one row per (point, observing keyframe)
    keyframe = np.concatenate([observers[p] for p in point_ids]).astype(np.intp)
    old = np.array([reconstruction.points3D[p].xyz for p in point_ids], dtype=np.float64)
    moved = graph.position[keyframe] + graph.scale[keyframe, None] * turn[keyframe].apply(
        old[owner] - keys.position[keyframe]
    )
    total = np.zeros_like(old)
    np.add.at(total, owner, moved)
    for point_id, xyz in zip(point_ids, total / counts[:, None], strict=True):
        reconstruction.points3D[point_id].xyz = xyz
    by_frame = {frame_id: index for index, frame_id in enumerate(frame_ids)}
    for frame in reconstruction.frames.values():
        if not frame.has_pose:
            continue
        index = by_frame.get(_frame_of(reconstruction, frame))
        if index is None:
            continue
        world_from_cam = graph.world_from_cam[index]
        cam_from_world = (world_from_cam if body_turns is None else world_from_cam * body_turns[index]).inv()
        frame.rig_from_world = Rigid3d(
            Rotation3d(cam_from_world.as_quat()), -cam_from_world.apply(graph.position[index])
        )


def _observing_keyframes(reconstruction: Reconstruction, frame_ids: list[int]) -> dict[int, list[int]]:
    """Per point, the keyframes (indices into `frame_ids`) whose views observe it."""
    by_frame = {frame_id: index for index, frame_id in enumerate(frame_ids)}
    keyframe_of_image = {
        image_id: by_frame[_frame_timestamp(image.name)]
        for image_id, image in reconstruction.images.items()
        if image.has_pose and _frame_timestamp(image.name) in by_frame
    }
    observers: dict[int, list[int]] = {}
    for point_id, point in reconstruction.points3D.items():
        seen = {keyframe_of_image[e.image_id] for e in point.track.elements if e.image_id in keyframe_of_image}
        if seen:
            observers[point_id] = sorted(seen)
    return observers


def _covisible(observers: dict[int, list[int]]) -> NDArray[np.int64]:
    """(i, j, shared points) for every pair of keyframes that see a point in common."""
    shared: Counter[tuple[int, int]] = Counter()
    for keyframes in observers.values():
        shared.update(combinations(keyframes, 2))
    if not shared:
        return np.zeros((0, 3), dtype=np.int64)
    return np.array([(i, j, count) for (i, j), count in shared.items()], dtype=np.int64)


def _recentre(reconstruction: Reconstruction, rig_id: str) -> None:
    """Put the first registered frame back on the origin, as the map-frame contract requires: the
    bundle adjustment holds it only as firmly as its prior."""
    first = min(_registered(reconstruction, rig_id), key=lambda entry: entry[1])[2]
    centre = -first.rotation.matrix().T @ first.translation
    reconstruction.transform(Sim3d(np.concatenate([np.eye(3), -centre.reshape(3, 1)], axis=1)))


# --- shared ------------------------------------------------------------------------------------------


def _body_turns(
    motion: Motion, frame_ids: NDArray[np.int64], capture_from_rig: NDArray[np.float64] | None
) -> Rotation | None:
    if motion.frame_turns is None:
        return None
    if capture_from_rig is None:
        raise ValueError("the frames were levelled and the rig's direction in them is not known")
    return imu_scale.body_turns(motion, frame_ids, capture_from_rig)


def _keyframes(
    motion: Motion, registered: list[Keyframe], capture_from_rig: NDArray[np.float64] | None
) -> imu_scale.Keyframes:
    frame_ids = np.array([frame_id for _, frame_id, _ in registered], dtype=np.int64)
    world_from_rig = np.stack([pose.rotation.matrix().T for _, _, pose in registered])
    positions = np.stack([
        -matrix @ pose.translation for matrix, (_, _, pose) in zip(world_from_rig, registered, strict=True)
    ])
    rotations = Rotation.from_matrix(world_from_rig)
    body_turns = _body_turns(motion, frame_ids, capture_from_rig)
    if body_turns is not None:
        rotations = rotations * body_turns.inv()
    return imu_scale.keyframes(motion, frame_ids, positions, rotations)


def _registered(reconstruction: Reconstruction, rig_id: str) -> list[Keyframe]:
    """(rig id, frame id, rig_from_world) per registered frame, read from the map's images: each
    image is named <rig>/<camera>/<frame id>.jpg, and its frame carries the rig's pose."""
    found: dict[int, Keyframe] = {}
    for image in reconstruction.images.values():
        if image.has_pose and image.name.startswith(f"{rig_id}/"):
            frame_id = _frame_timestamp(image.name)
            if frame_id not in found:
                found[frame_id] = (rig_id, frame_id, image.frame.rig_from_world)
    return [found[frame_id] for frame_id in sorted(found)]


def _frame_of(reconstruction: Reconstruction, frame: Any) -> int | None:
    """A frame's capture timestamp, through any one of its images."""
    for data_id in frame.data_ids:
        if data_id.sensor_id.type == SensorType.CAMERA and data_id.id in reconstruction.images:
            return _frame_timestamp(reconstruction.images[data_id.id].name)
    return None


def _frame_timestamp(image_name: str) -> int:
    return int(Path(image_name).stem)


def _sim3d(scale: float, rotation: NDArray[np.float64]) -> Sim3d:
    """About the origin, in the 3x4 form [scale * R | 0] the map-frame alignment also builds."""
    return Sim3d(np.concatenate([scale * rotation, np.zeros((3, 1))], axis=1))


def _write_report(output_path: Path, report: dict[str, Any]) -> None:
    (output_path / REPORT_FILE).write_text(json.dumps(report, indent=2, default=float))
