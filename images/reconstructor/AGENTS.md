# images/reconstructor/

## What this is

The reconstructor is a single-process GPU worker that turns capture sessions into sparse 3D maps.

## Constraints

**Priors-on in pair gen, priors-off in BA for multi-camera rigs.** Position priors travel two paths through the reconstructor with very different sensitivity to VIO drift. **Pair generation** uses priors to *choose candidate pairs* (the sequential source measures the along-trajectory distance between frames from `frame_poses[*].translation`); two-view geometric verification then filters those candidates, so bidirectional drift of a few meters costs only a handful of cheaply-rejected pair tests. **Bundle adjustment** uses priors as a quadratic `PosePrior` loss, so N-meter drift in the priors injects N-meter errors into global geometry — hence priors-off for multi-camera captures. The split: multi-camera captures (any rig with more than one camera) run **priors-off in BA** — the stereo baseline anchors metric scale, `PosePrior` rows are written to the database but left unconsumed (`use_prior_position` is false), and rig refinement stays off so `sensor_from_rig` keeps its rig-config values and the 7-DOF gauge can't dissolve baseline-supplied scale — but **priors-on in pair gen**: `frame_poses[*].translation` is populated from `frames.csv` and consumed by the sequential pair source. Monocular captures run priors-on in both paths: position priors are the only metric-scale and absolute-pose source for BA, and the sequential source consumes the same translations. The BA gate is `incremental_pipeline_options.use_prior_position = not is_multi_camera_capture` (`options_builder.py`); `stages/verify_geometry.py`'s `write_pose_prior` site writes the rows for every rig's reference camera unconditionally. The structural decision is computed by the reconstructor from `Rig.is_multi_camera` — there is no API-side default and no `ReconstructionOptions` toggle.

**Eviction preempts; it does not fail.** The 55 s SIGTERM drain budget (`SIGTERM_DRAIN_TIMEOUT_SECONDS`) sits inside the orchestrator's 60 s stop budget (`RECONSTRUCTOR_STOP_TIMEOUT_S`).

**The incremental-pipeline controller drops Ceres linear-solver knobs.** `IncrementalPipelineOptions::GlobalBundleAdjustment()` (`colmap/controllers/incremental_pipeline.cc:159-233`, verified at COLMAP SHA `dec2ec4b4daa53f51cbe0d25edb28bcd2c164718`) returns a fresh `BundleAdjustmentOptions` populated from `IncrementalPipelineOptions` fields. The set of fields it copies includes the refine_* booleans, the per-call iter caps, the function tolerances, and `ba_use_gpu`. It does **not** copy `linear_solver_type`, `preconditioner_type`, or `auto_select_solver_type` -- those defaults stay as constructed (`auto_select_solver_type = true`, which at our scale resolves to `SUITE_SPARSE`). There is no Python-side path through `pycolmap.incremental_mapping()` to override the linear-solver choice for global BA. The `OptionManager` indirection that the COLMAP CLI uses to inject these is not exposed in the pybind11 surface for `incremental_mapping`.

**cuDSS / GPU BA is equivalent to SuiteSparse at our problem size.** A custom pycolmap wheel built against Ceres+cuDSS, measured on capture `68cd9dfd` (n=318 cameras, RTX 4080), produced no measurable wall-clock improvement vs. SuiteSparse — not worth building; re-open only if problem size grows by an order of magnitude.

**GLOMAP cannot replace incremental SfM for our use case.** As of the pinned pycolmap 4.0.4, `pycolmap.global_mapping()` (the GLOMAP entry point) does not apply pose-prior position residuals during its bundle-adjustment stage. Priors are only fed into rotation averaging (`colmap/sfm/global_mapper.cc:113-122`); the BA stage calls plain `RunBundleAdjustment` without prior residuals (`global_mapper.cc:324-325, 360-361` contain TODOs explicitly noting this is unimplemented). For ARFoundation mono captures, priors are the only thing pinning scale and absolute pose, so a GLOMAP run would float the entire reconstruction during BA. Incremental SfM is the only viable path while GLOMAP lacks priors-in-BA support.

**Rig refinement is disabled throughout.** A final standalone `bundle_adjustment` with rig refinement re-enabled against the converged geometry is deliberately not run: on large captures it exceeds the lease timeout (over 30 minutes, no progress callback).

**`mapper.ba_global_ignore_redundant_points3D = True`.** Activates only when the reconstruction has at least 10 registered frames (COLMAP-side gate).

**`ba_global_max_refinements` is hardcoded at 3.** Three refinements buy the outlier-discovery a multi-refinement schedule provides per global-BA event at a known ~20% wall-time cost that we accept on every run.

**Per-frame pose uncertainty (Mahalanobis pair gating) is deliberately not pursued.** The ZED SDK only computes `Pose.pose_covariance()` when `PositionalTrackingParameters.enable_area_memory = False`; the capture tool's zed actor (placeframe-capture-tool repo) inherits the SDK default `True` so the field reads zero. Disabling area memory imposes unbounded VIO drift — Jinyu et al. (Sensors 2022, indoor ZED 2 benchmark with loop closure disabled) measured 1.0% translational drift over a 145 m corridor, 5.5% over an 84 m hallway, and 40% over a 514 m outdoor walk, with rotational error dominating the failure mode. ARFoundation exposes no covariance at any layer (no ARKit, no ARCore numeric uncertainty). No published end-to-end pipeline feeds per-frame VIO covariance into COLMAP BA or a pre-BA pair gate. If revisited, the integration point is COLMAP's existing `PosePrior.position_covariance` (per-image 3×3, ingested by `pose_prior_mapper`), not a hand-rolled pair-time gate.

**`deterministic_seed` is the single reproducibility knob.** BA thread scheduling varies between runs, so reruns drift despite a pinned seed. The two generators are independent in 4.0.4 — pycolmap never reads numpy's global state (verified: a fixed `set_random_seed` reproduces `synthesize_dataset` output identically whatever numpy's global seed is). The pinned pycolmap 4.0.4 also exports `set_random_seed` at its public surface (`from pycolmap import set_random_seed` typechecks), so the private path is a historical shape rather than a necessity.

### Map gravity accuracy

Per-frame angular error from the SDK at typical capture conditions:

| Source                                                                                | Typical per-frame gravity error                   |
|---|---|---|
| ARFoundation (ARCore / ARKit)                                                         | 0.5--1° after warm-up, worse for first few seconds |
| ZED X with `enable_imu_fusion=True` (zed actor in placeframe-capture-tool)        | <0.5°                                              |

### The reconstruction-quality metrics are diagnostics, not gates

Treat every emitted metric as a per-capture diagnostic, never as a ship/no-ship gate. The one physical-world signal available without invoking the localizer is a *necessary* condition, not a sufficient one: a consecutive-keyframe center-to-center distance implying a sustained speed above the ~2.5 m/s indoor-handheld ceiling is a BA local-minimum teleport (healthy captures peak near 1.5 m/s; degenerate ones spike to 5–17 m/s).

### Retrieval is the verification-resistant pair source

A wrong **sequential** pair is wrong because the two frames look at unrelated scene (temporal/trajectory adjacency broke down); unrelated scene does not fit a coherent two-view geometry, so RANSAC rejects it cheaply. These sources' errors are self-rejecting. A wrong **retrieval** pair is wrong because of *visual aliasing*: two different places that look alike — repeated office decor, or a dark exposure-collapsed frame whose global descriptor degenerates to gross layout and matches a bright hallway elsewhere. Aliased pairs carry high inlier counts and fit coherent two-view geometries; they are geometrically self-consistent and survive every per-pair threshold that does not also kill genuine wide-baseline loop closures. Retrieval's errors are verification-resistant.

## See also

- `stages/AGENTS.md` -- the pipeline stage modules: their upstream-behavior constraints and pragma notes.
- `images/AGENTS.md` -- stack-level debugging gotchas, including the `sfm_model/`-presence recovery hazard.
- `images/lease-server/AGENTS.md` -- the lifecycle law (fencing, refusal channel, heartbeat/timeout, error budget, reaper). The state machine itself is `images/lease-server/src/routers/leases.py`.
- `packages/python/core/src/placeframe_core/reconstruction_options.py` and `reconstruction_metrics.py` -- the shared option / metric schema. The reconstructor reads options, writes metrics; both flow through the row's `manifest` column.
