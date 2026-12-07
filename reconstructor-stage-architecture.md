---
updated: 2026-11-30
---

# Reconstructor stage architecture ADR

Decomposition of the reconstructor's pipeline into per-stage modules behind a thin orchestrator. This ADR rides the `job-lifecycle` branch on top of the landed lifecycle work and builds on its substrate; the lifecycle ADR (`reconstruction-job-lifecycle.md`, repo root) is cited below by settled-design number.

## Status and session protocol

1. **Framing session (complete, 2026-11-25).** Frame identified, settled designs recorded, open questions enumerated under the question bar.
2. **Question-resolution sessions (complete, 2026-11-30).** Work through the Open questions in listed order, one at a time. Never use the question tool — the operator rules in conversation. A question is closed only when its ruling has been folded back into this ADR (as a settled design or a closed-question record) and committed as its own prose commit; only then does the next question open. A session may close as many questions as the operator has rulings for. If a ruling contradicts an existing settled design, amend that design in the same commit.
3. **Lock (complete, 2026-11-30).** No open questions remain; the ADR is locked.
4. **Planning session (complete, 2026-11-30).** The plan is `reconstructor-stage-architecture-plan.md` at the repo root: four linear phases, one per execution session, with progress recorded in the plan's status table. From then on the plan sequences work; this ADR stops being load-bearing.
5. **Execution sessions.** Land the plan on this branch; the plan's final phase folds the hardened truth into `workloads/reconstructor/AGENTS.md`, after which that file is the authority. The fate of this ADR and of the plan is the operator's decision and is not plan work.

**The question bar.** The architecturally correct thing is always done, regardless of implementation difficulty or blast radius. A question is open only while either the architecturally correct design or the desired behavior is genuinely ambiguous; difficulty and blast radius are never reasons to keep one open, and a question closes when one of the two becomes clear.

**Session mechanics.** Repo root `/workspace/placeframe`, branch `job-lifecycle`; verify a clean tree before edits; prose commits only while questions are open (this file, and agent docs only if a ruling demands it); never push — the operator pushes; never use the question tool.

## Problem

`run_reconstruction()` (`workloads/reconstructor/src/reconstructor/run_reconstruction.py:141–520`) is one ~380-line function holding job setup, capture ingest, feature-shard rehydration, the extraction shard loop, pair generation, both training stages, matching, verification-shard staging, COLMAP dispatch, and post-SfM upload and finalization. `colmap.py`'s `run_colmap_reconstruction` similarly spans two phases. Three structural defects:

1. **The orchestrator knows every stage's durable format.** The feature-shard download loop (rr 226–268) and the verification-shard download loop (rr 465–474) live in the orchestrator, alongside imports of `fetch_valid_shard_indexes`, `get_object_bytes`, and the h5 shard file names. The boundary between job-level sequencing and stage-internal state is smeared: the orchestrator can rebuild every stage's outputs from S3, which is working knowledge no orchestrator should hold.
2. **Model ownership is centralized.** `load_models()` loads all three torch models into module globals in the orchestrator's file, so no stage module is self-sufficient and no future worker could run a subset of stages.
3. **The pipeline cannot be read as a state machine.** Four of six phase transitions sit in the orchestrator, two inside `colmap.py`, and the mapping from code to the `reconstruction_status` enum requires reading two 400+-line functions.

Beyond readability, the fan-out direction (below) requires exactly the boundary this refactor draws.

## Direction: stage-local execution, S3 as the contract

The lifecycle branch already built most of the distribution substrate, mostly via the resume design:

- Markers are a distributed-safe completion record: per-shard, prefix-addressed, idempotent (deterministic stages produce identical bytes; PUTs are idempotent; the marker is written last), validated by `options_hash` + `pipeline_version`.
- Every stage's inputs are S3-reconstructible on the resume path; matching's, via settled design 11's reader, is new machinery this ADR adds rather than substrate the lifecycle branch built.
- The lease law needs zero changes for fan-out. The lease-holder becomes the coordinator: it owns heartbeat, fencing echo, and result reporting; sub-workers are anonymous S3 writers that never touch the row. Late or zombie sub-worker PUTs are already accepted noise (lifecycle settled design 3), and double-dispatch of a shard self-heals — same inputs, same bytes, idempotent PUT, marker last.
- A distributed stage worker and a resumed worker are the same thing: materialize inputs from S3, compute one unit, write it with a marker. The resume code is the proof the slow path works.

```
orchestrator (lease holder): phases, seed, sequencing, drain, result routing
   |
   +-- prepare -> canonicalization -> extraction -> pairs -> opq -> pq -> matching -> verification -> sfm
          each stage: compute + shard upload + own rehydration + own models
   v
S3: reconstructions/<id>/  final artifacts + shards/ markers = the only cross-stage contract
```

What stays co-located: the COLMAP chain (database build, verification, SfM share local-disk scratch). What is not built: dispatch machinery (settled design 8).

## Settled design

### 1. One stage module per pipeline stage

**Decision: the package gains one module per pipeline stage plus a `job_context.py`; `run_reconstruction.py` becomes the orchestrator only.** The user-stated shape — orchestrator creates/threads progress, calls each stage's entry function — is architecturally sound: the stage list mirrors the state machine's phase family, and each module becomes independently readable and testable. Stage-to-phase mapping is not 1:1 at two edges (pair generation runs under `EXTRACTING_FEATURES`; SfM artifact emission runs under `RECONSTRUCTING`); those are stage boundaries without phase boundaries and are recorded as such.

| Module | Phase run under | Content (moved from) |
|---|---|---|
| `run_reconstruction.py` | — | orchestrator: `JobContext` assembly, phase calls, sequencing, seed, drain, routing |
| `job_context.py` | — | the `JobContext` frozen dataclass |
| `prepare.py` | — (pre-first-flip; row reads NULL on a fresh grant, remembered phase on a resume) | tar download/extract, manifest, `Rig` build, keyframe pre-pass, `OptionsBuilder` (rr 148–208) |
| `canonicalization.py` | `CANONICALIZING_IMAGES` | canonical-image shard loop + shard uploads with markers (the moved `_write_canonical_image`); rehydrates valid shards to disk, no in-RAM product |
| `feature_extraction.py` | `EXTRACTING_FEATURES` | feature-shard rehydration + shard loop + consolidated `global_descriptors.h5`; ALIKED/DIR models, `n_limit` (rr 210–332, 523–529) |
| `pair_generation.py` | (still `EXTRACTING_FEATURES`) | stage entry over pure `pairs.py` + the two pair-file uploads (rr 334–344) |
| `opq_training.py` | `TRAINING_OPQ_MATRIX` | descriptor vstack, load-or-train, stage marker (rr 346–371) |
| `pq_training.py` | `TRAINING_PRODUCT_QUANTIZER` | load-or-train, stage marker, encode, `features.h5` (rr 373–401) |
| `matching.py` | `MATCHING_FEATURES` | full-skip rehydrate-or-compute, matcher, match-shard packing/upload, `empty_cache`, LightGlue model (rr 403–461) |
| `verification.py` | `VERIFYING_GEOMETRY` | from `colmap.py`: DB build, `partition_verification_shards`, replay/run shard loop, parity rewrite, VIO EM check, verified-metrics call, verification-shard rehydration (colmap 89–181 + helpers) |
| `sfm.py` | `RECONSTRUCTING` | from `colmap.py`: `incremental_mapping` + progress callbacks, best-model pick, gravity/first-frame alignment, Umeyama diagnostic, text/npz writers, artifact emission (colmap 183–289) |

Pure libraries stay pure: `pairs.py`, `rig.py`, `keyframes.py`, `options_builder.py`, `metrics_builder.py`, `shards.py`, `uploader.py`, `progress_publisher.py`. Stage entry functions are verb-named module-level functions taking `(context, upstream results)` and returning small frozen dataclasses (`PreparedCapture`, `Features`, `Compression`, `VerifiedGeometry`). `MetricsBuilder` is threaded explicitly as the cross-stage accumulator. `run_reconstruction.py` keeps its name and signature — `main.py`'s import site is stable.

### 2. Stages own their rehydration

**Decision: each stage materializes its own inputs from its own markers when upstream in-RAM state is absent, and the orchestrator imports no shard-read machinery.** This is the boundary correction: today's rehydration loops move out of the orchestrator into `feature_extraction.py` and `verification.py`; the OPQ/PQ load-or-train logic already is stage-local; matching gains its own with the full-skip reader (settled design 11). The post-refactor invariant: `run_reconstruction.py`'s import surface contains the stage entry points, `job_context`, `metrics_builder`, `progress_publisher`, `settings`, `uploader` (including `compute_options_hash`), `placeframe_common`'s S3 client builder, `placeframe_core`'s options and metrics types, the status enum, and the seed pair (`numpy.random.seed`, `pycolmap._core.set_random_seed`) — no `shards.py` read machinery, no model globals, no torch. The boundary is deliberately unenforced (closed question 4): this prose plus review, never a lint or a test. This is also the property the distributed direction needs: the resume path is the distributed path, so the component that can resume can also be dispatched.

### 3. Stage-owned models

**Decision: extraction owns ALIKED/DIR and the `n_limit` per-job mutation; matching owns LightGlue; boot-time loading is preserved by per-stage load functions called from `main()`.** Each stage module derives its own `DEVICE` constant. Self-sufficiency beats DRY for a one-line expression: a worker that runs only matching loads only matching, which is the precondition for any future stage-level fan-out. Warm-start behavior is unchanged — the loaders still run at process boot from the same call site.

### 4. `JobContext` in its own module

**Decision: a frozen dataclass `JobContext` carries `reconstruction_id`, `capture_session_id`, `options`, `options_hash`, `pipeline_version`, `s3_client`, `captures_bucket`, `reconstructions_bucket`, `work_dir`, `publisher`, `uploader` — in `job_context.py`, not in `run_reconstruction.py`.** Stages importing the type from the orchestrator's file would be a genuine circular import: the orchestrator imports stage entry functions, stages import the context type back. The context is the job-scoped handle every stage receives; `publisher` and `uploader` ride it as job-scoped services. Publisher construction stays in `main.py` — the granted `lease_attempt` lives there.

### 5. The orchestrator owns the job, not the stages

**Decision: the orchestrator owns `JobContext` assembly, stage sequencing and result threading, phase transitions (all seven, as label flips — settled design 6), stage-boundary lease-loss checkpoints (`set_phase` raises; the explicit raise after SfM returns), the deterministic seed, the final drain, unsuccessful routing, and metrics finalization.** The seed is orchestrator-owned because it seeds the job's process-global RNG (numpy global state + `set_random_seed`), which is cross-stage state. Result reporting (`succeed`/`fail`/`error`/`preempt`), the heartbeat task, and the SIGTERM path stay in `main.worker_loop` — that split is already right. Stages own: compute, shard uploads and markers (their own prefixes and marker extras), rehydration, in-stage `on_progress`, their progress denominator, in-loop `raise_if_lease_lost`, their models, and GPU hygiene at their tail (`empty_cache` at matching's end).

### 6. The orchestrator flips phase labels; stages set their denominators

**Decision: the orchestrator owns all seven `set_phase` label transitions; each stage sets its own progress denominator at entry via a separate `set_total`, and `set_phase` loses its `total` parameter.** The label is state-machine position — the row's lease authority and job-level sequencing — the orchestrator's domain. The denominator is the stage's work decomposition — stage-internal knowledge by construction: canonicalization counts its input images, extraction its input images, matching its input pairs, verification its frame-pair shards (a partition derived from pairs, not a `len()` on any upstream result), SfM the candidate image count from verification's result. Today's `set_phase(status, total)` bundles the two concerns; the bundle is the flaw the verification flip exposed, and it is unbound rather than routed around. Two independent confirmations that this is the correct boundary: the grant path already draws it — the lease-server sets a label with no denominator and the stage fills it in — and distribution needs it — a dispatched sub-worker knows its own decomposition while the coordinator knows the sequence.

Consequences: the `RECONSTRUCTING` transition moves into the orchestrator, its flip moment preserved exactly — today's call (colmap.py:187) sits at the verification/SfM seam, after parity, the VIO check, and the verified-matches metrics, i.e. exactly where `verify_geometry` returns — and `sfm` sets `total = verified.image_count`. The `VERIFYING_GEOMETRY` transition also moves into the orchestrator, firing before the stage call: the row reads `verifying_geometry` during the COLMAP DB build (an enumerated delta, settled design 9), and the stage partitions and sets its shard count before the DB build, the partition being a pure function of the pairs it receives. `set_total` mirrors `set_phase`'s always-flush and raise-on-lease-lost behavior. The orchestrator imports no stage planning functions — settled design 2's import surface holds without a carve-out.

### 7. `sfm.py` owns SfM artifact emission

**Decision: the `sfm_model/` upload sweep and the `database.db` upload move into the `sfm` stage, preserving the uploader-queue ordering that makes `database.db` presence imply SfM ran to completion.** The orchestrator keeps only the drain and the unsuccessful routing around it.

### 8. No dispatch machinery

**Decision: the refactor draws the boundary; it does not build fan-out.** No task transport, no worker addressing, no pool lifecycle, no partial-failure aggregation. Mechanism for the wait: carrying cost with nothing to run it on — the gpu-orchestrator's world is one GPU slot under contention, no fleet exists, and the matcher would need a `placeframe_core` restructure before per-machine batches mean anything. The boundary alone makes the later change additive: a stage call becomes "dispatch and await markers" inside the existing seam, with zero lease-server changes (the lifecycle law already tolerates anonymous shard writers, double-dispatch self-healing, and zombie PUTs).

### 9. Behavior-preservation ledger

**Decision: the refactor is behavior-preserving, with exactly these enumerated deltas.**

- Preserved: uploader ordering (`database.db` last); the rehydrate-before-compute skip structure inside every shard loop.
- Sanctioned behavior change (settled design 11): a resume with every match marker valid skips the matching GPU pass. The row still transits `matching_features` — the label flip is orchestrator-owned (settled design 6) — with the denominator set and progress emitted complete; today the matcher re-runs whole and the markers dedupe only the uploads.
- Sanctioned behavior change (the canonicalization split): canonicalization runs as its own stage under `CANONICALIZING_IMAGES` with its own shard family (`shards/canonical/`) and denominator (settled design 1's table). Extraction decodes the stored canonical JPEG instead of the in-RAM rotated image — one extra JPEG generation on the feature input, with the on-disk bytes unchanged — and the resume skip loop is deleted: valid canonical shards rehydrate to disk and the loop enters at the first unmarked shard, where the fused design re-paid every already-extracted image at disk speed with no progress emitted.
- Sanctioned behavior change (settled design 12): the no-model path finalizes timings and reports `phase_timings` and `pipeline_version` alongside `successful = False`; today it returns neither.
- Accepted deltas, all consequences of the phase-ownership rule (settled design 6): `set_phase` splits into `set_phase(status)` plus `set_total(total)` — no wire change, but one extra progress flush per phase boundary and sub-second windows where the row carries a label with no denominator, a row shape the grant path already produces; and the label covers in-stage input assembly everywhere — the row reads `verifying_geometry` during the COLMAP DB build (today `matching_features`), DB-build seconds billing to `VERIFYING_GEOMETRY` in `PhaseTimings` (today `MATCHING_FEATURES`), canonicalization rehydration billing to `CANONICALIZING_IMAGES`, and extraction rehydration billing to `EXTRACTING_FEATURES`, attribution-only shifts since the stage-entry flips already set the labels. Phase timings are diagnostics (lifecycle ADR's metrics stance).
- Churn: `test_verification_shards.py` imports move from `reconstructor.colmap` to `reconstructor.verification`; `main.py`'s `load_models` becomes the two per-stage loaders; the publisher's `set_phase` signature splits; `worker_loop` is untouched.

### 10. Minor placements

`@inference_mode()` decorates the two torch-touching stages (`extract_features`, `match_features`) individually. The vstack'd `descriptor_array` is built in `opq_training`'s entry and threaded to `pq_training` (training owns its input assembly; `Features` carries only per-image dicts). `WORK_DIR` stays the fixed single-job path — the single-process, single-job constraint is unchanged and documented.

### 11. Match shards are matching's resume record

**Decision: matching is rehydrate-or-compute like every other checkpointed stage. Its entry checks the match markers; when every shard is valid it skips the matcher entirely and rebuilds `match_indices` from `shards/matches/`, and when validity is partial it runs the matcher whole and uploads only unmarked shards.** The reader is matching's own — it rehydrates the stage's own output into the result it returns, exactly as extraction rebuilds its feature dicts and OPQ/PQ load-or-train, so verification receives in-RAM match state either way and no stage ever reads another stage's markers. `matches.npz` already carries the full record (`match_a`/`match_b` + `match_offsets`, image indexes, pair names in `pairs.json`), so the reader adds no storage and no marker changes.

The skip's soundness rides the marker law: same `options_hash` implies the same image list, features, and pairs, so the shards' recorded pair set is the recomputed one; drift would fail loudly at `write_match_rows`' direct indexing. A skipped run still transits `matching_features` with its denominator set and progress emitted complete.

Recorded boundary of the ruling: the skip is all-or-nothing. A preemption during matching itself still re-runs the whole matcher, because per-pair-subset resume is the deferred per-batch driver; the full-skip covers the after-matching window — verification and SfM, the longest stages — where the demand-driven GPU swap and error-routed attempts make resume an expected event. Preemption mid-verification with cheap resume is a requirement the operator ruled on emphatically; a resume that re-pays finished stages violates the lifecycle cost model (lifecycle ADR settled design 10, "an error-routed attempt or a preemption costs the stages after the last marker"). The reader is also precisely the mechanism a distributed verification stage consumes.

### 12. Unsuccessful runs report the full metrics envelope

**Decision: the no-model path finalizes timings and reports `phase_timings` and `pipeline_version` alongside `successful = False` — the unsuccessful report differs from the successful one in exactly one field.** The omission was an oversight: the plan language "fail with the partial metrics" never defined partial, and an operator diagnosing a FAILED job wants to know where time went. The orchestrator folds the finalization above the result branch so both returns share it (see the sketch below). The fix rides this refactor as a sanctioned behavior change, per the ruling — not its own commit.

## The orchestrator, after

`JobContext` is assembled inline at the top (settled design 4); imports elided. Every phase transition is visible in one function — the whole phase map — which is the point:

```python
def run_reconstruction(
    capture_id: UUID,
    reconstruction_options: ReconstructionOptions,
    publisher: ReconstructionPublisher,
    uploader: ArtifactUploader,
) -> ReconstructionMetrics:
    context = <JobContext assembly>

    prepared = prepare_capture(context)

    if reconstruction_options.deterministic_seed is not None:
        random.seed(reconstruction_options.deterministic_seed)  # noqa: NPY002 — pycolmap reads numpy's global random state
        set_random_seed(reconstruction_options.deterministic_seed)

    publisher.set_phase(ReconstructionStatus.CANONICALIZING_IMAGES)
    canonicalize_images(context, prepared)

    publisher.set_phase(ReconstructionStatus.EXTRACTING_FEATURES)
    features = extract_features(context, prepared)
    pairs = generate_pairs(context, prepared, features)

    publisher.set_phase(ReconstructionStatus.TRAINING_OPQ_MATRIX)
    compression = train_opq_matrix(context, features)

    publisher.set_phase(ReconstructionStatus.TRAINING_PRODUCT_QUANTIZER)
    train_product_quantizer(context, features, compression)

    publisher.set_phase(ReconstructionStatus.MATCHING_FEATURES, total=len(pairs))
    matches = match_features(context, features, pairs)

    metrics_builder = MetricsBuilder()
    verified = verify_geometry(context, prepared, features, pairs, matches, metrics_builder)

    publisher.set_phase(ReconstructionStatus.RECONSTRUCTING)
    reconstruction = reconstruct(context, prepared, verified, metrics_builder)

    publisher.raise_if_lease_lost()

    uploader.drain()
    if reconstruction is None:
        print("Reconstruction failed, no model was created")

    publisher.finalize_timings()
    metrics_builder.metrics.phase_timings = publisher.phase_timings
    metrics_builder.metrics.pipeline_version = context.pipeline_version
    metrics_builder.metrics.successful = reconstruction is not None
    return metrics_builder.metrics
```

Each stage sets its own denominator at entry: canonicalization `len(prepared.image_list)`, extraction `len(prepared.image_list)`, matching `len(pairs)`, verification the shard count (partitioned from `pairs` before the DB build), `sfm` `verified.image_count`; the training stages set none.

## Open questions

None. The question-resolution sessions closed all four; the ADR is locked and the planning session can start.

## Closed questions

- **Phase ownership and the DB-build label** (was question 1): dissolved into settled design 6. The orchestrator flips all seven phase labels; stages set their own denominators through the `set_phase`/`set_total` split, and the row reads `verifying_geometry` during the COLMAP DB build (enumerated in settled design 9). The bundled `set_phase(status, total)` was ruled the wrong boundary — the flaw the verification flip exposed — rather than a special case to route around.
- **Match shards as the resume record** (was question 2): dissolved into settled design 11. Matching is rehydrate-or-compute like every other stage — full-skip when every match marker is valid, matcher whole plus unmarked-only uploads when partial — with the reader owned by matching rather than verification. The operator ruled the frequency bet in the affirmative: preemption mid-verification is an expected event and resumability from the middle of verification is a requirement, so a resume that re-pays a finished stage is a defect, not an accepted cost.
- **The unsuccessful report's shape** (was question 3): dissolved into settled design 12. The omission was ruled an oversight — a FAILED job's report carries `phase_timings` and `pipeline_version` so an operator can see where time went — and the fix rides the refactor as a sanctioned behavior change rather than landing as its own commit.
- **Boundary enforcement** (was question 4): withdrawn by ruling. No mechanism — no import-surface test, no import-linter. The refactor satisfies settled design 2's import surface at landing, future breaks are a review concern, and the question's framing premise that the invariant be mechanically checked was rejected. The invariant stands as prose.

## Deliberately deferred (not open)

- **Per-batch matcher driving** — restructuring `make_local_feature_matcher_for_arrays` in `placeframe_core` so match batches can run per machine. Reopen when a real multi-GPU matching fan-out is built. It is also what partial-shard resume during matching would need; settled design 11's full-skip covers only the after-matching window.
- **Cross-machine `deterministic_seed` derivation** — per-stage seeds derived from the job seed. Reopen with actual distribution; today the seed is process-global and the worker is single-process.
- **Verification fan-out via per-shard COLMAP DB assembly** — cameras/images/keypoints for a shard's frame pairs plus match rows from shards, final parity DB assembled at the end. The verification/sfm split keeps the door open; the design is not worked.
- **Dispatch transport, worker addressing, pool lifecycle** — no fleet exists; the gpu-orchestrator arbitrates one GPU slot.
- **Marker-gating `features.h5` to skip encode on resume** — encode is CPU-cheap next to the matcher; a micro-optimization.

## Consequences

- The refactor lands as one code commit (module moves, `JobContext`, matching's full-skip reader, the unsuccessful-report fix, the canonicalization stage and its tests) and one prose commit (the `workloads/reconstructor/AGENTS.md` layout tree, the phase-ownership rule, and the boundary rule). The canonicalization split adds the `canonicalizing_images` value to the Postgres `reconstruction_phase` enum, which flows to the lease-server and api wire through regenerated datamodels and clients — codegen commits follow their canonical messages; `uv run --locked scripts/preflight.py` before claiming CI-clean.
- `main.py`'s `worker_loop`, result routing, heartbeat, and SIGTERM path are untouched. The canonicalization split's wire change reaches the api and lease-server specs as an enum value only (no handwritten route code anywhere) and forces the capture-tool companion change — a new `ReconstructionPhase` arm in the phone's status label and a client pin bump — the shape the lifecycle ADR's consequence list already describes.
- The lifecycle ADR and its plan keep their recorded fates (the operator's decision); this ADR cites them by settled-design number and both remain at the repo root.
- A future distributed verification (settled design 11's reader plus the deferred fan-out) rides this boundary with zero lease-server changes — the lifecycle law already tolerates anonymous shard writers, and this ADR's stage contract is the same contract a dispatched worker satisfies.
