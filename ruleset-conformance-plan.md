---
updated: 2026-12-03
---

# Ruleset conformance execution plan

Linear execution plan for conforming the `job-lifecycle` branch to `code.md` and `comments-v2.md` (both at `/workspace`, the pulsar mount root). The rulesets are the design authority for code shape and comments; this file is the sequencing authority and the progress record. The operator rulings in "Rulings" are settled and are not to be re-deliberated during execution. There is no separate ADR: the rulesets plus the rulings below are the design.

Pre-execution record: the export-backend verb was excised from the branch (33 commits over merge-base `8f1db809`, backup `job-lifecycle-pre-rebase-4`), and the rulesets carry the stripping protocol, the using-type ordering, the ternary ruling, the view/do class ruling, and the Python-only class-ban scope. 2026-12-03, mechanics revision: the flow moved from per-phase edit-stop rebases to fixups — every conformance change lands at the tip as a `git commit --fixup` referencing its fold target, nothing rewrites history mid-run, and the single `--autosquash` rebase (phase 8) folds the fixups at the end. 2026-12-03, state-shape revision (operator ruling): the gpu-orchestrator state class is `OrchestratorState`, not `LoopState`, and `BootState` inlines into it — no frozen `BootSnapshot` successor; the boot copies are plain state fields. 2026-12-03, sizing split: phase 3's first session peaked at 253,552 tokens (over the orchestrator's 200K envelope); its commits were discarded and the phase split into 3a (api) and 3b (core and scripts), each sized for one fresh context.

## Session mechanics

1. **Entry.** A session executing this plan reads this file first, then `/workspace/code.md` and `/workspace/comments-v2.md`, then the phase's steps. The first action after reading is `git status` at `/workspace/placeframe` on branch `job-lifecycle`; the tree must be clean before starting a phase. If it is not, stop and report.
2. **Execute exactly one phase.** Phases run in numbered order. Never start a phase whose status is `done`, never run two phases in one session, never reorder. Each session — phase, writer, or audit — is sized for one session's fresh context.
3. **Partial phases.** If a phase cannot finish in the session, stop at a clean fixup boundary, set its status to `in progress`, append a one-line resume note under the phase heading stating the last completed step, commit the plan update, and yield.
4. **Commits.** All conformance work lands at the tip as fixup commits referencing their fold targets: `git commit --fixup <target>`. Prose (`.md`) and code never share a commit — a fixup of a code commit touches code, a fixup of the agent-docs commit touches prose. Fixup subjects are generated (`fixup! <target subject>`) and exempt from the subject rules; every other commit keeps subjects under 72 characters, no body, no trailers. The plan-status update is its own prose commit. Never push — the operator pushes. Never rebase, amend, or otherwise rewrite history mid-run: the single `--autosquash` rebase belongs to phase 8, and a mid-run rewrite dangles every fixup target above it.
5. **Yield.** At phase end the closing session runs the phase's Verification block, sets the phase status to `done` with the date and the last commit SHA, commits the plan update as its own prose commit, then yields with a summary that lists every error encountered and how it was resolved. For Tier A phases the closing session is the final audit session; for every other phase it is the phase session itself.
6. **Ambiguity rule.** If the code contradicts a ruling in a way this plan does not anticipate, or a step cannot be executed as written, stop and surface it in the yield. Do not improvise design decisions.
7. **No self-spawning.** A session executing this plan never spawns subagents. Where a phase's steps call for writer or audit agents, the session yields to the orchestrator instead: the phase session materializes the phase's stripped copies and yields a module report (module list, fixup target per module, stripped-copy paths), and the orchestrator spawns the writers, gates them, and lands their output through audit sessions.

## Environment facts for every session

- Repo root `/workspace/placeframe`, branch `job-lifecycle`.
- uv is pinned at 0.12.15; the sandbox's `/usr/local/bin/uv` (0.11.14) shadows the user install — invoke as `PATH="$HOME/.local/bin:$PATH" uv run ...`.
- Rulesets: `/workspace/code.md`, `/workspace/comments-v2.md`. They supersede the `agent-style-guides` code-quality and commenting guides for this work; AGENTS-SHARED still governs suppressions, commit discipline, and doc tiers.
- Lint/type/format: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`. Tests: `uv run pytest <path>` scoped per phase; the full battery runs only in phase 9.
- Fold targets are referenced by subject and resolved to SHAs with `git log --oneline 8f1db809..HEAD`. SHAs are stable for the whole run — nothing rewrites history until phase 8 — so a target resolved once stays valid; `git commit --fixup ':/<subject prefix>'` also works.
- The run-level backup branch is `job-lifecycle-pre-conformance`, created once before phase 1. Per-phase recovery resets to the pre-phase tip and discards only that phase's fixups; the base never moves.

## Rulings

1. **Tiers.**
   - **Tier A** (full comments-v2 outlines via the stripped-file protocol): the modules under `workloads/reconstructor/src/reconstructor/` (all 23), `workloads/lease-server/src/routers/leases.py`, and `workloads/gpu-orchestrator/src/orchestrator.py`. Trivial functions take no comment.
   - **Tier B** (form conformance only on existing comments — absorb the reason into the step name or drop it; never add outlines): every other branch-changed production file — the api routers, the lease-server remainder, gpu-orchestrator `main.py`/`settings.py`, `scripts/src/scripts/{fit_calibration,generate_datamodels,gpu_policy,reconstruction,tune_reconstruction}.py`, `packages/python/core/src/placeframe_core/{h5,opq}.py`, and `stack/score/**` (the audit found it conformant — verify only). Facts no step name can carry move into the co-located `AGENTS.md` as prose.
2. **Tests are excluded** from comment and code-quality auditing. Mechanical updates (imports, call syntax, construction) are permitted only where a production change breaks them.
3. **Inline default.** Every single-call-site function inlines into its caller, with code.md's cascade rules. Sanctioned exceptions: the `run_reconstruction` stage entry functions; framework sinks (a coroutine handed to `asyncio.run`, typer commands, pydantic validators, litestar handlers, signal handlers, created tasks, thread targets); recursion; `partition_verification_shards` and `read_match_shard` (operator-granted — pure functions with direct unit tests); the `placeframe_core` public API (cross-repo consumers).
4. **Class ban (Python only; data shapes plus views).** Keep `OptionsBuilder` as the views-POD (its view methods are its interface; the accessor-inlining ruling is superseded for it; delete the dead `final_bundle_adjustment_options`). `Rig` becomes a frozen `@dataclass` with a `build_rig()` module function (the constructor body moves there). Convert:
    - `Orchestrator` → `OrchestratorState` dataclass (all fields public; the three properties become fields; `BootState` inlines into it — its fields become `OrchestratorState` fields, the class and any successor class disappear, and the `boot_*` copies are plain state fields), a `make_state()` factory over the boot values, and module functions over `state` (bodies move line-for-line); `main.py` holds `_state: OrchestratorState | None` as bottom wiring, routes call the functions.
   - `ReconstructionPublisher` → `PublisherState` dataclass + module functions. The flusher tier — `ProgressFlusher`, `AsyncProgressFlusher`, and the dead `SyncProgressFlusher` — is deleted outright; the publisher takes `api` and `loop`, and the three-line `run_coroutine_threadsafe` dispatch inlines into its flush function.
   - `ArtifactUploader` → `UploaderState` dataclass + module functions; the drain thread starts explicitly at the construction site (`Thread(target=drain_loop, args=(state,))`), never inside a constructor; `delete_shard_prefix`, `compute_options_hash`, and `_build_marker_body` stay module functions.
   - `IncrementalMappingProgress` → a small mutable dataclass + two module functions bound at the `incremental_mapping` call with `functools.partial`.
   - `MetricsBuilder` dissolves: a mutable `ReconstructionMetrics` (pydantic) rides `JobContext`, and the two build method bodies inline into their single call sites (`verify_geometry`, `reconstruct`).
    - `WorkerState` is already a dataclass; `JobContext`, the stage result dataclasses, `ShardMarker`, `_Upload`/`_ShardUpload`, `QueueSample`, and `LeaseLostError` are permitted kinds and stay.
   - No exception clause enters code.md.
5. **Typing.** `s3_client: S3Client` via `TYPE_CHECKING` imports from `mypy_boto3_s3` (the seam `placeframe_common.boto_clients.create_s3_client` already returns that type); `workloads/reconstructor/pyproject.toml` changes `boto3-stubs[batch]` → `[s3]`; `Future[Any]` → `Future[None]`; `h5._create_dataset` takes an `NDArray`; the `Request[str, dict[str, Any], Any]` annotation becomes concrete.
6. **Suppressions.** A `pycolmap_types.py` wrapper module (`# noqa-wrapper:` header, typed accessors for the points3D/frames/pose reads) replaces the sfm.py and metrics_builder.py casts and bare ignores. The duplicated torch import ignore in `feature_extraction.py` is deleted (the `neural_networks/models.py` seam already carries it). `_aliked_model` is typed at the `neural_networks` seam or behind a `# noqa-wrapper:` module naming the model surface actually used — pick the smaller.
7. **Dead code.** Delete `SyncProgressFlusher` and `OptionsBuilder.final_bundle_adjustment_options`.
8. **Codegen invariance.** Comment- and shape-only edits must not change generated output; wire signatures do not change; the three canonical codegen commits stay standalone and remain no-op regens at their positions.

## Conformance mechanics

The branch keeps its commit structure: same subjects, same order, same count. No history is rewritten mid-run; every conformance change lands at the tip as a fixup commit referencing the commit it folds into, and the single phase-8 `--autosquash` rebase distributes them. Only where a fold is impossible does one new code commit land at the logical point, flagged in the yield. The impossible-fold case is live for `pairs.py` and `keyframes.py` (operator-confirmed 2026-12-04): their content was last shaped pre-branch and the tip-most path-touching commit is a pre-merge-base rename outside the fixup range, so their Tier A outlines land as one new code commit each at the tip, and the phase-8/9 subject-set checks count them.

Per phase:

1. Backup: `git branch job-lifecycle-pre-conformance job-lifecycle` — once per run, before phase 1's first fixup.
2. Resolve the phase's fold targets by subject to current SHAs (`git log --oneline 8f1db809..HEAD`); they stay valid until phase 8.
3. The phase session applies the phase's conformance changes at the tip, each as `git commit --fixup <target>`, under the attribution law: shape and comment-form fixes for lines a target introduced fixup that target (check what it introduced with `git show <target>`); feature-shaped rewrites (the class conversions) fixup the last commit that shaped the file; a file's Tier A outline fixups the tip-most commit that shaped the file, including earlier fixups (`git log -1 --format=%H -- <file>`); mechanical test updates fixup the commits that introduced the affected tests.
4. The phase session materializes stripped copies from the tip tree for the phase's Tier A modules and yields the module report (the stripped-file protocol).
5. The writer agents (spawned by the orchestrator, one module at a time, `/tmp`-sealed) emit complete rewritten files; the orchestrator gates each with `strip-source check`.
6. The audit sessions land the gated output — copy the file over the repo original, `git commit --fixup <target>` — and judge the landed comments. The phase's closing audit session runs the Verification block, flips the status, and commits the plan update. Non-Tier A phases skip steps 4–6: the phase session runs its Verification block and flips the status itself.
7. Prose: fact moves into co-located `AGENTS.md` files fixup the agent-docs commit ("Update agent docs for job lifecycle, stage split, and GPU orchestration"). The plan-status update is the session's closing commit at the tip.
8. Finish (phase-level): tree clean. The phase's cumulative diff (`git diff <pre-phase SHA>..HEAD`) must show only conformance deltas (shape, comments, typing, the ruled class rewrites, mechanical test updates, the AGENTS.md prose) and must never touch `packages/generated/` or `stack/generated/`.

Fixable-surface law: attribution follows the lines a target introduced. Feature-shaped rewrites (the class conversions) fold into the last commit that shaped the file. A file's Tier A outline folds into the tip-most commit that shaped the file, including earlier fixups.

## The stripped-file protocol (Tier A)

1. The phase session materializes stripped copies from the tip tree (after the phase's shape fixups have landed): `PATH="$HOME/.local/bin:$PATH" uv run strip-source strip <files...> --out /tmp/opencode/<phase>/`. It then yields the module report to the orchestrator.
 2. The orchestrator spawns the writer agents, one module at a time. A writer receives only the stripped-copy path plus prose (this plan, the co-located `AGENTS.md`, the ADRs at the repo root) and the two rulesets. It never opens the repo originals — the old comments and the old blank-line grouping both state the old outline, and reading either one poisons the new one. It follows comments-v2's write procedure and emits the complete rewritten file to `/tmp/opencode/<phase>/rewritten/`.
    **Suppression inventory (2026-12-04 revision):** the stripper deletes `# noqa` / `# pyright: ignore` / `# type: ignore` comments with all the rest, so the orchestrator's writer prompt also carries the original's live suppression inventory — each surviving directive with its code site. The writer restores the directives bare at the same code sites; they are annotations, not outline prose, and restoring them changes only comments, so the strip gate stays green (the writer self-verifies with a scoped `ruff check` against its `/tmp` output using the repo config). Rationale prose that lived inside a suppression comment is not restored — its fact is an evicted fact like any other.
3. The fold gate: the orchestrator runs `uv run strip-source check <original> <rewritten>` — the two stripped forms must be byte-identical (the rewrite adds comments and blank lines and changes nothing else). A failed gate returns to its writer to fix; a writer that cannot pass without touching code stops and reports. A pass goes to the audit session, which lands the file.
4. The audit session lands the gated file, then judges the landed comments per comments-v2's audit procedure — extract the comments in order, restate the function from them alone, emit the restatement in the report. It may see the new comments.

## Status

| # | Phase | Status | Completed |
|---|---|---|---|
| 0 | Stripper tool | done | 2026-12-03, 138a62c2 |
| 1 | gpu-orchestrator rewrite and comments | done | 2026-12-03, 72a7e32d |
| 2 | lease-server comments and form | done | 2026-12-03, 28e17d2c |
| 3a | api form pass | done | 2026-12-03, 1cae1e26 |
| 3b | core and scripts form pass | done | 2026-12-04, e33e2eba |
| 4 | reconstructor wire-side shape | done | 2026-12-04, 92631f5c |
| 5 | reconstructor pipeline-side shape | done | 2026-12-04, 9c714723 |
| 6 | Tier A comments, extraction and training side | done | 2026-12-04, 00389984 |
| 7 | Tier A comments, verification and SfM side | done | 2026-12-04, 115ad0bd |
| 8 | Fixup rebase | done | 2026-12-04, 20722683 |
| 9 | Endgame verification and handoff | done | 2026-12-04, 5e1c8cbd |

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

Fold targets: the rewrite and mechanical test updates fold into "Rewrite the gpu-orchestrator around GPU slots and provisions"; the doc rewrite into the agent-docs commit; later knob commits take their own deltas.

Steps:

1. Create the run-level backup branch `job-lifecycle-pre-conformance` (Conformance mechanics 1).
2. Fixup "Rewrite the gpu-orchestrator around GPU slots and provisions" with the phase's code work:
   1. Rewrite `orchestrator.py` per ruling 4: `OrchestratorState` (with `BootState` inlined — no successor class) + `make_state()` + the module functions (bodies line-for-line, `self.x` → `state.x`, `self.state.x` → `state.x`). Apply the inline default to the single-call-site functions (`record_heartbeat` and `set_policy_values` inline into their routes; `_poll_queue_sample` into `run_forever`).
   2. Rewire `main.py`: `_state: OrchestratorState | None` at the bottom; `_state_or_raise()`; the routes call module functions (`to_thread(localizer_address, state)`); `bootstrap` calls `make_state` and `create_task(run_forever(_state))`.
   3. Mechanically update the gpu-orchestrator tests (construction and call syntax only; no style work).
3. Tier B form pass on `main.py` and `settings.py` — fixups of the commits that introduced the violating comments.
4. Materialize the stripped copy for `orchestrator.py` (Conformance mechanics 4) and yield the module report.
5. Rewrite the gpu-orchestrator `AGENTS.md` Shape section for the classless shape — fixup the agent-docs commit.
6. Conform later commits' deltas on these files as fixups of those commits.

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/gpu-orchestrator scripts/tests`, all strip checks green, the phase's cumulative diff confined to the ruled deltas. The closing audit session runs this block.

## Phase 2 — lease-server comments and form

Fold targets: "Rewrite lease lifecycle with fencing, refusal channel, and heartbeats" and the later lease commits.

Steps:

1. Fixup "Rewrite lease lifecycle with fencing, refusal channel, and heartbeats": rewrite the `error_lease` if/else as sequential arms; move `render_lease_refusal` below its wiring-level caller (leaf helpers at the bottom).
2. Tier B on `queue_state.py` and `settings.py` (the audit found them conformant — likely zero edits) — fixups of their shaping commits.
3. Absorb-or-drop on any comment the later lease commits introduced — fixups of those commits.
4. Conform later deltas (grant round-trip, score-valve touches) — fixups of those commits.
5. Materialize the stripped copy for `leases.py` (after the shape work) and yield the module report.

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/lease-server`, strip checks green. The closing audit session runs this block.

## Phase 3a — api form pass

Fold targets: per file ownership — "Replace the reconstruction retry route with pause and resume", "Refuse capture and reconstruction deletes with 409s and delete the tar", "Retry refused localizer connections once before the 503", "Clean up consumers of the required capture_session_id" ("Surface localizer unavailability and Retry-After through FilterHealth" touches only the out-of-scope C# file).

Steps (Tier B, as fixups of the respective fold targets):

1. api: invert the nested ifs (`capture_sessions.py` update path and `_create_capture`; `reconstructions.py` create/delete/list paths); move the leaf helpers below their callers and the S3 wiring to the bottom in `reconstructions.py`; inline the three single-call-site helpers (`request_localizations`, `_validate_capture_session_tar`, `_validate_temporal_coverage` — code.md's inline cascade stop rule governs); make the `Request` annotation concrete; absorb-or-drop on the violating comment blocks.
2. Evicted api facts move into `workloads/AGENTS.md` (fixup the agent-docs commit).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/api scripts/tests`.

## Phase 3b — core and scripts form pass

Fold targets: the core and scripts commits, per file ownership ("Add shard checkpoint IO, markers, and resume helpers" for `h5.py`, "Split the reconstructor pipeline into per-stage modules" for `opq.py`, the scripts commits).

Steps (Tier B, as fixups of the respective fold targets):

1. core: `h5._create_dataset` takes an `NDArray`; absorb-or-drop in `h5.py`/`opq.py`.
2. scripts: audit the five changed verbs against code.md and fix what their commits introduced.
3. Evicted core facts move into `packages/python/core/AGENTS.md` (fixup the agent-docs commit).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest packages/python/core scripts/tests`.

## Phase 4 — reconstructor wire-side shape

Fold targets: "Migrate the reconstructor to the fenced lease wire" (publisher and flusher tier), "Add bounded async artifact uploader with marker-last shards" (uploader), "Echo the granted lease attempt via RETURNING and test the round trip", "Wire the worker loop to the uploader and shard resume" (main.py), "Raise LeaseLostError from the SfM progress callbacks" (raise sites).

Steps:

1. Delete the flusher tier; `PublisherState` + module functions taking `api`/`loop`; the dispatch inlines into the flush function; `mark_lease_lost` and `raise_if_lease_lost` as functions.
2. `UploaderState` + module functions; the drain thread starts explicitly at the grant site in `worker_loop`; stage call sites change to function syntax (JobContext carries the state).
3. `main.py`: entry point and ordering per code.md; `worker_loop` inlines into `_run_worker` (one call site, not a framework sink — `_run_worker` itself is the `asyncio.run` coroutine and stays); `_delete_shards_after_success` inlines.
4. S3 typing per ruling 5, including the `boto3-stubs` extra.
5. Mechanical test updates (`test_uploader.py`, the grant round-trip tests) — fixups of the commits that introduced the affected tests.

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor`.

## Phase 5 — reconstructor pipeline-side shape

Fold targets: "Split the reconstructor pipeline into per-stage modules", "Add the canonicalization stage with its own phase and shards", "Raise LeaseLostError from the SfM progress callbacks" (IncrementalMappingProgress), the shard-IO commits, per the last-commit-that-shaped-the-file rule.

Steps:

1. `IncrementalMappingProgress` → dataclass + two module functions bound with `functools.partial`.
2. `MetricsBuilder` dissolves per ruling 4; the build bodies inline into `verify_geometry` and `reconstruct`; `context.metrics` carries the pydantic model.
3. `Rig` → frozen dataclass + `build_rig()`; `OptionsBuilder` keeps its views; delete the dead method.
4. Inline the non-sanctioned single-call-site functions: verification's `replay_verification_shard`, `harvest_verification_shard_files`, `delete_match_rows`, `_apply_vio_em_check`; `sfm._registered_frames`; `uploader.delete_shard_prefix` into its caller; the publisher's `heartbeat` and `finalize_timings`. Leave every sanctioned exception and the `placeframe_core` API alone.
5. `pycolmap_types.py` wrapper and the torch/model seam per ruling 6.
6. Type ordering per "the using type comes first".
7. Mechanical test updates (`test_rig.py`, `test_verification_shards.py`, `test_matching.py`, `test_sfm.py`) — fixups of the commits that introduced the affected tests.

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor packages/python/core`.

## Phase 6 — Tier A comments, extraction and training side

Modules: `run_reconstruction`, `job_context`, `prepare`, `canonicalization`, `feature_extraction`, `pair_generation`, `pairs`, `opq_training`, `pq_training`, `options_builder`, `keyframes`, `rig`, `settings`, `lease_client_types`. The trivial modules will yield few or no comments — that is correct.

Steps: the phase session materializes stripped copies for every module from the tip tree and yields the module report; then, per module in the report's order, one at a time: the orchestrator's writer rewrites and passes the gate; the audit session lands the module as a fixup of its tip-most shaping commit (including prior fixups) and audits it — except `pairs` and `keyframes`, whose folds are impossible: their audits land one new code commit each at the tip (operator fold ruling, 2026-12-04), with normal subject rules. The final module's audit session also runs the phase battery, flips the status, and commits the plan update. Evicted facts move into `workloads/reconstructor/AGENTS.md` (fixup the agent-docs commit).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor`, all strip checks green, diff confined.

## Phase 7 — Tier A comments, verification and SfM side

Modules: `matching`, `verification`, `sfm`, `shards`, `uploader`, `progress_publisher`, `main` (including the metric bodies inlined in phase 5).

Same mechanics as phase 6.

Verification: same scoped battery.

## Phase 8 — Fixup rebase

1. Preconditions: phases 0–7 all `done`; tree clean at the tip.
2. Record the pre-rebase tip SHA, then run the single rebase: `GIT_SEQUENCE_EDITOR=: git rebase -i --autosquash 8f1db809` (accept git's reordering; sequence editing is a git mechanic).
3. Conflicts: resolve and continue — never halt on a conflict. The pre-rebase tip is the known-good end state and every fixup's content is the truth, so each resolution is mechanical. Record every conflict and its resolution in the yield. `git rebase --abort` is the emergency exit back to the fixup tip.
4. Post-rebase checks: tree clean; `git diff <pre-rebase SHA> HEAD` is empty (the rebase redistributes fixups and must not change the final tree); `git log --oneline 8f1db809..HEAD` shows the pre-conformance subject set — same subjects, same order, same count — plus the sanctioned additions: the two impossible-fold code commits (`pairs`/`keyframes` outlines) and the run's own prose commits (plan amendments, the orchestration-doc threshold commit, and the per-phase status commits). No `fixup!` subjects remain.
5. Update the plan status (prose commit at the tip).

Verification: tree clean, empty diff versus the pre-rebase tip, subject-set match.

## Phase 9 — Endgame verification and handoff

1. `PATH="$HOME/.local/bin:$PATH" uv run --locked scripts/preflight.py` (timeout 600000) — full battery including the database container and codegen staleness. Fix anything it raises (fix, commit, rerun — a post-rebase fix is the escape-hatch case: one new commit at the logical point, flagged in the yield).
2. `git log --oneline 8f1db809..HEAD`: the canonical codegen commits stand alone; the subject set matches the pre-conformance set plus the sanctioned additions (the two impossible-fold code commits and the run's prose commits).
3. Update this plan: all phases `done`.
4. Yield with the handoff: the branch (`job-lifecycle`) and its HEAD SHA for the operator to push; the boatyard `replicas-annotation` dependency unchanged (unpushed at `/workspace/boatyard`); every error encountered across the phase and its resolution.

## Out of scope (do not do)

- The C# editor tests and `VisualPositioningSystem.cs` — the class ban is Python-only and no C# control-flow pass was requested.
- Test style of any kind — mechanical breakage fixes only.
- The localizer service (not touched by this branch).
- Any wire, schema, or OpenAPI change; any migration; any score-artifact regeneration.
- Any new exception clause in code.md.
