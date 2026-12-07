---
updated: 2026-12-06
---

# Deferred verification and sfm cleanup record

The record of the 2026-12-06 triage discussion of `workloads/reconstructor/src/reconstructor/verification.py` and `workloads/reconstructor/src/reconstructor/sfm.py`. **Nothing here has been executed** — no code, schema, or doc was touched; every item is deferred to a later session by operator decision. A future session reads this file and executes it.

This work is outside the `review-resolution.md` work order and lands only after that work order completes (streams 1–4 were landed at record time; 5–7 remained), as fresh commits on the tip — never folded into the work order's stream attributions. All line numbers below are as of tip `0c9fb984` and may drift; the quoted identifiers are the stable handles.

Origin, per the operator: both deletion candidates were added while scrambling before a demo to improve map construction on monocular captures — exploratory code added under time pressure and never cleaned up.

## Deletion candidate 1: the prior-drift Umeyama block (sfm.py) — delete, agreed

`sfm.py:171-188`, the `if not prepared.options.is_multi_camera_capture and len(registered) >= 3:` block. It solves a rigid Umeyama best-fit (hand-rolled SVD) of map camera centers to VIO position priors on monocular captures with at least three registered frames and records `prior_drift_residual_rms_m` / `prior_drift_residual_max_m`. The fit is never applied — pure diagnostic.

Verdict agreed: delete. Facts established:

- Behaviorally inert: gates nothing, transforms nothing; deleting changes no geometry.
- One consumer: `scripts/src/scripts/tune_reconstruction.py:130-131` reads both fields.
- No test coverage.
- The fields live in `placeframe_core`'s `ReconstructionMetrics`, which is wire-visible: the OpenAPI schema plus five generated client artifacts (python api/localizer/lease-server, csharp, typescript-fetch) carry them. Deleting only the computation leaves two permanently-`None` fields on the wire — a half-measure.

The full deletion package: the block; the two fields off `ReconstructionMetrics`; the two dict entries in `tune_reconstruction.py`; the prose that describes the mechanism (the reconstructor AGENTS.md "Map-frame alignment" section's "Separately, on monocular captures…" paragraph, the prior-drift bullet in "The reconstruction-quality metrics are diagnostics, not gates", and the "Map-frame alignment via per-frame gravity + first-frame origin" constraint ADR's consequences sentence); the now-unused numpy imports (`svd`, `diag`, `det`, `sign`). Regen: `Run generate-clients` only — metrics travel through the manifest JSONB, so no datamodels regen. Old manifests carrying the removed keys in JSON are benign (pydantic ignores unknown keys).

## Deletion candidate 2: the VIO essential-matrix check (verification.py) — a policy decision, not hygiene

`verification.py:247-329`, from `vio_em_options = prepared.options.pair_vio_essential_matrix_options()` through the `[vio_em_check]` print. After the parity rewrite, for sequential pairs whose two-view geometry is verified and poseful, it compares the essential-matrix relative pose against the VIO-implied relative pose; pairs exceeding the thresholds have their geometry blanked in the database before SfM consumes it.

The critical fact: **this check is on by default** (`pair_vio_em_max_rotation_disagreement_deg` default 25.0, `pair_vio_em_max_translation_direction_deg` default 60.0, `pair_vio_em_min_baseline_m` default 0.3) and runs on every reconstruction. It mutates the database SfM consumes. Deleting it is a behavior change to every future map, not a cruft removal — and not cheaply reversible: a revert restores the code, but every map built in between differs.

Decision framing: the operator's recollection is that it never earned its place; the repo holds no evidence either way — no test coverage, and the only tooling that ever exercised it is `sweep_postprocess.py`'s EMon/EMoff labeling, with no recorded verdict. The decision input, if wanted before deleting: one A/B rerun — same capture, thresholds 0 vs default — compared on registration and the consecutive-frame displacement check; the psql `jsonb_set` rerun recipe in `workloads/AGENTS.md` (Debugging → Queue a rerun) does this without code changes.

Resume consistency was checked and is sound either way: completed verification shards replay their unblanked geometries, the parity rewrite restores matches, then the check re-runs and re-blanks — every run applies the same policy to the same inputs.

Standing doc tension either way: the reconstructor AGENTS.md constraint "Pair generation is sequential + retrieval; pair acceptance is not gated by priors… no prior-rotation gate between `estimate_two_view_geometry` and the database write" describes a philosophy this check violates one step later (it gates geometry retention on priors, post-write, pre-SfM). If the check survives, that constraint needs an honest carve-out; if it goes, the constraint becomes fully true.

The full deletion package if it goes: the block; the three `pair_vio_em_*` fields off `ReconstructionOptions` (wire-visible → `Run generate-clients`); the `PairVioEssentialMatrixOptions` dataclass and `pair_vio_essential_matrix_options()` in `options_builder.py`; the EMon/EMoff labeling in `sweep_postprocess.py`; the choreography prose's `_apply_vio_em_check` mention; now-unused imports (`acos`, `pi`, `PairSource`). Old manifests carrying the removed option keys are ignored by pydantic — benign.

## The extraction: COLMAP database build out of verification.py

Verdict agreed: extract. The population block (`verification.py:88-125` — discard the old DB, write cameras/images/keypoints/pose priors, `apply_rig_config`, harvest `constant_rigs`) is input assembly, not geometric verification, and the file currently does four jobs in ~430 lines.

Proposed shape: a new module beside the stage modules (pattern precedent: `rig.py`, `pairs.py`, `keyframes.py`) owning `COLMAP_DB_FILE`, `open_colmap_database`, `write_match_rows`, the population block, and the parity rewrite. Side win: `sfm.py:39` currently imports `COLMAP_DB_FILE` from `verification.py` — a cross-stage import that dissolves.

Other residents of `verification.py` that are "similar" (move-or-stay decided at execution):

- The verified-matches metrics build (`verification.py:331-381`): metrics finalization, not verification.
- The VIO EM check: if it survives deletion candidate 2, it is its own concern (and the doc already names it as a function).
- `partition_verification_shards` + `_image_frame_key` stay: genuinely verification-specific, and the sequencer imports the partition by documented precedent ("input shaping, the pair-generation precedent").

## The extra cruft bits (found during the same read)

`verification.py`:

- `image_cameras` (lines 97, 106): populated, never read. Dead.
- `name_to_id` (lines 333-334): re-derives `read_all_images()` into a dict that `colmap_image_ids` already holds, identically.
- `getattr(stored_geometry, "inlier_matches", [])` / `getattr(stored_geometry, "config", 0)` (lines 357-358): defensive defaults on fields that always exist.
- The nested `_parse_name` (lines 337-343): a nested def with a broad `except Exception` returning None — violates the repo's exception rule (don't catch what you can't handle) and duplicates two other image-name parsers in the same file (`_image_frame_key`, the VIO EM check's inline splitting). One parser should exist.
- `st_total` / `st_verified` / `st_inliers` (lines 349-350): abbreviated names against the full-word naming rule.

`sfm.py`:

- The nested `q(x, eps=1e-9)` (lines 105-110): rounds to a 1-nanounit quantum — nearly identity, vestigial.
- Two output directories: `incremental_mapping` writes `work_dir/sfm_model/` (COLMAP's own layout), which nothing ever reads; the uploaded `sfm_model/` prefix comes from the separate `sfm_output/` dir (`write_text`, the npz writers, the upload rglob). The naming collision between the dead local dir and the live S3 prefix is a confusion hazard — pass a true scratch path, or drop the `output_path` argument if the pinned pycolmap permits None.

Doc drift to fix in the same prose commit:

- The reconstructor AGENTS.md layout tree omits `pycolmap_types.py` (the `# noqa-wrapper:` typed-access boundary `sfm.py` reads through).
- The AGENTS.md pipeline section claims the verified-matches build "bucketizes per pair-type (stereo / same-sensor / cross-sensor)"; the code and `ReconstructionMetrics` carry only `all_*` and `stereo_*`.
- The choreography names `_apply_vio_em_check` as a function; it is inline (moot if the check is deleted).

## Landing discipline

- Sequencing: after the `review-resolution.md` work order completes, or whenever the operator parks it earlier. Fresh commits on the tip; never folded into the work order's stream attributions.
- Commit shape: code commit(s); the canonical `Run generate-clients` regen commit when fields leave the wire (candidates 1 and 2 both touch it); prose commit — never mixed.
- Verification: scoped `uv run pytest workloads/reconstructor/tests`, `uv run ruff check .`, `uv run basedpyright`; the work order's endgame battery covers the full run when this lands after it.
