---
updated: 2026-12-03
---

# Ruleset conformance execution plan

Linear execution plan for conforming the `job-lifecycle` branch to `code.md` and `comments-v2.md` (both at `/workspace`, the pulsar mount root). The rulesets are the design authority for code shape and comments; this file is the sequencing authority and the progress record. The operator rulings in "Rulings" are settled and are not to be re-deliberated during execution. There is no separate ADR: the rulesets plus the rulings below are the design.

Pre-execution record: the export-backend verb was excised from the branch (33 commits over merge-base `8f1db809`, backup `job-lifecycle-pre-rebase-4`), and the rulesets carry the stripping protocol, the using-type ordering, the ternary ruling, the view/do class ruling, and the Python-only class-ban scope.

## Session mechanics

1. **Entry.** A session executing this plan reads this file first, then `/workspace/code.md` and `/workspace/comments-v2.md`, then the phase's steps. The first action after reading is `git status` at `/workspace/placeframe` on branch `job-lifecycle`; the tree must be clean before starting a phase. If it is not, stop and report.
2. **Execute exactly one phase.** Phases run in numbered order. Never start a phase whose status is `done`, never run two phases in one session, never reorder. Each phase is sized for one session's fresh context.
3. **Partial phases.** If a phase cannot finish in the session, stop at a clean commit boundary, set its status to `in progress`, append a one-line resume note under the phase heading stating the last completed step, commit the plan update, and yield.
4. **Commits.** Commit as you go, one logical step per commit. Prose (`.md`) and code never share a commit. Codegen commits are standalone with canonical messages. Subjects under 72 characters, no body, no trailers. Never push — the operator pushes. History rewriting happens only through this plan's conformance-rebase mechanics, always from a fresh backup branch.
5. **Yield.** At phase end: run the phase's Verification block, set the phase status to `done` with the date and the last commit SHA, commit the plan update as its own prose commit, then yield with a summary that lists every error encountered and how it was resolved.
6. **Ambiguity rule.** If the code contradicts a ruling in a way this plan does not anticipate, or a step cannot be executed as written, stop and surface it in the yield. Do not improvise design decisions.

## Environment facts for every session

- Repo root `/workspace/placeframe`, branch `job-lifecycle`.
- uv is pinned at 0.12.15; the sandbox's `/usr/local/bin/uv` (0.11.14) shadows the user install — invoke as `PATH="$HOME/.local/bin:$PATH" uv run ...`.
- Rulesets: `/workspace/code.md`, `/workspace/comments-v2.md`. They supersede the `agent-style-guides` code-quality and commenting guides for this work; AGENTS-SHARED still governs suppressions, commit discipline, and doc tiers.
- Lint/type/format: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`. Tests: `uv run pytest <path>` scoped per phase; the full battery runs only in phase 8.
- Conformance rebases reference commits by subject (SHAs churn between phases); resolve the current SHA at execution time with `git log --oneline 8f1db809..HEAD`.

## Rulings

1. **Tiers.**
   - **Tier A** (full comments-v2 outlines via the stripped-file protocol): the modules under `workloads/reconstructor/src/reconstructor/` (all 23), `workloads/lease-server/src/routers/leases.py`, and `workloads/gpu-orchestrator/src/orchestrator.py`. Trivial functions take no comment.
   - **Tier B** (form conformance only on existing comments — absorb the reason into the step name or drop it; never add outlines): every other branch-changed production file — the api routers, the lease-server remainder, gpu-orchestrator `main.py`/`settings.py`, `scripts/src/scripts/{fit_calibration,generate_datamodels,gpu_policy,reconstruction,tune_reconstruction}.py`, `packages/python/core/src/placeframe_core/{h5,opq}.py`, and `stack/score/**` (the audit found it conformant — verify only). Facts no step name can carry move into the co-located `AGENTS.md` as prose.
2. **Tests are excluded** from comment and code-quality auditing. Mechanical updates (imports, call syntax, construction) are permitted only where a production change breaks them.
3. **Inline default.** Every single-call-site function inlines into its caller, with code.md's cascade rules. Sanctioned exceptions: the `run_reconstruction` stage entry functions; framework sinks (a coroutine handed to `asyncio.run`, typer commands, pydantic validators, litestar handlers, signal handlers, created tasks, thread targets); recursion; `partition_verification_shards` and `read_match_shard` (operator-granted — pure functions with direct unit tests); the `placeframe_core` public API (cross-repo consumers).
4. **Class ban (Python only; data shapes plus views).** Keep `OptionsBuilder` as the views-POD (its view methods are its interface; the accessor-inlining ruling is superseded for it; delete the dead `final_bundle_adjustment_options`). `Rig` becomes a frozen `@dataclass` with a `build_rig()` module function (the constructor body moves there). Convert:
   - `Orchestrator` → `LoopState` dataclass (all fields public; the three properties become fields), a frozen `BootSnapshot` for the five boot copies, a `make_state()` factory, and module functions over `state` (bodies move line-for-line); `main.py` holds `_state: LoopState | None` as bottom wiring, routes call the functions.
   - `ReconstructionPublisher` → `PublisherState` dataclass + module functions. The flusher tier — `ProgressFlusher`, `AsyncProgressFlusher`, and the dead `SyncProgressFlusher` — is deleted outright; the publisher takes `api` and `loop`, and the three-line `run_coroutine_threadsafe` dispatch inlines into its flush function.
   - `ArtifactUploader` → `UploaderState` dataclass + module functions; the drain thread starts explicitly at the construction site (`Thread(target=drain_loop, args=(state,))`), never inside a constructor; `delete_shard_prefix`, `compute_options_hash`, and `_build_marker_body` stay module functions.
   - `IncrementalMappingProgress` → a small mutable dataclass + two module functions bound at the `incremental_mapping` call with `functools.partial`.
   - `MetricsBuilder` dissolves: a mutable `ReconstructionMetrics` (pydantic) rides `JobContext`, and the two build method bodies inline into their single call sites (`verify_geometry`, `reconstruct`).
   - `WorkerState` is already a dataclass; `JobContext`, the stage result dataclasses, `ShardMarker`, `_Upload`/`_ShardUpload`, `QueueSample`, `BootState`'s successor, and `LeaseLostError` are permitted kinds and stay.
   - No exception clause enters code.md.
5. **Typing.** `s3_client: S3Client` via `TYPE_CHECKING` imports from `mypy_boto3_s3` (the seam `placeframe_common.boto_clients.create_s3_client` already returns that type); `workloads/reconstructor/pyproject.toml` changes `boto3-stubs[batch]` → `[s3]`; `Future[Any]` → `Future[None]`; `h5._create_dataset` takes an `NDArray`; the `Request[str, dict[str, Any], Any]` annotation becomes concrete.
6. **Suppressions.** A `pycolmap_types.py` wrapper module (`# noqa-wrapper:` header, typed accessors for the points3D/frames/pose reads) replaces the sfm.py and metrics_builder.py casts and bare ignores. The duplicated torch import ignore in `feature_extraction.py` is deleted (the `neural_networks/models.py` seam already carries it). `_aliked_model` is typed at the `neural_networks` seam or behind a `# noqa-wrapper:` module naming the model surface actually used — pick the smaller.
7. **Dead code.** Delete `SyncProgressFlusher` and `OptionsBuilder.final_bundle_adjustment_options`.
8. **Codegen invariance.** Comment- and shape-only edits must not change generated output; wire signatures do not change; the three canonical codegen commits stay standalone and remain no-op regens at their positions.

## Conformance mechanics

The branch keeps its commit structure: same subjects, same order, same count. Conformance lands folded into the branch's existing commits; only where a fold is impossible does one new code commit land at the logical point, flagged in the yield.

Per phase:

1. Backup: `git branch job-lifecycle-pre-conformance-<n> job-lifecycle` (n = the phase number).
2. Resolve the phase's fold commits by subject to current SHAs.
3. Run an edit-stop rebase: `GIT_SEQUENCE_EDITOR="sed -i -e 's/^pick <sha> edit <sha>/' ..." git rebase -i 8f1db809` with an edit stop at each fold commit (sequence editing is a git mechanic, not inline scripting).
4. At each stop: apply the conformance changes for the files that commit shaped — shape fixes on the lines it introduced, the ruled class rewrites whole, Tier A outlines on the file state the commit left — then `git commit --amend --no-edit` and `git rebase --continue`. Mechanical test updates fold into the commits that introduced the affected tests.
5. Finish: tree clean. `git diff job-lifecycle-pre-conformance-<n> job-lifecycle` must show only conformance deltas (shape, comments, typing, the ruled class rewrites, mechanical test updates) and must never touch `packages/generated/` or `stack/generated/`.
6. Prose: fact moves into co-located `AGENTS.md` files fold into the branch's agent-docs commit ("Update agent docs for job lifecycle, stage split, and GPU orchestration"). The plan-status update is the session's closing commit at the tip.

Fixable-surface law: at a stop, shape and comment-form fixes apply to the lines that commit introduced. Feature-shaped rewrites (the class conversions) fold whole into the last commit that shaped the file. A file's Tier A outline lands at the commit that left the file in the shape it carries at the tip.

## The stripped-file protocol (Tier A)

1. The session materializes stripped copies from the tree at the active edit stop: `PATH="$HOME/.local/bin:$PATH" uv run strip-source strip <files...> --out /tmp/opencode/<phase>/`.
2. The writer agent receives only the stripped-copy paths plus prose (this plan, the co-located `AGENTS.md`, the ADRs at the repo root) and the two rulesets. It never opens the repo originals — the old comments and the old blank-line grouping both state the old outline, and reading either one poisons the new one. It follows comments-v2's write procedure and emits complete rewritten files.
3. The fold gate: `uv run strip-source check <original> <rewritten>` — the two stripped forms must be byte-identical (the rewrite adds comments and blank lines and changes nothing else). A writer that cannot pass without touching code stops and reports.
4. A separate comments audit agent judges the landed comments per comments-v2's audit procedure — extract the comments in order, restate the function from them alone, emit the restatement in the report. It may see the new comments.

## Status

| # | Phase | Status | Completed |
|---|---|---|---|
| 0 | Stripper tool | done | 2026-12-03, 138a62c2 |
| 1 | gpu-orchestrator rewrite and comments | pending | |
| 2 | lease-server comments and form | pending | |
| 3 | api, core, and scripts form pass | pending | |
| 4 | reconstructor wire-side shape | pending | |
| 5 | reconstructor pipeline-side shape | pending | |
| 6 | Tier A comments, extraction and training side | pending | |
| 7 | Tier A comments, verification and SfM side | pending | |
| 8 | Endgame verification and handoff | pending | |

## Phase 0 — Stripper tool

Goal: `strip-source` exists with both modes and tests.

Steps:

1. `scripts/src/scripts/strip_source.py`, a typer app:
   - `strip <files...> --out <dir>`: write `<dir>/<name>` for each input with every comment deleted and every blank line deleted. Strip via the stdlib `tokenize` module (comment tokens dropped, whitespace-only lines dropped) so `#` inside string literals survives; the transform is deterministic, never re-typed.
   - `check <original> <rewritten>`: exit 0 iff stripping both inputs yields identical bytes.
2. Entry point in `scripts/pyproject.toml`: `strip-source = "scripts.strip_source:app"`.
3. Tests `scripts/tests/test_strip_source.py`: full-line comments, trailing comments, `#` inside strings, blank-line removal, check-mode identity and difference.
4. Document the verb in `scripts/AGENTS.md` (prose commit at the tip).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest scripts/tests`.

## Phase 1 — gpu-orchestrator rewrite and comments

Folds: the rewrite and mechanical test updates fold into "Rewrite the gpu-orchestrator around GPU slots and provisions"; the doc rewrite into the agent-docs commit; later knob commits take their own deltas.

Steps:

1. Backup branch `job-lifecycle-pre-conformance-1`.
2. Edit-stop rebase at the orchestrator-rewrite commit. At the stop:
   1. Rewrite `orchestrator.py` per ruling 4: `LoopState` + frozen `BootSnapshot` + `make_state()` + the module functions (bodies line-for-line, `self.x` → `state.x`, `self.state.x` → `state.x`). Apply the inline default to the single-call-site functions (`record_heartbeat` and `set_policy_values` inline into their routes; `_poll_queue_sample` into `run_forever`).
   2. Rewire `main.py`: `_state: LoopState | None` at the bottom; `_state_or_raise()`; the routes call module functions (`to_thread(localizer_address, state)`); `bootstrap` calls `make_state` and `create_task(run_forever(_state))`.
   3. Mechanically update the gpu-orchestrator tests (construction and call syntax only; no style work).
   4. Tier A on `orchestrator.py` via the stripped-file protocol, after the shape work.
   5. Tier B form pass on `main.py` and `settings.py`.
3. Continue the rebase; conform later commits' deltas on these files.
4. Rewrite the gpu-orchestrator `AGENTS.md` Shape section for the classless shape (folds into the agent-docs commit).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/gpu-orchestrator scripts/tests`, all strip checks green, `git diff job-lifecycle-pre-conformance-1 job-lifecycle` confined to the ruled deltas.

## Phase 2 — lease-server comments and form

Folds: "Rewrite lease lifecycle with fencing, refusal channel, and heartbeats" and the later lease commits.

Steps:

1. Backup branch; edit-stop rebase at the lifecycle rewrite. At the stop:
   1. Rewrite the `error_lease` if/else as sequential arms; move `render_lease_refusal` below its wiring-level caller (leaf helpers at the bottom).
   2. Tier A on `leases.py` via the stripped-file protocol.
   3. Tier B on `queue_state.py` and `settings.py` (the audit found them conformant — likely zero edits).
   4. Absorb-or-drop on any comment the later lease commits introduced.
2. Continue; conform later deltas (grant round-trip, score-valve touches).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/lease-server`, strip checks green.

## Phase 3 — api, core, and scripts form pass

Folds: per file ownership — "Replace the reconstruction retry route with pause and resume", "Refuse capture and reconstruction deletes with 409s and delete the tar", "Surface localizer unavailability and Retry-After through FilterHealth", "Retry refused localizer connections once before the 503", "Clean up consumers of the required capture_session_id", the core and scripts commits.

Steps (Tier B, at the respective stops):

1. api: invert the nested ifs (`capture_sessions.py` update path and `_create_capture`; `reconstructions.py` create/delete/list paths); move the leaf helpers below their callers and the S3 wiring to the bottom in `reconstructions.py`; inline the three single-call-site helpers (`request_localizations`, `_validate_capture_session_tar`, `_validate_temporal_coverage`); make the `Request` annotation concrete; absorb-or-drop on the violating comment blocks.
2. core: `h5._create_dataset` takes an `NDArray`; absorb-or-drop in `h5.py`/`opq.py`.
3. scripts: audit the five changed verbs against code.md and fix what their commits introduced.
4. Evicted facts move into the co-located `AGENTS.md` files (folds into the agent-docs commit).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/api packages/python/core scripts/tests`.

## Phase 4 — reconstructor wire-side shape

Folds: "Migrate the reconstructor to the fenced lease wire" (publisher and flusher tier), "Add bounded async artifact uploader with marker-last shards" (uploader), "Echo the granted lease attempt via RETURNING and test the round trip", "Wire the worker loop to the uploader and shard resume" (main.py), "Raise LeaseLostError from the SfM progress callbacks" (raise sites).

Steps:

1. Delete the flusher tier; `PublisherState` + module functions taking `api`/`loop`; the dispatch inlines into the flush function; `mark_lease_lost` and `raise_if_lease_lost` as functions.
2. `UploaderState` + module functions; the drain thread starts explicitly at the grant site in `worker_loop`; stage call sites change to function syntax (JobContext carries the state).
3. `main.py`: entry point and ordering per code.md; `worker_loop` inlines into `_run_worker` (one call site, not a framework sink — `_run_worker` itself is the `asyncio.run` coroutine and stays); `_delete_shards_after_success` inlines.
4. S3 typing per ruling 5, including the `boto3-stubs` extra.
5. Mechanical test updates (`test_uploader.py`, the grant round-trip tests).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor`.

## Phase 5 — reconstructor pipeline-side shape

Folds: "Split the reconstructor pipeline into per-stage modules", "Add the canonicalization stage with its own phase and shards", "Raise LeaseLostError from the SfM progress callbacks" (IncrementalMappingProgress), the shard-IO commits, per the last-commit-that-shaped-the-file rule.

Steps:

1. `IncrementalMappingProgress` → dataclass + two module functions bound with `functools.partial`.
2. `MetricsBuilder` dissolves per ruling 4; the build bodies inline into `verify_geometry` and `reconstruct`; `context.metrics` carries the pydantic model.
3. `Rig` → frozen dataclass + `build_rig()`; `OptionsBuilder` keeps its views; delete the dead method.
4. Inline the non-sanctioned single-call-site functions: verification's `replay_verification_shard`, `harvest_verification_shard_files`, `delete_match_rows`, `_apply_vio_em_check`; `sfm._registered_frames`; `uploader.delete_shard_prefix` into its caller; the publisher's `heartbeat` and `finalize_timings`. Leave every sanctioned exception and the `placeframe_core` API alone.
5. `pycolmap_types.py` wrapper and the torch/model seam per ruling 6.
6. Type ordering per "the using type comes first".
7. Mechanical test updates (`test_rig.py`, `test_verification_shards.py`, `test_matching.py`, `test_sfm.py`).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor packages/python/core`.

## Phase 6 — Tier A comments, extraction and training side

Modules: `run_reconstruction`, `job_context`, `prepare`, `canonicalization`, `feature_extraction`, `pair_generation`, `pairs`, `opq_training`, `pq_training`, `options_builder`, `keyframes`, `rig`, `settings`, `lease_client_types`. The trivial modules will yield few or no comments — that is correct.

Steps: for each module, at its last-shaping commit's edit stop: strip, writer agent (stripped copies only), strip-check gate, amend, continue. After the rebase: the comments audit agent per module (restatements in the report). Evicted facts move into `workloads/reconstructor/AGENTS.md` (folds into the agent-docs commit).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor`, all strip checks green, diff confined.

## Phase 7 — Tier A comments, verification and SfM side

Modules: `matching`, `verification`, `sfm`, `shards`, `uploader`, `progress_publisher`, `main` (including the metric bodies inlined in phase 5).

Same mechanics as phase 6.

Verification: same scoped battery.

## Phase 8 — Endgame verification and handoff

1. `PATH="$HOME/.local/bin:$PATH" uv run --locked scripts/preflight.py` (timeout 600000) — full battery including the database container and codegen staleness. Fix anything it raises (fix, commit, rerun).
2. `git log --oneline 8f1db809..HEAD`: the canonical codegen commits stand alone; the subject set matches the pre-conformance set.
3. Update this plan: all phases `done`.
4. Yield with the handoff: the branch (`job-lifecycle`) and its HEAD SHA for the operator to push; the boatyard `replicas-annotation` dependency unchanged (unpushed at `/workspace/boatyard`); every error encountered across the phase and its resolution.

## Out of scope (do not do)

- The C# editor tests and `VisualPositioningSystem.cs` — the class ban is Python-only and no C# control-flow pass was requested.
- Test style of any kind — mechanical breakage fixes only.
- The localizer service (not touched by this branch).
- Any wire, schema, or OpenAPI change; any migration; any score-artifact regeneration.
- Any new exception clause in code.md.
