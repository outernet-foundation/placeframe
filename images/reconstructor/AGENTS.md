# images/reconstructor/

## What this is

The reconstructor is a single-process GPU worker that converts capture sessions into sparse 3D maps.

## Constraints

- **Pair generation uses priors to *choose candidate pairs*** — the sequential pair source measures the along-trajectory distance between frames from `frame_poses[*].translation`. Two-view geometric verification then filters those candidates. Bidirectional drift of a few meters therefore causes only a few cheaply-rejected pair tests.
- **BA uses priors as a quadratic `PosePrior` loss** — N-meter drift in the priors introduces N-meter errors into global geometry.
- **Multi-camera captures (any rig with more than one camera) run priors-off in BA** — the stereo baseline anchors metric scale. `colmap_database.py` writes `PosePrior` rows to the database, but BA does not consume the rows (`use_prior_position` is false). Rig refinement stays off, so `sensor_from_rig` keeps its rig-config values. The 7-DOF gauge therefore cannot remove baseline-supplied scale.
- **Multi-camera captures run priors-on in pair generation** — the reconstructor populates `frame_poses[*].translation` from `frames.csv`, and the sequential pair source consumes the translations.
- **Monocular captures run priors-on in both paths** — position priors are the only metric-scale and absolute-pose source for BA. The sequential pair source consumes the same translations.
- **The BA gate is `incremental_pipeline_options.use_prior_position = not is_multi_camera_capture`** (`options_builder.py`).
- **`colmap_database.py`'s `write_pose_prior` site (line 57) writes the `PosePrior` rows for every rig's reference camera unconditionally.**
- **The reconstructor computes the structural decision from `Rig.is_multi_camera`** — there is no API-side default and no `ReconstructionOptions` toggle.
- **Eviction preempts; eviction does not fail.** The 55 s SIGTERM drain budget (`SIGTERM_DRAIN_TIMEOUT_SECONDS`) fits within the orchestrator's 60 s stop budget (`RECONSTRUCTOR_STOP_TIMEOUT_S`).
- **A paused refusal or a stopping worker aborts compute within about one item** — the per-item check `raise_if_cancelled` (`progress_publisher.py`), distinct from the shard-boundary lost check (`raise_if_lease_lost`).
- **The incremental-pipeline controller drops the Ceres linear-solver fields.** `IncrementalPipelineOptions::GlobalBundleAdjustment()` (`colmap/controllers/incremental_pipeline.cc:159-233`, verified at COLMAP SHA `dec2ec4b4daa53f51cbe0d25edb28bcd2c164718`) returns a fresh `BundleAdjustmentOptions` populated from `IncrementalPipelineOptions` fields. The set of fields the function copies includes the refine_* booleans, the per-call iter caps, the function tolerances, and `ba_use_gpu`. The function does **not** copy `linear_solver_type`, `preconditioner_type`, or `auto_select_solver_type` -- those defaults keep their constructed values (`auto_select_solver_type = true`, which at our scale resolves to `SUITE_SPARSE`).
- **There is no Python-side path through `pycolmap.incremental_mapping()` to override the linear-solver choice for global BA.** The pybind11 surface for `incremental_mapping` does not expose the `OptionManager` indirection that the COLMAP CLI uses to inject the linear-solver fields.
- **cuDSS / GPU BA is equivalent to SuiteSparse at our problem size.** A custom pycolmap wheel built against Ceres+cuDSS, measured on capture `68cd9dfd` (n=318 cameras, RTX 4080), produced no measurable wall-clock improvement vs. SuiteSparse. The wheel is not worth building; re-open the question only if problem size grows by an order of magnitude.
- **GLOMAP cannot replace incremental SfM for our use case.** As of the pinned pycolmap 4.0.4, `pycolmap.global_mapping()` (the GLOMAP entry point) does not apply pose-prior position residuals during its BA stage. GLOMAP feeds priors only into rotation averaging (`colmap/sfm/global_mapper.cc:113-122`). The BA stage calls plain `RunBundleAdjustment` without prior residuals (`global_mapper.cc:324-325, 360-361` contain TODOs explicitly noting that applying pose-prior position residuals is unimplemented).
- **For ARFoundation monocular captures, priors are the only source of scale and absolute pose. A GLOMAP run would therefore leave the entire reconstruction unconstrained during BA.**
- **Rig refinement is disabled throughout.** The reconstructor deliberately does not run a final standalone `bundle_adjustment` with rig refinement re-enabled against the converged geometry: on large captures the run exceeds the lease timeout (over 30 minutes, no progress callback).
- **`mapper.ba_global_ignore_redundant_points3D = True`.** The setting takes effect only when the reconstruction has at least 10 registered frames (COLMAP-side gate).
- **`ba_global_max_refinements` is hardcoded at 3.** Three refinements give the outlier-discovery a multi-refinement schedule provides per global-BA event at a known ~20% wall-time cost. We accept the cost on every run.
- **We deliberately do not pursue per-frame pose uncertainty (Mahalanobis pair gating).** The ZED SDK only computes `Pose.pose_covariance()` when `PositionalTrackingParameters.enable_area_memory = False`. The capture tool's zed actor (placeframe-capture-tool repo) inherits the SDK default `True` so the field returns zero.
- **Disabling area memory imposes unbounded VIO drift** — Jinyu et al. (Sensors 2022, indoor ZED 2 benchmark with loop closure disabled) measured 1.0% translational drift over a 145 m corridor, 5.5% over an 84 m hallway, and 40% over a 514 m outdoor walk. Rotational error dominates the failure mode.
- **ARFoundation exposes no covariance at any layer** (no ARKit, no ARCore numeric uncertainty).
- **No published end-to-end pipeline feeds per-frame VIO covariance into COLMAP BA or a pre-BA pair gate.**
- **If we revisit per-frame pose uncertainty, the integration point is COLMAP's existing `PosePrior.position_covariance`** (per-image 3×3, ingested by `pose_prior_mapper`), not a custom pair-time gate.
- **`deterministic_seed` is the single reproducibility setting.** BA thread scheduling varies between runs. Reruns therefore drift despite a pinned seed.
- **The two generators are independent in 4.0.4** — pycolmap never reads numpy's global state (verified: a fixed `set_random_seed` reproduces `synthesize_dataset` output identically regardless of numpy's global seed).
- **The pinned pycolmap 4.0.4 also exports `set_random_seed` at its public surface** (`from pycolmap import set_random_seed` typechecks). The private path is therefore a historical shape rather than a necessity.

### Map gravity accuracy

Per-frame angular error from the SDK at typical capture conditions:

| Source                                                                                | Typical per-frame gravity error                   |
|---|---|---|
| ARFoundation (ARCore / ARKit)                                                         | 0.5--1° after warm-up, worse for first few seconds |
| ZED X with `enable_imu_fusion=True` (zed actor in placeframe-capture-tool)        | <0.5°                                              |

### The reconstruction-quality metrics are diagnostics, not gates

- The one physical-world signal available without invoking the localizer is a *necessary* condition, not a sufficient one: a consecutive-keyframe center-to-center distance implying a sustained speed above the ~2.5 m/s indoor-handheld ceiling is a BA local-minimum teleport. Healthy captures peak near 1.5 m/s. Degenerate captures spike to 5–17 m/s.

### Retrieval is the verification-resistant pair source

- A wrong **sequential** pair is wrong because the two frames look at unrelated scene (temporal/trajectory adjacency failed). Unrelated scene does not fit a coherent two-view geometry, so RANSAC rejects the pair cheaply.
- A wrong **retrieval** pair is wrong because of *visual aliasing*: two different places that look alike — repeated office decor, or a dark exposure-collapsed frame whose global descriptor degenerates to gross layout and matches a bright hallway elsewhere.
- Aliased pairs have high inlier counts and fit coherent two-view geometries. Aliased pairs are geometrically self-consistent and pass every per-pair threshold that does not also reject genuine wide-baseline loop closures.

## See also

- `stages/AGENTS.md` -- the pipeline stage modules: their upstream-behavior constraints and pragma notes.
- `images/AGENTS.md` -- stack-level debugging pitfalls, including the `sfm_model/`-presence recovery hazard.
- `images/lease-server/AGENTS.md` -- the lifecycle law (fencing, refusal channel, heartbeat/timeout, error budget, reaper). The state machine itself is `images/lease-server/src/routers/leases.py`.
- `packages/python/core/src/placeframe_core/reconstruction_options.py` and `reconstruction_metrics.py` -- the shared option / metric schema. The reconstructor reads options and writes metrics; both flow through the row's `manifest` column.
