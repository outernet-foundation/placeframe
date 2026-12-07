---
updated: 2026-11-30
---

# Reconstructor stage architecture execution plan

Linear execution plan for `reconstructor-stage-architecture.md` (the ADR, same directory). The ADR is the design authority; this file is the sequencing authority and the progress record. Where this plan spells out a concrete choice the ADR leaves open — dataclass field shapes, stage entry signatures, loader names, `set_total` semantics, the cross-stage constant rule, the reader helper's shape, and the landing-squash mechanics — the choice is made here and is not to be re-deliberated during execution.

**Line-reference convention.** `rr N–M` and `colmap N–M` cite the pre-refactor `workloads/reconstructor/src/reconstructor/run_reconstruction.py` and `colmap.py` as they stand at plan time (branch tip `3541562e`). Phase 1 moves code immediately, so later phases find their not-yet-moved blocks by content, not by current line numbers.

## Session mechanics

1. **Entry.** A session executing this plan reads this file first, then the ADR sections each phase cites. The first action after reading is `git status` on the repo root (`/workspace/placeframe`, branch `job-lifecycle`); the tree must be clean before starting a phase. If it is not, stop and report.
2. **Execute exactly one phase.** Phases run in numbered order. Never start a phase whose status is `done`, never run two phases in one session, never reorder. Each phase is sized for one session's fresh context.
3. **Partial phases.** If a phase cannot finish in the session, stop at a clean commit boundary, set its status to `in progress`, append a one-line resume note under the phase heading stating the last completed step, commit the plan update, and yield. The next session resumes from that step.
4. **Commits.** Commit as you go, one logical step per commit; a phase's code may land as several commits — the ADR's one-code-commit landing shape is produced by phase 4's squash, not by hoarding. Prose (`.md`) and code never share a commit. Subjects under 72 characters, no body, no trailers, naming what actually moved. Never push — the operator pushes. History is never rewritten except phase 4's prescribed squash of this plan's own unpushed code commits.
5. **Yield.** At phase end: run the phase's Verification block, set the phase status to `done` with the date and the last commit SHA, commit the plan update as its own prose commit, then yield to the operator with a summary that lists every error encountered and how it was resolved. The operator closes the session and points the next one at this file.
6. **Ambiguity rule.** If the code contradicts the ADR in a way this plan does not anticipate, or a step cannot be executed as written, stop and surface it in the yield. Do not improvise design decisions.

## Environment facts for every session

- Repo root `/workspace/placeframe`, branch `job-lifecycle`. Sandbox: uv on PATH (install from `https://astral.sh/uv/install.sh` if missing), GPU passthrough, `boatyard.values.yaml` pre-configured — never overwrite it.
- Sync before Python work: `uv sync --all-packages --extra cuda` from the repo root (never inside a service directory) — torch and pycolmap must be importable for basedpyright and the reconstructor tests.
- Lint/type/format: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`.
- Tests: `uv run pytest workloads/reconstructor` scoped per phase; the full battery runs only via preflight in phase 4.
- No schema, wire, or score change anywhere in this plan, so no codegen runs and no coherence brackets exist: the tree is green (lint, type, reconstructor tests) at every phase boundary. Phase 4's preflight runs the database battery against its own throwaway container (`pf-preflight-postgres`, host port 55432); the container staying up after the run is expected, not a failure.

## Cross-stage constant rule (fixed here)

Stage modules may import another stage module's *constants* (`COLMAP_DB_FILE` from `verification` into `sfm`; `COMPRESSION_OPQ_NUMBER_OF_SUBVECTORS` and `COMPRESSION_OPQ_NUMBER_OF_BITS_PER_SUBVECTOR` from `opq_training` into `pq_training`) but never another stage's machinery, functions, or markers. The orchestrator imports nothing but stage entry functions.

## Status

| # | Phase | Status | Completed |
|---|---|---|---|
| 1 | JobContext, publisher split, and the extraction-side stages | done | 2026-11-30 folded into c660233c |
| 2 | Training stages and the matching full-skip reader | done | 2026-11-30 folded into c660233c |
| 3 | Verification, SfM, and the final orchestrator | done | 2026-11-30 folded into c660233c |
| 4 | Landing squash, agent doc, preflight, and handoff | done | 2026-11-30 452021b5 |

## Phase 1 — JobContext, publisher split, and the extraction-side stages

Goal: `JobContext` exists, the phase-label/denominator split lands, and the orchestrator stops holding job setup, feature rehydration, extraction, and pair generation.

ADR cites: settled designs 1 (module table rows `run_reconstruction`, `job_context`, `prepare`, `feature_extraction`, `pair_generation`), 2, 3, 4, 5, 6, 10 (`@inference_mode` on `extract_features`).

Steps:

1. New `src/reconstructor/job_context.py`: a frozen dataclass `JobContext` with fields exactly `reconstruction_id: UUID`, `capture_session_id: UUID`, `options: ReconstructionOptions`, `options_hash: str`, `pipeline_version: str`, `s3_client: Any`, `captures_bucket: str`, `reconstructions_bucket: str`, `work_dir: Path`, `publisher: ReconstructionPublisher`, `uploader: ArtifactUploader`. Imports: `ReconstructionOptions` from `placeframe_core.reconstruction_options`, `ReconstructionPublisher` from `.progress_publisher`, `ArtifactUploader` from `.uploader`.
2. `progress_publisher.py` — the settled design 6 split:
   - `set_phase(self, status: ReconstructionStatus) -> None`: keeps raise-if-lost, phase-timing close, `_status` assignment, flush, and `_last_emit` reset; loses the `total` parameter and instead clears the three progress fields (`_progress_total = None`, `_progress_current = None`, `_progress_attempt = None`); the stdout line becomes `f"[{status.value}]"`.
   - New `set_total(self, total: int) -> None`: `raise_if_lease_lost()` first, then `_progress_total = total`, `_progress_current = 0`, `_progress_attempt = 1`, `_flush()`, `_last_emit = perf_counter()`, stdout `f"[{self._status.value}] 0/{total}"`.
   - Everything else (`on_progress`, `heartbeat`, `finalize_timings`, flusher machinery) unchanged. `on_progress`'s no-op-when-no-total guard now also covers the label-without-denominator window — intended.
   - Update the two `colmap.py` call sites (lines 144 and 187 today) mechanically: `set_phase(STATUS, total=n)` becomes `set_phase(STATUS)` followed by `set_total(n)`. Phase 3 deletes both; this only keeps the tree green.
3. New `src/reconstructor/prepare.py`:
   - `@dataclass(frozen=True) class PreparedCapture:` `capture_session_directory: Path`, `rigs: dict[str, Rig]`, `options: OptionsBuilder`, `image_list: list[tuple[str, PinholeCameraConfig]]`.
   - `prepare_capture(context: JobContext) -> PreparedCapture` moves rr 155–208: tar download via `get_object_bytes(context.s3_client, context.captures_bucket, f"{context.capture_session_id}.tar")` (import from `.shards`), `capture_session_directory = context.work_dir / "capture_session"`, manifest parse, `held_out`, rig build, `is_multi_camera_capture`, `OptionsBuilder`, the keyframe pre-pass loop with its print, and the `image_list` construction (rr 215–220). The module-level `CAPTURE_SESSION_DIRECTORY` constant dies; the directory rides `PreparedCapture`.
4. New `src/reconstructor/feature_extraction.py`:
   - `@dataclass(frozen=True) class Features:` `image_index_by_name: dict[str, int]`, `keypoints: KeypointsArrays`, `descriptors: DescriptorsArrays`, `global_descriptors: dict[str, NDArray[float32]]`, `sizes: dict[str, tuple[int, int]]` (the `NDArray` import keeps its PLE-233 noqa).
   - Module globals `DEVICE`, `global_descriptor_extractor`, `local_feature_extractor`, `_aliked_model` (the DKD-retention comment moves with it), and `load_extraction_models()` — the ALIKED/DIR half of rr 130–137, device print included.
   - `@inference_mode()` decorates `extract_features(context: JobContext, prepared: PreparedCapture) -> Features`, whose body, in order: the `dkd.n_limit` mutation (rr 208, comment preserved) sourcing `prepared.options.max_keypoints_per_image()`; `context.publisher.set_total(len(prepared.image_list))`; the feature-shard rehydration — `fetch_valid_shard_indexes` for `FEATURE_SHARD_PREFIX` plus the per-shard download/update loop (rr 227–268), moved from the orchestrator; the shard loop (rr 271–328) verbatim, sourcing `prepared`, `context.publisher`, `context.uploader`, `context.work_dir`; the consolidated `global_descriptors.h5` upload (rr 331–332); assembly of the `Features` return, with `image_index_by_name` built from `prepared.image_list` (rr 419–421's construction).
   - `_write_canonical_image(image_name, camera_config, capture_session_directory)` (rr 523–529) — the capture directory becomes a parameter. `SIZES_ADAPTER` moves here.
5. New `src/reconstructor/pair_generation.py`: `generate_pairs(context: JobContext, prepared: PreparedCapture, features: Features) -> list[Pair]` moves rr 334–344 — `generate_image_pairs(prepared.rigs, features.global_descriptors, prepared.options.sequential_window_m(), …)` plus the two `context.uploader.put_artifact` calls. No `set_phase`, no `set_total`: it runs under extraction's completed denominator.
6. `run_reconstruction.py` mid-state:
   - Top: `settings = get_settings()`, the S3 client build, then `JobContext` assembly — `reconstruction_id=publisher.reconstruction_id`, `capture_session_id=capture_id`, `options=reconstruction_options`, `options_hash=compute_options_hash(reconstruction_options)`, `pipeline_version=environ["RECONSTRUCTOR_SHA"]`, the two buckets from settings, `work_dir=WORK_DIR`. `WORK_DIR = Path("/tmp/reconstruction")` stays.
   - `prepared = prepare_capture(context)`; the seed block (rr 202–204, both noqa comments preserved) — orchestrator-owned, after prepare; `publisher.set_phase(ReconstructionStatus.EXTRACTING_FEATURES)` (no total); `features = extract_features(context, prepared)`; `pairs = generate_pairs(context, prepared, features)`.
   - Delete from the file: the prepare/extraction/pair code, the ALIKED/DIR model globals, `image_list`/`image_index_by_name` construction, the feature rehydration, the consolidated h5 upload, `CAPTURE_SESSION_DIRECTORY`, and `_write_canonical_image`.
   - Keep inline for now, sourcing `context.*` and `features.*` where they read locals: the `valid_match_indexes` and `valid_verification_indexes` fetches (rr 235–250), the OPQ/PQ blocks (reading `features.descriptors`/`features.keypoints`), the matching block (using `features.image_index_by_name`, `features.sizes`), the verification-shard download loop (rr 465–474), the colmap call, and finalization.
   - `load_models` splits: the LightGlue half stays temporarily in this file as `load_matching_models()` (matcher global plus a temporary `DEVICE`); phase 2 moves it.
7. `main.py`: `main()` calls `load_extraction_models()` (from `.feature_extraction`) and `load_matching_models()` (from `.run_reconstruction`, temporary home). `worker_loop` and every other line are untouched.
8. Commit (code), subject naming what moved.

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor` — all green.

## Phase 2 — Training stages and the matching full-skip reader

Goal: the two training stages and matching become self-sufficient modules; matching gains its rehydrate-or-compute reader; the orchestrator's torch surface disappears.

ADR cites: settled designs 1 (rows `opq_training`, `pq_training`, `matching`), 2, 3, 6, 10 (`@inference_mode` on `match_features`; `descriptor_array` built in `opq_training`'s entry), 11.

Steps:

1. New `src/reconstructor/opq_training.py`:
   - `@dataclass(frozen=True) class Compression:` `descriptor_array: NDArray[float32]`, `opq_matrix: OPQMatrix` — `OPQMatrix` imported from `placeframe_core.opq` (the faiss type re-exported there, keeping faiss out of this package's import surface and deptry clean).
   - The three `COMPRESSION_OPQ_*` constants move here (rr 106–108).
   - `train_opq_matrix(context: JobContext, features: Features) -> Compression` — the core trainer is imported aliased (`from placeframe_core.opq import train_opq_matrix as train_core_opq_matrix`) to free the stage-entry name. Body moves rr 347–371: `descriptor_array` built at entry (rr 347), load-or-train via `load_stage_artifact(…, OPQ_MARKER_KEY, …)` sourcing `context.*` (rr 351–371), `read_opq_matrix(context.work_dir)`.
2. New `src/reconstructor/pq_training.py`: `train_product_quantizer(context: JobContext, features: Features, compression: Compression) -> None` moves rr 375–401 — load-or-train (`PQ_MARKER_KEY`), `encode_descriptors(compression.opq_matrix, product_quantizer, features.descriptors)`, `write_features(context.work_dir, features.keypoints, image_codes)`, and the `features.h5` upload. Returns nothing; nothing downstream consumes the quantizer. Imports the two `COMPRESSION_OPQ_*` constants it needs from `.opq_training` (cross-stage constant rule).
3. New `src/reconstructor/matching.py`:
   - `DEVICE`, the matcher global, `LIGHTGLUE_BATCH_SIZE` (rr 109), and `load_matching_models()` (rr 137) — delete the temporary copies in `run_reconstruction.py`.
   - `read_match_shard(shard_directory: Path) -> MatchIndices` — the pure reader: `loads` of `pairs.json`, `numpy.load` of `matches.npz`, and per row `i` the pair `(match_a[match_offsets[i]:match_offsets[i+1]].astype(intp), match_b[match_offsets[i]:match_offsets[i+1]].astype(intp))` keyed by `tuple(pair_names[i])`. Every row yields an entry, empty arrays when the offsets are equal — that is `write_match_rows`' direct-indexing contract.
   - `@inference_mode()` decorates `match_features(context: JobContext, features: Features, pairs: list[Pair]) -> MatchIndices`:
     - Entry: `context.publisher.set_total(len(pairs))`; then `valid_match_indexes = fetch_valid_shard_indexes(…)`, `match_shard_count = shard_count(len(pairs), MATCH_SHARD_SIZE)`, `first_match_shard = first_unmarked_index(match_shard_count, valid_match_indexes)` (rr 422–423).
     - **Full skip** (settled design 11): when `first_match_shard == match_shard_count`, the matcher is never invoked. For each `shard_index` in `range(match_shard_count)`: download `pairs.json` and `matches.npz` into `context.work_dir / MATCH_SHARD_PREFIX / f"{shard_index:05d}"` (mkdir parents) and merge `read_match_shard` into the result. Then `context.publisher.on_progress(len(pairs))` — the row emits complete progress — and return.
     - Otherwise: the matcher whole (rr 403–414 — `image_name_pairs` from `pairs`, callback `context.publisher.on_progress`), `cuda.empty_cache()` (rr 415–416), then the shard upload loop from `first_match_shard` (rr 424–461) verbatim, sourcing `context.*` and `features.image_index_by_name`.
4. `run_reconstruction.py`: delete the OPQ/PQ/matching inline blocks and the `valid_match_indexes` fetch; the orchestrator reads per the ADR sketch — `publisher.set_phase(ReconstructionStatus.TRAINING_OPQ_MATRIX)`, `compression = train_opq_matrix(context, features)`; `publisher.set_phase(ReconstructionStatus.TRAINING_PRODUCT_QUANTIZER)`, `train_product_quantizer(context, features, compression)`; `publisher.set_phase(ReconstructionStatus.MATCHING_FEATURES)`, `matches = match_features(context, features, pairs)`. Torch, model-wrapper, and h5-write imports leave with the code.
5. `main.py`: the `load_matching_models` import flips to `.matching`.
6. New `workloads/reconstructor/tests/test_matching.py`: pin the reader. Build a `MatchIndices` with two pairs — one with matches, one empty — write `matches.npz` (via `savez_compressed` with `pair_first`, `pair_second`, `match_a`, `match_b`, `match_offsets`) and `pairs.json` in the layout the upload loop produces into `tmp_path`, call `read_match_shard`, and assert the rebuilt dict equals the input, including the empty pair's presence. Style follows `test_shards.py`.
7. Commit (code).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor` — all green.

## Phase 3 — Verification, SfM, and the final orchestrator

Goal: `colmap.py` is gone, verification and SfM are stage modules, and `run_reconstruction.py` is the ADR sketch's orchestrator with all six phase flips and the folded finalization.

ADR cites: settled designs 1 (rows `verification`, `sfm`), 2, 5, 6, 7, 9 (the ledger and its accepted deltas), 12.

Steps:

1. New `src/reconstructor/verification.py`:
   - Constants `COLMAP_DB_FILE = "database.db"` and `VERIFY_SHARD_MAX_PAIRS = 4096` (colmap 70–72).
   - `@dataclass(frozen=True) class VerifiedGeometry:` `colmap_image_ids: dict[str, int]`, `constant_rigs: set[int]`, plus `@property image_count -> int` returning `len(self.colmap_image_ids)`.
   - `verify_geometry(context: JobContext, prepared: PreparedCapture, features: Features, pairs: list[Pair], matches: MatchIndices, metrics_builder: MetricsBuilder) -> VerifiedGeometry` moves colmap 89–181, in this order: the verification-shard rehydration download loop (rr 465–474, moved from the orchestrator — the `fetch_valid_shard_indexes` call for `VERIFICATION_SHARD_PREFIX` plus the per-shard download); `verification_shards = partition_verification_shards(pairs)` and `context.publisher.set_total(len(verification_shards))` — partition and denominator before the DB build; the DB cleanup and build (colmap 89–139: cameras, images, keypoints from `features.keypoints`, priors, `apply_rig_config`, the `constant_rigs` harvest) with `colmap_db_path = context.work_dir / COLMAP_DB_FILE`; the shard loop (colmap 145–171) verbatim, sourcing `context.publisher` and `context.uploader`; the parity rewrite (colmap 174–176); `_apply_vio_em_check` (colmap 178); `metrics_builder.build_verified_matches_metrics` (colmap 181). Returns `VerifiedGeometry(colmap_image_ids, constant_rigs)`.
   - The helpers move with it: `partition_verification_shards`, `_image_frame_key`, `replay_verification_shard`, `write_match_rows`, `harvest_verification_shard_files`, `delete_match_rows`, `_apply_vio_em_check`, `open_colmap_database`.
   - The stage sets no `set_phase` — the orchestrator flips `VERIFYING_GEOMETRY` before the call.
2. New `src/reconstructor/sfm.py`:
   - Constant `COLMAP_SFM_DIRECTORY = "sfm_model"`; `from .verification import COLMAP_DB_FILE, VerifiedGeometry` (cross-stage constant rule).
   - `reconstruct(context: JobContext, prepared: PreparedCapture, verified: VerifiedGeometry, metrics_builder: MetricsBuilder) -> Reconstruction | None` moves colmap 183–289 plus the orchestrator's artifact emission, in this order: `context.publisher.set_total(verified.image_count)`; `sfm_output_path = context.work_dir / "sfm_output"` creation (rr 477–478); `_IncrementalMappingProgress` and `incremental_mapping` (colmap 183–195) with `options=prepared.options.incremental_pipeline_options(verified.constant_rigs)` and `image_path=str(prepared.capture_session_directory)`; zero reconstructions → `return None`; the best-model pick, `metrics_builder.build_reconstruction_metrics`, gravity/first-frame alignment, the Umeyama diagnostic, and the text/npz writers (colmap 197–289) verbatim, with `_registered_frames` moving here; the artifact emission (settled design 7) — the `sfm_model/` upload sweep (rr 504–509) then `context.uploader.put_artifact(COLMAP_DB_FILE, (context.work_dir / COLMAP_DB_FILE).read_bytes())`, `database.db` last; return the transformed `best_reconstruction`.
3. Delete `src/reconstructor/colmap.py`.
4. `run_reconstruction.py` becomes the final orchestrator, exactly the ADR sketch: `metrics_builder = MetricsBuilder()`; `publisher.set_phase(ReconstructionStatus.VERIFYING_GEOMETRY)`; `verified = verify_geometry(context, prepared, features, pairs, matches, metrics_builder)`; `publisher.set_phase(ReconstructionStatus.RECONSTRUCTING)`; `reconstruction = reconstruct(context, prepared, verified, metrics_builder)`; `publisher.raise_if_lease_lost()`; `uploader.drain()`; `if reconstruction is None: print("Reconstruction failed, no model was created")`; then the finalization folded above the result branch (settled design 12): `publisher.finalize_timings()`, `metrics_builder.metrics.phase_timings = publisher.phase_timings`, `metrics_builder.metrics.pipeline_version = context.pipeline_version`, `metrics_builder.metrics.successful = reconstruction is not None`; `return metrics_builder.metrics`. Delete the `valid_verification_indexes` fetch, the verification download loop, the colmap call, the two-drain shape, the early-return-with-partial-metrics shape, and the artifact emission. `@inference_mode()` leaves the orchestrator.
5. `workloads/reconstructor/tests/test_verification_shards.py`: the imports flip from `reconstructor.colmap` to `reconstructor.verification` — `from reconstructor import verification as verification_module` replaces the `colmap_module` alias (the three `monkeypatch.setattr(colmap_module, "VERIFY_SHARD_MAX_PAIRS", …)` sites follow), and the named imports (`delete_match_rows`, `harvest_verification_shard_files`, `open_colmap_database`, `partition_verification_shards`) follow. No test-body changes.
6. Commit (code).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor` — all green. Then the settled design 2 readback: `run_reconstruction.py`'s imports are exactly stdlib; `create_s3_client` from `placeframe_common.boto_clients`; the options and metrics types from `placeframe_core`; `ReconstructionStatus` from `placeframe_lease_server_client`; `numpy.random` and `pycolmap._core.set_random_seed` (the seed pair, noqas preserved); the eight stage entry functions; `JobContext`; `MetricsBuilder`; `ReconstructionPublisher`; `get_settings`; `ArtifactUploader` and `compute_options_hash`. No `shards.py`, no torch, no model wrappers, no h5, no `colmap`.

## Phase 4 — Landing squash, agent doc, preflight, and handoff

Goal: the branch carries the refactor in the ADR's landing shape, the agent doc describes it, and CI-cleanness is proven.

ADR cites: Consequences (one code commit, one prose commit, preflight), settled design 9 (doc churn), closed question 4 (boundary as prose).

Steps:

1. Full battery on the unsquashed tree: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest`, then `uv run --locked scripts/preflight.py` (timeout 600000). Fix anything raised; fixes land as code commits and join the squash below.
2. The landing squash: `git rebase -i <SHA of the commit that added this plan file>`. In the todo list, reorder so the refactor's code commits are contiguous and squash them into one; the interleaved plan-status prose commits replay after them (the plan file and the code touch disjoint paths, so the replay must not conflict — if it does, `git rebase --abort` and surface in the yield). The squashed commit's subject: `Split the reconstructor pipeline into per-stage modules`.
3. `workloads/reconstructor/AGENTS.md` (own prose commit):
   - The layout tree: replace the module listing with the post-refactor shape — `run_reconstruction.py` (orchestrator only), `job_context.py`, `prepare.py`, `feature_extraction.py`, `pair_generation.py`, `opq_training.py`, `pq_training.py`, `matching.py`, `verification.py`, `sfm.py`, and the unchanged pure libraries.
   - The phase-ownership rule: the orchestrator flips all six labels via `set_phase(status)`; each stage sets its own denominator at entry via `set_total(total)`; a row may briefly carry a label with no denominator, a shape the grant path already produces.
   - The boundary rule: `run_reconstruction.py`'s import surface per settled design 2, stated as prose only, deliberately unenforced — no import-surface test, no import-linter.
   - Fix references that would actively mislead: `colmap.py` → `verification.py`/`sfm.py` at each cite, `load_models` → the two per-stage loaders, the resume narrative's "at the top of `run_reconstruction`" → per-stage rehydration, and matching's full-skip. The sibling `CLAUDE.md` stays the one-line `@AGENTS.md` import — verify it still is.
4. Post-squash sanity: `git status` clean; `uv run pytest workloads/reconstructor` green on the squashed tree.
5. Update this plan's status table — phases 1–3 `done` with dates and `folded into <squash SHA>`, phase 4 `done` with the date and HEAD — and commit the plan update (prose).
6. Yield with the handoff summary: the branch (`job-lifecycle`) and HEAD SHA for the operator to push (the sandbox cannot push); every error encountered across the phase and its resolution; the fate of the ADR and this plan as the operator's decision, not further agent work; that no other repo or consumer changes ride the branch.

Verification: preflight green; `git log --oneline` shows the single refactor code commit and the `AGENTS.md` prose commit standing on the plan/ADR process commits; `git status` clean.

## Out of scope (do not do)

- The lease-server, api, localizer, gpu-orchestrator, and capture-tool repos — untouched, doc and code both.
- `placeframe_core` — no changes; the reader is numpy-only.
- Any wire, schema, or score change; any codegen run (`generate-datamodels`, `generate-clients`, `generate-score`).
- Dispatch machinery, per-batch matcher driving, cross-machine seed derivation, marker-gated encode skip (ADR "Deliberately deferred").
- Any mechanical enforcement of the boundary rule (closed question 4).
- `worker_loop`, result routing, heartbeat, SIGTERM path in `main.py`.
