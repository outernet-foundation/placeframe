---
updated: 2026-12-05
---

# Worker eviction and resume continuity execution plan

Linear execution plan for `worker-eviction-and-resume-continuity.md` (the ADR, same directory). The ADR is the design authority; this file is the sequencing authority and the progress record. Where this plan spells out a concrete choice the ADR leaves open (flag and field names, the stop event's type and home, the operator-intent route spellings and the api's refusal mapping, the lease-server URL setting, the read-projection gate's placement, the orchestrator's client seam, the stage-declaration branches, the `should_stop` contract, the marker-scan shape, the helper names, which test files gain which scenarios), the choice is made here and is not to be re-deliberated during execution.

## Session mechanics

1. **Entry.** A session executing this plan reads this file first, then the ADR sections each phase cites. The first action after reading is `git status` on the repo root (`/workspace/placeframe`, branch `job-lifecycle-redux`); the tree must be clean before starting a phase. If it is not, stop and report.
2. **Execute exactly one phase.** Phases run in numbered order. Never start a phase whose status is `done`, never run two phases in one session, never reorder. Each phase is sized for one session's fresh context.
3. **Partial phases.** If a phase cannot finish in the session, stop at a clean commit boundary, set its status to `in progress`, append a one-line resume note under the phase heading stating the last completed step, commit the plan update, and yield. The next session resumes from that step.
4. **Commits.** Commit as you go, one logical step per commit. Prose (`.md`) and code never share a commit. Codegen commits are always standalone with canonical messages: `Run generate-datamodels`, `Run generate-clients`, `Run generate-score`. Subjects under 72 characters, no body, no trailers. Never push — the operator pushes. Never rewrite history.
5. **Yield.** At phase end: run the phase's Verification block, set the phase status to `done` with the date and the last commit SHA, commit the plan update as its own prose commit, then yield to the operator with a summary that lists every error encountered and how it was resolved. The operator closes the session and points the next one at this file.
6. **Ambiguity rule.** If the code contradicts the ADR in a way this plan does not anticipate, or a step cannot be executed as written, stop and surface it in the yield. Do not improvise design decisions.

## Environment facts for every session

- Repo root `/workspace/placeframe`, branch `job-lifecycle-redux`. Sandbox: GPU passthrough, `boatyard.values.yaml` pre-configured — never overwrite it; a live `core-cuda` stack runs under project `placeframe-core-cuda`.
- uv is pinned at 0.12.15 in `~/.local/bin`; the sandbox's `/usr/local/bin/uv` shadows it. Every `uv run` below means `PATH="$HOME/.local/bin:$PATH" uv run ...`.
- Sync before Python work: `uv sync --all-packages --extra cuda` from the repo root (never inside a service directory) — torch and pycolmap must be importable for basedpyright and the reconstructor tests.
- Codegen ordering when schema, wire shapes, or the score tier's authored sources change: schema edit → `Run generate-datamodels` (needs live postgres) → `uv sync --all-packages --extra cuda` + `uv run lock-python` (re-run after any `pyproject.toml` edit) → `Run generate-clients` (needs Java, JDK 11+; regenerates the api and lease-server client specs) → `Run generate-score` when anything under `stack/score/` changed (regenerate from a clean clone of the branch tip per `stack/AGENTS.md` — this checkout's ignored dirt hashes, and a regeneration from it mints tags only this machine reproduces). Codegen commits are standalone with the canonical messages.
- Lint/type/format: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`.
- Tests: `uv run pytest <path>` scoped per phase; the full battery runs only in phase 11.
- Never run bare `docker compose` — always the `uv run boatyard` verbs, which assemble the correct command. Always `--quiet-pull` on `up`, and a 600000 ms timeout on the Docker-heavy Bash calls.

## Coherence brackets

The schema, both wire specs, and the score tier's authored sources all change before their consumers or artifacts do, so five orderings are pinned and two checks are stale by design inside the bracket:

- **Bracket A (phases 1–5).**
  - Phase 1's `Run generate-datamodels` must land before any source references the `resuming` column — phase 2's lease-server write and phase 5's api read gate — the generated ORM/DTO carry the field first.
  - Phases 2–3's lease-server source (the queue-state `paused` count, `ProgressUpdate`'s `resuming` field, the operator-intent endpoints) must land before phase 4's `Run generate-clients`, because the spec dump reflects the source.
  - Phase 4's orchestrator `pyproject.toml` edit precedes its sync + `lock-python` + regen (generate-clients runs per-service against the lock files); phase 5's api `pyproject.toml` edit takes its own sync + `lock-python` re-run after the regen — no spec change follows it (the api's wire shapes are untouched by becoming a client), so no second client regen exists.
  - The clients regen lands before both consumers: the orchestrator's (phase 4 — the regen commit precedes the orchestrator source commits in the same phase) and the api's (phase 5).
  - `Run generate-score` is standalone inside phase 5: the `api.yaml` source commit first, then the regeneration from a clean clone of that tip, then the canonical commit.
  - Stale by design inside the bracket: the OpenAPI-staleness gate is stale from phase 2's first source commit until phase 4's regen commit, and green from there on; the score-staleness gate (CI's build-docker getter — preflight does not run it) is stale from phase 5's `api.yaml` source commit until the `Run generate-score` commit within the same phase; the datamodels-staleness check stays green from phase 1's regen. Lint, basedpyright, and the scoped tests stay green at every boundary inside the bracket (the column and fields are additive; the one direct DTO construction in the api tests is updated mechanically in phase 1). Do not run `generate-clients --check`, `generate-score --check`, or `uv run --locked scripts/preflight.py` until phase 11 — the scoped checks carry the bracket.

Outside bracket A the tree is green at every phase boundary.

## Status

| # | Phase | Status | Completed |
|---|---|---|---|
| 1 | Database schema and datamodels regen | done | 2026-12-05 49da5b66 |
| 2 | Lease-server paused count and resuming write | done | 2026-12-05 024794e1 |
| 3 | Lease-server operator-intent endpoints | done | 2026-12-05 aeccbd21 |
| 4 | Client regen and the orchestrator's queue-state poll | done | 2026-12-05 6c5b5662 |
| 5 | The api submits operator intent | done | 2026-12-05 4830c4c9 |
| 6a | Stop-event plumbing and worker state | done | 2026-12-05 413ca52c |
| 6b | Stop-aware dispatch and loop breaks | done | 2026-12-05 ac7cbd3c |
| 6c | The worker exit sequence | done | 2026-12-05 ed78326d |
| 6d | Worker-loop eviction tests | done | 2026-12-05 ca02c995 |
| 7 | Stage-declared display | done | 2026-12-05 36268521 |
| 8 | Per-item pause cancellation | done | 2026-12-05 a437a4c8 |
| 9 | Worker resuming signal | done | 2026-12-05 1b3947ba |
| 10 | Agent-doc folds | done | 2026-12-05 4642304b |
| 11 | Endgame verification | done | 2026-12-05 f212b534 |

## Phase 1 — Database schema and datamodels regen

Goal: the row carries the additive `resuming` display column and the generated ORM/DTO follow.

ADR cites: settled design 12 (the additive row column — a stored worker observation beside phase and progress); Consequences ("Row and wire for the resuming flag").

Steps:

1. Edit `database/21_reconstructions.sql`: add `resuming boolean NOT NULL DEFAULT false` to `reconstructions`, after `progress_attempt integer` — it joins the display-state family. The change is additive, so pg-schema-diff plans a plain ADD COLUMN and the standing migrator path applies it to an existing database with no hazard gate.
2. Stand up a postgres carrying the new schema for the regen. A plain `boatyard up` cannot work here: this phase's own schema edit remints the `.dockerignore`-derived tree tags for the placeframe images, which are unpublished in ghcr (the lifecycle plan's phase 1 found this). Instead use the preflight database battery's pattern (`scripts/preflight.py`'s throwaway-container block): `uv run boatyard build --targets 'postgres database-manager database-migrator'` (timeout 600000), remove the standing `pf-preflight-postgres` container if present, run a fresh throwaway postgres on host port 55432, bootstrap the schema with the database-manager create image, and run the migrator hazard gate — mirror `scripts/preflight.py`'s exact invocations.
3. `PATH="$HOME/.local/bin:$PATH" uv run generate-datamodels` — the script's `POSTGRES_PORT` defaults to 55432, the throwaway container's port. Confirm the diff under `packages/generated/python/datamodels/`: `public_tables.py` gains the `resuming` mapped column; `public_dtos.py`'s `ReconstructionRead` gains `resuming: bool = Field(...)` (required, like `error_count`).
4. `workloads/api/tests/test_reconstruction_tar_import.py` holds the one direct `ReconstructionRead(...)` construction (its DTO fixture, `build_reconstruction` ~line 242) — add `resuming=False` there, the mechanical fallout of the now-required field.
5. Commits: the SQL edit (code commit), the fixture fix (code commit), the regen (standalone commit, message exactly `Run generate-datamodels`).

Verification: regen diff matches step 3; `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/api`; `git status` clean. Bracket A open — no `generate-clients --check`, no preflight.

## Phase 2 — Lease-server paused count and resuming write

Goal: queue-state carries `paused` explicitly; the progress write stores the worker's `resuming` observation like phase and progress — and no exit path edits it (there is no janitor).

ADR cites: settled designs 8 and 12 (the server halves); Consequences ("lease-server `queue_state.py`", "Row and wire for the resuming flag").

Steps:

1. `workloads/lease-server/src/lease_server/routers/queue_state.py`: `QueueState` gains `paused: int` (declaration order `queued`, `in_flight`, `paused`); `get_queue_state` gains a third count over `Reconstruction.status == ReconstructionStatus.PAUSED`. `NON_ACTIVE_STATUSES` is unchanged — PAUSED already sits in it.
2. `workloads/lease-server/src/lease_server/routers/leases.py`:
   - `ProgressUpdate` gains `resuming: bool = False`. The worker always sends it; the default keeps older clients valid, and the rendered body and the documented schema stay in agreement through the regen.
   - `update_progress`: the core `UPDATE ... .values(...)` gains `resuming=data.resuming` — the worker observation, stored beside `phase` and the progress numbers, stamped by the same write that refreshes the heartbeat.
   - **No clear-on-exit rule** (design 12 supersedes the plan's earlier bridge): `succeed`, `fail`, `error`, `preempt`, and the reaper's two UPDATE statements inside `request_lease` touch nothing `resuming`-side. A stale stored true is masked at read (phase 5's projection gate) and self-heals at the next claim, whose first write re-asserts the observation fresh. The grant path touches nothing display-side — the worker's writes own the observation, per the no-server-derived-display-state law.
3. Tests:
   - `workloads/lease-server/tests/test_queue_state.py`: the `StubSession` pops three counts; `test_reports_both_counts` gains the `paused` assertion; a new test asserts the third statement's predicate targets `'paused'` only — the bucket arithmetic: a PAUSED row counts in `paused` and in neither other bucket.
   - `workloads/lease-server/tests/test_leases.py`: `StubRow` gains `self.resuming = False`; the progress-write test (`test_progress_write_persists_the_heartbeat_on_every_write`) asserts the rendered UPDATE carries `resuming`; one new test pins the no-janitor rule — a `succeed` write leaves the stored observation untouched.
   - `test_grant_round_trip.py` needs no change — `ProgressUpdate`'s new field defaults.

Commits: code commits (source and the tests of the same surface may share a commit).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/lease-server`. Bracket A still open.

## Phase 3 — Lease-server operator-intent endpoints

Goal: pause and resume become lease-server transitions — the single lifecycle arbiter — carrying the api routes' exact entry-status semantics and refusal shapes.

ADR cites: settled design 11; Consequences ("lease-server operator-intent endpoints").

Fixed mechanics (the ADR names the endpoints, the entry statuses, and the single-writer rule; the route spellings and shapes are fixed here):

- New router module `workloads/lease-server/src/lease_server/routers/operator_intent.py` — `Router(path="/reconstructions", tags=["OperatorIntent"], dependencies={"session": Provide(get_session)})`, registered in `main.py` beside the leases and queue-state routers. The route-family conventions of `leases.py` apply: 404 on the missing row, `HTTPException(status_code=HTTP_409_CONFLICT, detail=...)` refusals, no auth (the compose-internal network is the boundary).
- `POST /{id:uuid}/pause` → `None`: load the row (404, `f"Reconstruction with id {id} not found"`); refuse `TERMINAL_STATUSES` (imported from `.leases`, as `queue_state.py` does) with the api's exact detail — `f"Reconstruction with id {id} is in state {row.status.value} and cannot be paused"`; otherwise `row.status = PAUSED`, moving only the status (idempotent re-pause — never the display state, the error budget, or the lease attempt).
- `POST /{id:uuid}/resume` → `None`: load the row (404); refuse SUCCEEDED with the api's exact two-sentence build-a-new-row refusal (`"...cannot be resumed. A finished job is not resumed, so build a new row"`); refuse WORKING — the one non-entry status — with `f"Reconstruction with id {id} is in state {row.status.value} and cannot be resumed"`; otherwise, from PAUSED or FAILED (declare `RESUME_ENTRY_STATUSES = (QUEUED, PAUSED, FAILED)` here), set `status = QUEUED, error_count = 0, error = None` — the budget reset, never the lease attempt or the display state. QUEUED entry is an idempotent no-op.
- No request body, no response body — the api reads the row back for its own response (design 11), so the transition answers 200 and nothing more.

Steps:

1. Write the router and register it as above.
2. Tests — new `workloads/lease-server/tests/test_operator_intent.py` in `test_leases.py`'s stub style (StubRow/StubSession): the entry-status matrix — pause on QUEUED/WORKING/PAUSED moves only the status; pause on terminal refused with the exact detail; both routes on a missing row 404; resume on PAUSED/FAILED requeues with the budget reset keeping the attempt and the display state; resume on QUEUED a no-op; resume on SUCCEEDED refused with the finished-job reason; resume on WORKING refused.
3. The fence tests need no change — the operator endpoints write lifecycle columns only and never pass through `_fenced_row`.

Commits: code commits (source and tests may share a commit).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/lease-server`. Bracket A still open.

## Phase 4 — Client regen and the orchestrator's queue-state poll

Goal: both specs regenerate over phases 1–3's source; the orchestrator consumes queue-state through the generated client — `QueueSample`, the hand-built URL, and the plain-httpx poll deleted; the demand predicate untouched.

ADR cites: settled design 13 (the consumer derivation), with designs 8, 11, and 12 as the regen's drivers; Consequences ("gpu-orchestrator `orchestrator.py`", "lease-server operator-intent endpoints").

Steps:

1. `workloads/gpu-orchestrator/pyproject.toml`: dependencies gain `placeframe-lease-server-client` (workspace member, unversioned — the reconstructor's spelling). Then from the repo root: `PATH="$HOME/.local/bin:$PATH" uv sync --all-packages --extra cuda`, then `uv run lock-python` (a `pyproject.toml` changed), then `uv run generate-clients --config openapi-client-codegen.yaml` (full run — both specs changed: the api's through phase 1's DTO, the lease-server's through phases 2–3). Confirm: `packages/generated/python/lease-server-client/` — `ProgressUpdate` gains `resuming`, the queue-state model gains `paused`, `DefaultApi` gains the pause/resume methods; `packages/generated/python/api-client/` — the reconstruction read models gain `resuming`; the C# and typescript-fetch outputs follow.
2. Commits, in order: the pyproject and lock change (code commit), then the regen (standalone, message exactly `Run generate-clients` — it covers phases 1–3's cumulative source). The tree stays green at the regen boundary: the reconstructor's `ProgressUpdate` constructions default the new field, and no consumer yet reads the new client surface.
3. `workloads/gpu-orchestrator/src/gpu_orchestrator/orchestrator.py`: delete the `QueueSample` model and the locally declared mirror; `OrchestratorState` and `make_state` swap the `http: AsyncClient` and `lease_server_url: str` fields for `queue_api: DefaultApi` (the generated client); the loop state's `queue_sample` holds the generated `QueueState` — initial `QueueState(queued=0, in_flight=0, paused=0)`. The poll block in `run_forever` becomes `state.queue_sample = await state.queue_api.get_queue_state(_request_timeout=QUEUE_POLL_TIMEOUT_S)`; the hand-built `f"{state.lease_server_url.rstrip('/')}/queue-state"` and the plain-httpx GET are deleted. Poll-failure handling carries over against the client's exceptions: catch `ApiException` and the transport errors it surfaces (`httpx.HTTPError`), log, and hold the last sample. `reconstruction_demand_active` is untouched (`queued > 0 or in_flight > 0` — design 13's ruling); `/state`, `StateReport`, convergence, and the pool law are untouched.
4. `workloads/gpu-orchestrator/src/gpu_orchestrator/main.py`: `bootstrap` constructs the generated client — `ApiClient(Configuration(host=str(settings.lease_server_url)))` and its `DefaultApi` — and passes it into `make_state`; the raw `AsyncClient` construction and the state's `lease_server_url` field go. The client lives for the process lifetime.
5. Tests: `workloads/gpu-orchestrator/tests/fakes.py` — `FakeAsyncClient` and `FakeQueueResponse` are replaced by a fake `DefaultApi`-shaped `FakeQueueApi` (scripted `get_queue_state` outcomes: `QueueState` values or raised exceptions); `boot_the_loop` passes it. The `QueueSample(...)` constructions across `test_orchestrator.py`, `test_policy.py`, and `test_http.py` become generated `QueueState(...)` constructions gaining `paused=` — the generated model's strict validation refuses a missing field, the required-not-defaulted discipline the hand mirror had to maintain by itself. Keep the authored-exclusion test — a `QueueState` with `queued=0, in_flight=0, paused>0` exerts no batch demand. The hold-last-sample test carries over against the fake's raised exception.

Commits: as step 2, then the orchestrator source and tests (code commits).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/gpu-orchestrator workloads/lease-server workloads/api`. The OpenAPI-staleness gate goes green at this phase's regen commit; bracket A is open only for the score tier.

## Phase 5 — The api submits operator intent

Goal: the api's pause/resume routes become submitting clients of the lease-server (one lifecycle writer); the read projection gates `resuming` to WORKING rows; the score tier plumbs the api's lease-server URL.

ADR cites: settled designs 11 and 12 (the api halves); Consequences ("lease-server operator-intent endpoints", "Row and wire for the resuming flag").

Steps:

1. `workloads/api/pyproject.toml`: dependencies gain `placeframe-lease-server-client` (workspace member, unversioned). Then `PATH="$HOME/.local/bin:$PATH" uv sync --all-packages --extra cuda` and `uv run lock-python` from the repo root (a `pyproject.toml` changed — no spec changed, so no client regen follows).
2. `workloads/api/src/settings.py`: gains `lease_server_url: AnyHttpUrl = Field()` — the arbiter's address, plumbed through the score tier as the reconstructor's already is. `workloads/api/tests/test_settings.py`'s `REQUIRED_ENV` gains `"LEASE_SERVER_URL": "http://lease-server:8000"` (the conftest provisions it at import time).
3. `workloads/api/src/routers/reconstructions.py`:
   - `pause_reconstruction` and `resume_reconstruction` become clients: construct the generated client per request in the localization router's shape (`async with ApiClient(Configuration(host=str(settings.lease_server_url))) as api_client: DefaultApi(api_client)`), submit the transition, then read the row back through `select_reconstructions_with_queue()` and answer `to_reconstruction_with_queue(*result.one())` — the response shape is unchanged.
   - Refusal mapping (fixed here): the client's `ApiException` with status 404 → the api's `NotFoundException(f"Reconstruction with id {id} not found")`; status 409 → `HTTPException(HTTP_409_CONFLICT, detail=<the refusal detail parsed from the body, a generic detail when unparseable>)` — phase 3 carried the api's current detail spellings onto the lease-server, so the wire is unchanged end to end; a transport failure → `HTTPException(HTTP_503_SERVICE_UNAVAILABLE, detail="Lifecycle arbiter unreachable")` — the availability coupling design 11 accepts.
   - Delete the api's own transition code: `TERMINAL_STATUSES`, `RESUME_ENTRY_STATUSES`, the row-status mutations, and the entry-status checks in both routes. The api keeps create and delete — resource birth, and destruction whose storage cascade is resource-domain work.
   - The read projection gate: `to_reconstruction_with_queue` composes the stored observation with lifecycle status — `resuming` reads true only on WORKING rows; a stale stored true on a PAUSED, QUEUED, or terminal row reads false. Every read flows through this one seam (list, get, create, both transition read-backs, tar import), so the gate is one expression in one place. This is not server-derived display state (design 12's ruling): it composes two facts the read already holds — the worker's stored observation and the row's status — and derives nothing from worker-private knowledge.
4. `stack/score/api.yaml`: mirror the reconstructor's plumbing — `LEASE_SERVER_URL: http://${resources.lease-server.hostname}:${resources.lease-server.port}` under `containers.api.variables`, and the `lease-server` service-port resource block verbatim from `stack/score/reconstructor.yaml` (`type: service-port`, `id: lease-server-http`, `params: {workload: lease-server, port: http}`). Cross-workload URLs ride the native service-port mechanism on both renderings (stack/AGENTS.md).
5. `Run generate-score`: commit the source changes first, then regenerate from a clean clone of the branch tip — `git clone --branch job-lifecycle-redux . /tmp/opencode/score-clean`, run `uv run boatyard generate-score` there, copy `stack/generated/**` back — and commit standalone with the message exactly `Run generate-score`. Both renderings gain only the api's env and resource wiring.
6. Tests (`workloads/api/tests/test_reconstructions.py` reworked): a fake lease-server client records submitted transitions and raises `ApiException` with a scripted status/body. The transition tests: submit, then read-back — the response's fields flow from the read row and the submission was recorded. The refusals: 404 → NotFoundException; 409 with the paused-state detail → HTTPException 409 with the detail carried; a transport raise → 503. The gate: `StubRow` gains `resuming` — a stored true on a WORKING row reads true; the same stored true on PAUSED, QUEUED, and terminal rows reads false (design 12's mask). The router-registration test stays.

Commits: the pyproject and lock change, then the api source (with the `api.yaml` edit) as code commits, then the regen (standalone, message exactly `Run generate-score`).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/api`; the score regen diff touches only the api's env and resource wiring. Bracket A closed.

## Phase 6 — Single-actor eviction in the worker loop

Goal: SIGTERM sets one stop event; the worker loop is the sole actor that drains, preempts, and exits; a dying process can never win a fresh grant.

ADR cites (every sub-phase): settled designs 1, 2, 3, 4; problem defect 2.

The phase executes as four sequential sub-phases, 6a–6d, each one session with its own status row, commits, and verification; the sub-phases share the one design above. The eviction behavior is complete only at 6d — intermediate boundaries hold the design's plumbing while the existing suite (which does not exercise SIGTERM) stays green. The reconstructor's `AGENTS.md` still describes the pre-6 eviction design (phase 10 folds it); where it disagrees with this plan or the code, this plan and the code win.

### Phase 6a — Stop-event plumbing and worker state

Goal: the stop event exists, is threaded to the pipeline's checkpoint machinery, and the concurrent eviction task is deleted.

Steps on `workloads/reconstructor/src/reconstructor/main.py` (with the stop check in `progress_publisher.py`):

1. Delete `_on_sigterm` and `_preempt_and_exit` — the snapshot binding, the concurrent task, and its unconditional `os._exit(0)`. The SIGTERM registration becomes `loop.add_signal_handler(SIGTERM, stop_event.set)` where `stop_event` is a `threading.Event` created once in `_run_worker` (set from the loop thread, polled from the pipeline thread — an `asyncio.Event` is not thread-safe).
2. `WorkerState` loses `eviction_task` and gains `active_job: asyncio.Future[CoreReconstructionMetrics] | None = None`. It keeps exactly the in-scope lease — `active_lease_id`, `active_lease_attempt`, `active_uploader`, `active_job` — written only by the loop. This is "the loop's own state" the exit invariant reads at exit time.
3. `progress_publisher.py`: `PublisherState` gains `stop_event: Event = field(default_factory=Event)` (production passes the worker's shared event; tests omit it), and `raise_if_lease_lost` gains the stop check ahead of the lost check — `if state.stop_event.is_set(): raise LeaseLostError("worker stopping")`. That is design 1's "the existing checkpoint machinery gains a stop check alongside the lost check": every `raise_if_lease_lost` site (the phase flips — stage-owned since phase 7 — shard iterations, post-SfM, pre-report) unwinds the pipeline on SIGTERM with zero call-site churn. `main.py` passes `stop_event=stop_event` at each `PublisherState` construction.

Commits: code commits.

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor`.

### Phase 6b — Stop-aware dispatch and loop breaks

Goal: the dispatch await notices the stop event even mid-uninterruptible-stage; the in-scope state's lifetime is pinned; no claims and no result routing while stopping; a racing grant is preempted inline and never run.

Steps on `workloads/reconstructor/src/reconstructor/main.py`:

1. The dispatch await becomes a stop-aware wake: after `job = loop.run_in_executor(None, run_reconstruction, ...)` (and `state.active_job = job`), loop `await asyncio.wait({job}, timeout=STOP_WAKE_SECONDS)` while `not job.done() and not stop_event.is_set()` (new module constant `STOP_WAKE_SECONDS = 1.0`). The loop must notice the stop event even while the pipeline thread is mid-uninterruptible-stage — that is the whole fallback case; a bare `await job` would hang on it. When the wake exits with the job done, the completion extraction is `await job` inside the existing try/except (LeaseLostError → abandon; Exception → error text).
2. The in-scope state's lifetime: set at dispatch, cleared exactly when the lease leaves the worker's hands — after the abandon catch (a lost or paused lease is not ours to return), and after result routing completes (succeed/fail/error released it). Never cleared when the loop breaks mid-job via the stop event: the exit sequence (6c) still needs it. The heartbeat task is cancelled on the same exits; on the stop path it is left running through the drain (it keeps the row observably live) and `asyncio.run`'s shutdown cancels it after the return.
3. After the dispatch await: `if stop_event.is_set(): break` — skip result routing entirely. A run completed under a set stop event preempts rather than reports: eviction never fails, and the re-run resumes from markers. The claim loop gains the same condition at its top — no claims while stopping.
4. The racing-grant gate (design 3): after `request_lease` returns a lease, if the stop event is set, preempt that lease inline (log-and-continue on refusal — design 4's shapes apply at this boundary too) and break to the idle exit. The grant is preempted immediately as part of the exit sequence rather than run; no uploader, publisher, or job is ever built for it.

Commits: code commits.

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor`.

### Phase 6c — The worker exit sequence

Goal: after the loop, the worker unwinds within the drain budget, preempts from in-scope state, and returns — with `os._exit(0)` only as the uninterruptible-stage fallback, after the preempt attempt.

Steps on `workloads/reconstructor/src/reconstructor/main.py`:

1. The exit sequence, inline in `_run_worker` after the loop (single call site — no helper extraction):
   - Idle exit: no lease in scope → return. The `Worker stopped` log already exists in `main()`; the uploader thread is a daemon; the pipeline thread is idle.
   - Lease in scope: wait for `state.active_job` to unwind until a deadline of `loop.time() + SIGTERM_DRAIN_TIMEOUT_SECONDS` — the existing 55 s budget, spent on the pipeline unwind and the uploader drain together. Then `await loop.run_in_executor(None, drain, state.active_uploader, remaining)` (log a drain timeout as today's handler does).
   - Preempt from loop state: `await api.preempt_lease(state.active_lease_id, PreemptRequest(lease_attempt=state.active_lease_attempt))`. A refused or transport-failed preempt is logged, never retried — every refusal reason independently proves the lease is not ours to return (design 4).
   - The fallback: if `state.active_job` is still pending (the pipeline thread alive — the uninterruptible-stage family), `os._exit(0)`: the non-daemon executor thread would block an ordinary exit, and the dying thread's subsequent writes are superseded-refused noise. Only after the preempt was attempted.

Commits: code commits.

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor`.

### Phase 6d — Worker-loop eviction tests

Goal: the single-actor eviction is pinned end to end by its five scenarios.

The harness contract (fixed here; the scenarios are mechanical against it):

- **Entry point**: tests drive `_run_worker()` directly via `asyncio.run` — not `main()`, so no model loads and no `load_extraction_models`/`load_matching_models` monkeypatching exists at this seam.
- **The api seam**: monkeypatch `reconstructor.main.DefaultApi` with a factory returning the scripted recording instance (the loop constructs `DefaultApi(api_client)` itself inside its `ApiClient` context; the recording instance ignores the real client it is handed — the `ApiClient` construction is inert, no connection is made).
- **The stop-event seam**: monkeypatch `reconstructor.main.Event` (the `threading.Event` name the module imports) with a subclass that records each constructed instance at class level; the fakes set and watch the captured event at their scripted moments. This is how a test interleaves SIGTERM timing while its main thread is blocked inside `asyncio.run`.
- **The settings env** (via `monkeypatch.setenv` before the lazy `reconstructor.main` import — the module-level `get_settings()` is `lru_cache`d, so the env must be complete at first import and is shared by every test in the session): `LEASE_SERVER_URL=http://lease-server:8000`, `CAPTURES_BUCKET=captures`, `RECONSTRUCTIONS_BUCKET=reconstructions`, `RECONSTRUCTOR_SHA=test-sha` (the last is read raw from `os.environ` at dispatch, not a settings field). Leave the S3 variables unset — `create_s3_client` construction is inert without them, and the settings validator requires both credentials whenever an endpoint is set.
- **The pipeline fake**: monkeypatch `reconstructor.main.run_reconstruction` (the module global the executor dispatch resolves at call time) with the per-scenario fake. Its signature is the dispatch's positional shape: `(capture_session_id, options, publisher, uploader)`.
- **The recording api's method set**, matching the loop's call shapes — every method records its call; `request_lease` additionally runs scripted per-call behavior (return a lease, return idle, set the stop event): `request_lease() -> LeaseResponse` (carrying `lease`, a `Lease` or `None`), `preempt_lease(reconstruction_id, PreemptRequest)`, `succeed_lease(reconstruction_id, lease_attempt, metrics)`, `fail_lease(reconstruction_id, lease_attempt, FailLeaseRequest)`, `error_lease(reconstruction_id, lease_attempt, ErrorRequest)`, and `update_progress(...)` (the heartbeat/flush target — record-only, never scripted; the default 60 s cadence means it fires in no fast test, but the method exists so an accidental flush cannot `AttributeError`).
- **Lease constructions** (the generated client's models): `Lease(reconstruction_id=UUID(...), capture_session_id=UUID(...), options=ReconstructionOptions(), lease_attempt=<int>)` — every `ReconstructionOptions` field is optional, and `phase`/`progress_current`/`progress_total` default to `None` (a fresh job). The idle answer is `LeaseResponse(lease=None)`.
- **The success fake** returns `CoreReconstructionMetrics(successful=True)` — `successful` defaults to `False`, and a `False` routes to `fail_lease`, not `succeed_lease`.
- **Module constants**: monkeypatch `reconstructor.main.STOP_WAKE_SECONDS`, `SIGTERM_DRAIN_TIMEOUT_SECONDS`, and `POLL_INTERVAL_SECONDS` small — all three are read as module globals at call time. `SIGTERM_DRAIN_TIMEOUT_SECONDS` is per-scenario: small when the budget must expire (the blocked fake), generous when the fake must unwind within it.
- **The `os._exit` stub**: monkeypatched to raise a sentinel — and in the blocked-fake scenario it must release the fake's blocking event *before* raising, so the executor thread finishes and `asyncio.run`'s default-executor join (which runs before the sentinel surfaces to the test) cannot hang the session. The released fake returns a value rather than raising, so the abandoned future holds a result, not an unretrieved exception.
- **Scenario (e)'s GC and termination**: monkeypatch `reconstructor.main.delete_shard_prefix` (the real one calls S3); after the `succeed` is recorded, the scripted `request_lease` returns idle and sets the stop event, so the loop exits through the claim-top check.

Steps:

1. Build the harness per the contract above (the capturing `Event` subclass, the recording api, the env fixture, the module fakes), then land the five scenarios in the plan's order, running `uv run pytest workloads/reconstructor/tests/test_worker_loop.py` after each. Cover:
   - SIGTERM while paused with a resume re-queue in flight: the pipeline fake raises `LeaseLostError` (the paused abandon); the next `request_lease` returns the re-queued lease (same id, `lease_attempt` incremented) and sets the stop event — the grant races the stop. Assert: the re-queued lease is preempted inline with its own id and attempt (never the abandoned lease's stale attempt) and never dispatched (`run_reconstruction` called exactly once, for the first lease); `request_lease` is called exactly twice (no claims after the stop); `_run_worker` returns with no `os._exit`.
   - SIGTERM mid-uninterruptible-stage with the budget expired: the pipeline fake sets the stop event, then blocks on an event it never watches (the uninterruptible stage); the drain budget is monkeypatched small so it expires. Assert: the preempt fires from loop state with the in-scope id and attempt before the `os._exit(0)` sentinel, exactly once; the sentinel's stub released the fake's event first (the session must not hang in the executor join).
   - The racing grant: the recording api's `request_lease` sets the stop event while returning a lease. Assert: the grant is preempted and never run (`run_reconstruction` never called); `_run_worker` returns with no `os._exit`.
   - The promptable unwind: the pipeline fake blocks briefly mid-stage, sets the stop event, stays pending long enough for the wake loop to observe the stop (a completion observed first would route the raise into the abandon path, where no preempt fires), then raises `LeaseLostError` — the checkpoint machinery's stop response. The drain budget is monkeypatched generous. Assert: the preempt fires from loop state with the in-scope id and attempt, then `_run_worker` returns with no `os._exit` (the job completed, so the fallback does not fire).
   - A no-stop sanity guard: the pipeline fake returns `CoreReconstructionMetrics(successful=True)`. Assert: `succeed_lease` is called with the lease's id and attempt (result routing unchanged); the shards GC runs through the monkeypatched `delete_shard_prefix`; and `_run_worker` returns after the scripted idle-plus-stop termination with no `os._exit`.

Commits: code commits (the test file).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor`.

## Phase 7 — Stage-declared display

Goal: display writes carry their status from the stage — a stage with only valid markers rehydrates silently; a stage with unmarked work declares itself live and publishes from itself; a marker mismatch declares live and regresses honestly from zero. The orchestrator's `set_phase` sequence is deleted; `run_reconstruction.py` sequences only.

ADR cites: settled design 14 (superseding designs 5 and 6's mechanisms while keeping their invariant — monotone display across a claim, numbers preserved on re-entry, honest regression on genuine recompute); problem defect 1.

Fixed mechanics (the ADR names the declaration and the deletions; the branches are fixed here):

- The scan rework in `shards.py` stands as design 14's input: `fetch_valid_shard_indexes` becomes `scan_shard_markers`, returning a frozen dataclass `ShardScan(valid_indexes: set[int], marker_mismatch: bool)` — `marker_mismatch` true iff at least one marker under the prefix failed to parse or failed the options-hash/pipeline-version check; an empty prefix sets neither (absent markers are not a validation failure). `load_stage_artifact` returns a frozen `StageArtifact(body: bytes | None, marker_mismatch: bool)` — `marker_mismatch` true iff the marker exists and fails the lease check or the artifact checksum.
- Each checkpointed stage entry's shape, after its scan:
  - All shards marked and valid (`marker_mismatch` false, first unmarked index == count): rehydrate silently — no phase flip, no `set_total`, no ticks. The stage emits no display writes at all; the heartbeat's re-dispatch keeps the remembered position on the row through the window.
  - Unmarked work (`marker_mismatch` false, first unmarked index < count): declare live — `set_phase(context.publisher, <own phase>)` (a re-entry preserves the numbers when the remembered phase matches, per the publisher's existing value-change rule), `set_total(total, initial=<the durable offset from the valid shards>)`, then the loop from the first unmarked shard.
  - Mismatch (`marker_mismatch` true): declare live — flip own phase, `set_total(total, initial=0)`, and recompute every shard from index 0, overwriting the stale markers (a mismatched prefix is stale as a whole — the options hash and pipeline version are uniform per job, so a mixed prefix is a transitional overwrite state, not a resume state; the marker-last contract's ignore-and-overwrite).
- The training stages' branch collapses to two (they carry no progress numbers): a valid `StageArtifact.body` rehydrates silently; otherwise the stage flips its own phase and trains.
- `run_reconstruction.py` deletes all seven `set_phase` calls and keeps only sequencing — JobContext assembly, the deterministic seed, the stage calls, the lost-raise, drain, metrics finalization. The seventh flip, `RECONSTRUCTING`, moves to `reconstruct()`'s entry in `sfm.py`: SfM has no markers and always recomputes, so its entry declares live unconditionally.
- The publisher gains nothing: no floor, no phase ranking, no transit marker, no reset re-drive — nothing suppresses replay events because nothing emits them. The publisher keeps the grant-seeded remembered display state and the heartbeat's re-dispatch; the replay-or-live mode is carried by the `resuming` observation (phase 9's mechanics). `main.py`'s `PublisherState` construction is unchanged.

Steps:

1. `shards.py`: the scan rework exactly as above.
2. The six checkpointed stage modules — `canonicalization.py` (`CANONICALIZING_IMAGES`), `feature_extraction.py` (`EXTRACTING_FEATURES`), `matching.py` (`MATCHING_FEATURES`), `verification.py` (`VERIFYING_GEOMETRY`), `opq_training.py` (`TRAINING_OPQ_MATRIX`), `pq_training.py` (`TRAINING_PRODUCT_QUANTIZER`) — each entry's post-scan branch becomes the declaration shape above. Matching and SfM pass no durable offset (they genuinely recompute whole); canonicalization, extraction, and verification publish at their valid-shard offsets.
3. `sfm.py`: the `RECONSTRUCTING` flip at `reconstruct()`'s entry.
4. `run_reconstruction.py`: the seven `set_phase` calls deleted; sequencing only. Its import surface loses `set_phase` and, if nothing else uses it, `ReconstructionPhase`.
5. Tests:
   - `test_shards.py`: the scan's shape — the valid set plus the mismatch bit; parse failure and lease-check failure both set it; an empty prefix sets neither; `load_stage_artifact`'s body/mismatch pair (a checksum failure sets the bit, an absent marker does not).
   - `test_canonicalization.py`: the re-claim scenario — seed the publisher with remembered `phase=EXTRACTING_FEATURES` and remembered numbers; stored valid canonical shards; run `canonicalize_images`; assert no display writes at all (the recorded update list is empty — silent rehydration, the row holds the remembered state through the window). The live variant: unmarked work — the stage flips its own phase and publishes the total at the durable offset. The mismatch variant: stored markers carrying a wrong `pipeline_version` — the stage flips its own phase and regresses honestly (denominator from zero, recompute from shard 0, stale markers overwritten).
   - `test_matching.py`: the full-skip path emits no display writes (the existing reader round-trip plus an empty recorded-update list).
   - The row's end-to-end behavior through a re-claim — remembered state held, cleared by the first live stage — is phase 9's `test_worker_loop.py` scenario.

Commits: code commits.

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor`.

## Phase 8 — Per-item pause cancellation

Goal: a `paused` refusal aborts compute within about one item; the shared helper carries the stop check alongside; matching's check rides the kernel's `should_stop` seam.

ADR cites: settled designs 9 and 15; design 1 (the stop check the helper carries).

Steps:

1. `progress_publisher.py`:
   - `PublisherState` gains `lease_paused: bool = False` — the cancellation flag, distinct from `lease_lost_reason` and set by `paused` alone.
   - `_handle_flush_result` routes the refusal reason: `paused` → `mark_lease_paused(state)` (sets the flag once, console echo in `mark_lease_lost`'s style); every other refusal — 404 `not-found`, `superseded`, unparseable — → `mark_lease_lost` as today. A superseded worker deliberately keeps its shard-completion behavior (design 9's scope ruling): only the lost flag, never the paused flag, fires for it.
   - New `raise_if_cancelled(state)`: raises `LeaseLostError("paused")` when `state.lease_paused`, `LeaseLostError("worker stopping")` when `state.stop_event.is_set()`. It does not check the lost flag — that is the shard-boundary check, and the design's scope is `paused` plus the stop event. The raise is the existing `LeaseLostError`, so `main.py`'s abandon path (log, no route call, keep polling) is unchanged.
2. `canonicalization.py` and `feature_extraction.py`: `raise_if_cancelled(context.publisher)` at the top of each image-loop body — per image. The per-shard `raise_if_lease_lost` calls stay.
3. The cancellation seam (design 15):
   - `packages/python/core/src/placeframe_core/lightglue.py`: `lightglue_match` and `lightglue_match_tensors` gain `should_stop: Callable[[], bool] | None = None`, checked at the top of the batch loop. The documented cancellation contract (fixed here): a truthy return stops matching at the batch boundary and returns the partial match indices accumulated so far; an exception raised by the callable propagates unchanged. The parameter is policy-free — the kernel asks a yes/no question and knows nothing of leases; the default `None` leaves the localizer consumer unaffected.
   - `packages/python/core/src/placeframe_core/model_wrappers.py`: the two matcher closures pass `should_stop` through to the kernel.
   - `matching.py`: `should_stop` is a closure over the publisher's cancellation check — it calls `raise_if_cancelled(context.publisher)` and returns `False`, so the abort propagates out of the kernel as `LeaseLostError` and the abandon path is unchanged; the `local_feature_matcher` call passes it beside the batch size (the module-level callable's annotation gains the parameter). The progress callback stays the plain `partial(on_progress, context.publisher)` — the abort never rides it. The per-shard upload-loop check stays.
4. `run_reconstruction.py`: `raise_if_cancelled(publisher)` after `prepare_capture(context)` — the pre-work boundary after the tar lands, before the first stage entry.
5. Tests:
   - `test_progress_publisher.py` (new file): the routing — a flush result carrying a 409 paused body sets `lease_paused` and leaves `lease_lost_reason` unset; a superseded body sets the lost flag and not the paused flag; `raise_if_cancelled` on each flag.
   - `test_canonicalization.py`: the mid-shard abort — monkeypatch the image canonicalizer to set the flag (or call `mark_lease_paused`) after the first image of an unmarked shard; assert `LeaseLostError` propagates within one item and no marker is written for the abandoned shard.
   - `test_matching.py`: the kernel stop test — `lightglue_match_tensors` over two batches with a fake LightGlue model: a `should_stop` returning True after the first batch returns the first batch's matches and never invokes the model for the second; a `should_stop` raising `LeaseLostError` propagates. Plus the wiring — `match_features` with `local_feature_matcher` monkeypatched to a recorder passes a `should_stop` closure and the plain progress callback. The kernel test lives here rather than in `placeframe_core`: core declares no tests and no torch (its AGENTS.md constraint — the torch-aware modules' consumers carry the dependency), the root pytest `testpaths` collects no core tests, and the reconstructor is the seam's exercising consumer.

Commits: code commits (the core kernel, the stage closures, and the tests may share commits by surface).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor` (the kernel test rides the reconstructor suite; basedpyright checks the core changes).

## Phase 9 — Worker resuming signal

Goal: the publisher asserts `resuming` at grant, every flush through the rehydration window carries it, and the first live publish clears it.

ADR cites: settled designs 12 (the worker half) and 14 (the mode is the observation); Consequences ("Row and wire for the resuming flag").

Steps:

1. `progress_publisher.py`:
   - `PublisherState` gains `resuming: bool = False`.
   - `flush` builds the update with `resuming=state.resuming` — the flag travels in every `ProgressUpdate` (the client field has existed since phase 4).
   - The `set_phase` and `set_total` paths set `state.resuming = False` at their top — under phase 7 every publish that runs is live, so the first live stage's flip is the same write that resumes the bar, and the flag cannot outlive the window it names.
2. `main.py`: seed the flag at construction — the `PublisherState` call gains `resuming=lease.phase is not None`. A remembered phase means a resume; a fresh job never reads as resuming. The worker derives it from the remembered phase, never from the stored column — the stored value may be a stale true (phase 2's no-janitor rule), and the claim's first write re-asserts the observation fresh either way. The `Lease` response gains no field.
3. `main.py`: one immediate `flush(publisher)` right after construction, before the executor dispatch. The write re-affirms the remembered display state and lands `resuming=true` on the wire at grant — the server accepts no-op progress writes by design; that is the heartbeat's own shape. On a fresh job the flush self-drops (`flush` returns while no phase exists), so nothing is wasted.
4. Tests:
   - `test_progress_publisher.py`: seeded with a remembered phase — the grant-time flush carries `resuming=True`; a flush through the window still carries it; the first live `set_phase`/`set_total` publishes with `resuming=False`; a fresh-job publisher (no remembered phase) never sets it.
   - `test_worker_loop.py`: the end-to-end declaration scenario — on a grant with a remembered phase, the first recorded update carries `resuming=True` and the row shows the remembered state through the re-claim until the first live stage's publish; on a fresh grant, no update precedes the pipeline's first phase write.

Commits: code commits.

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/reconstructor`.

## Phase 10 — Agent-doc folds

Goal: the co-located agent docs describe the shipped truth.

ADR cites: Consequences ("Doc folds at execution time"); the AGENTS-SHARED doc rules (what a reader cannot derive from code).

Steps (one prose commit per doc):

1. `workloads/lease-server/AGENTS.md`: the `queue-state` bullet gains the third bucket — `queued`, `in_flight`, `paused`, with PAUSED counted in `paused` and in neither demand bucket (design 8's authored fact). The display-state rule gains `resuming` as a stored worker observation — asserted through progress writes beside phase and progress, cleared by no exit path; the read projection gates it (true only on WORKING rows), and why that is not server-derived display state: the read composes two facts it already holds (the stored observation and lifecycle status) rather than deriving display from worker-private knowledge at read time. The lifecycle law gains the operator-intent endpoints: pause and resume as lease-server transitions carrying the api routes' entry statuses, the api's routes as submitting clients — the lease-server is the single writer of every lifecycle transition; the state diagram's pause/resume arrows move from "via api" onto the lease-server's own surface.
2. `workloads/reconstructor/AGENTS.md`: the lease-loop section's SIGTERM paragraph is rewritten to the single-actor eviction — the stop event, the loop-side exit sequence (unwind within the 55 s budget → drain → preempt from in-scope state → ordinary return, with `os._exit(0)` only as the uninterruptible-stage fallback after the preempt attempt), no claims while stopping, the racing-grant preempt, and log-and-exit refusal semantics at exit. The "Eviction preempts; it does not fail" constraint paragraph follows suit. The phase-ownership paragraph is rewritten to the declaration: stage-owned phase flips (each stage's post-scan declaration — silent rehydration, live-with-flip, honest regression on mismatch), the orchestrator's `set_phase` sequence deleted with `run_reconstruction.py` sequencing only, and the publisher's replay-or-live mode carried by the `resuming` observation. The per-item cancellation joins it — the paused-only flag, one item, whole-phase stages run whole, matching's check riding the kernel's `should_stop` parameter with the closure in `matching.py`. The resuming signal joins the publisher description. And fix the existing imprecision in the MATCHING_FEATURES phase bullet: the matcher's progress callback fires per LightGlue batch, not per pair.
3. `workloads/AGENTS.md`: the data-flow job-lifecycle paragraph's pause semantics gain the demand-inertness statement — a PAUSED row counts in neither queue-state bucket, exerts no batch demand, and the orchestrator stops the reconstructor; eviction is the expected response to every pause, and prompt abort plus marker resume is what makes it anticlimactic (settled design 7) — and the submission path: pause/resume submit through the lease-server's operator-intent endpoints (the api's routes are clients; one lifecycle writer; the api's transition availability rides the lease-server's). The lease-server row of the services table gains the two operator-intent endpoints beside the six lease endpoints.

Verification: prose only; `git status` clean after each commit.

## Phase 11 — Endgame verification

Goal: prove the branch, exercise the incident's cycle on the live stack through the api's own routes. The ADR, this plan, and the orchestration file stay on the branch — the operator's standing decision; the ADR's expungion consequence is not executed.

ADR cites: Consequences ("Acceptance from the incident", "Doc folds at execution time"); the ADR's session protocol.

Steps:

1. Full battery: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest`, then `PATH="$HOME/.local/bin:$PATH" uv run --locked scripts/preflight.py` (timeout 600000). Fix anything raised (fix, commit, rerun).
2. Live smoke on the running `core-cuda` stack — the incident's environment:
   1. `uv run boatyard build --targets 'postgres database-manager database-migrator lease-server api reconstructor gpu-orchestrator'` (timeout 600000), then `uv run boatyard up --quiet-pull` (timeout 600000) — the migrator applies the additive column to the live database, the changed services re-create, and the api comes up wired to the lease-server through the score env.
   2. Queue a rerun via the documented psql pattern (`workloads/AGENTS.md`, "Queue a rerun") and wait for the grant — the reconstructor's container logs or the row via psql.
   3. Pause the row through the api route — the new path end to end: `curl -X POST http://localhost:8443/reconstructions/<id>/pause` (the gateway's door; anonymous mode needs no token; use the values file's `gateway_port:` override when set). Watch the demand drop stop the reconstructor within one orchestrator pass: the worker exits clean — container exit code 0, the preempt-refused-`paused` line in the logs, the row still `PAUSED`, no orphan — and the response reads `resuming=false` (the projection gate over the stale stored true).
   4. Resume the row through the api route (`curl -X POST .../resume`). Watch the orchestrator restart an instance and the re-claim land within one poll interval: the row `WORKING` again, `resuming=true` over the frozen remembered position, the first live stage's publish clearing it, the bar continuing at the remembered count.
   5. Record the three incident-acceptance observations in the yield: the monotone bar (never regresses, never loses its counter), the re-claim within one poll interval of resume, and no `WORKING` row with a dead holder past the drain budget plus one preempt.
3. Update this plan: all phases `done` with dates and SHAs. Commit the plan update (prose).
4. Yield with the handoff summary. It must list, explicitly:
   - the branch (`job-lifecycle-redux`) and its HEAD SHA for the operator to push — the sandbox cannot push;
   - the capture-tool companion change (its repo, mounted at `/placeframe-capture-tool`): render "Resuming…" over the frozen bar when the row reads `resuming` — lands when it bumps its api-client pin, a paired release per the ADR;
   - the smoke's recorded observations;
   - every error encountered across the phase and its resolution.

Verification: preflight green; `git log --oneline` shows the `Run generate-datamodels`, `Run generate-clients`, and `Run generate-score` commits standing alone; `git status` clean.

## Out of scope (do not do)

- The capture-tool repo's code (the "Resuming…" rendering is a handoff item; the phone/box pair ships together).
- The gpu-orchestrator's demand predicate, convergence, `/state`, or pool law — only the queue-state poll's transport moves to the generated client.
- The localizer and the api's non-pause/resume routes.
- A reaper timer service, jump-table resume, server-derived display state, `lease_timeout_s` changes, k8s twins (the ADR's deliberately deferred list).
- Any change to the fence, the refusal channel's reasons, the heartbeat/timeout model, or the marker-based resume contract — the ADR retains all of it.
