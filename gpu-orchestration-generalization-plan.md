---
updated: 2026-12-03
---

# GPU orchestration generalization execution plan

Linear execution plan for `gpu-orchestration-generalization.md` (the ADR, same directory). The ADR is the design authority; this file is the sequencing authority and the progress record. Where this plan spells out a concrete choice the ADR leaves open, the choice is made here and is not to be re-deliberated during execution:

- **Wire names** — `/state` and `/policy` shapes are fixed in phase 3's steps.
- **The warm door never exceeds the localizer provision** — the door is `min(1, localizer_provision, effective_slots)`, so `LOCALIZER_PROVISION: 0` is a class-level localizer pause the door yields to (the ADR spells the door as "else 1" at default provisions; the bound only binds at zero).
- **Instance identity** — the compose instance number is the `com.docker.compose.container-number` label (confirmed on this host's pinned compose 5.6.1 output; the numeric suffix of the container name is the fallback if phase 2's spike disproves the label on created-stopped replicas).
- **`effective_slots`** — `min(GPU_SLOTS, created localizer instances, created reconstructor instances)`, computed per pass.
- **PATCH clamps** — `gpu_slots` below 1 is a 400, above boot K clamps to boot K with an Error log; provisions clamp to `[0, gpu_slots]`; the timers keep their 400-below-floor behavior.
- **The boatyard branch** — `replicas-annotation`, created from `dev` at the bind mount.
- **The retry helper** — a two-attempt loop extracted beside its single call site (the no-nested-try permission), and `resolve_localizer_address` returns the `LocalizerAddress` model rather than a bare string.

## Session mechanics

1. **Entry.** A session executing this plan reads this file first, then the ADR sections each phase cites. The first action after reading is `git status` on the repo root (`/workspace/placeframe`, branch `job-lifecycle`; phase 1 instead checks `/workspace/boatyard`); the tree must be clean before starting a phase. If it is not, stop and report.
2. **Execute exactly one phase.** Phases run in numbered order. Never start a phase whose status is `done`, never run two phases in one session, never reorder. Each phase is sized for one session's fresh context.
3. **Partial phases.** If a phase cannot finish in the session, stop at a clean commit boundary, set its status to `in progress`, append a one-line resume note under the phase heading stating the last completed step, commit the plan update, and yield. The next session resumes from that step.
4. **Commits.** Commit as you go, one logical step per commit. Prose (`.md`) and code never share a commit. Codegen commits are always standalone with canonical messages (`Run generate-score` is the only one this plan expects). Subjects under 72 characters, no body, no trailers. Never push — the operator pushes. Never rewrite history.
5. **Yield.** At phase end: run the phase's Verification block, set the phase status to `done` with the date and the last commit SHA, commit the plan update as its own prose commit, then yield to the operator with a summary that lists every error encountered and how it was resolved. The operator closes the session and points the next one at this file.
6. **Ambiguity rule.** If the code contradicts the ADR in a way this plan does not anticipate, or a step cannot be executed as written, stop and surface it in the yield. Do not improvise design decisions.

## Environment facts for every session

- Repo root `/workspace/placeframe`, branch `job-lifecycle`. The boatyard repo is bind-mounted at `/workspace/boatyard` (branch `dev`) — phase 1 works there, every other phase works in placeframe. Sandbox: uv on PATH (install from `https://astral.sh/uv/install.sh` if missing), GPU passthrough, `boatyard.values.yaml` pre-configured — never overwrite it (it sets no `GPU_*` keys, so no values migration happens on this machine).
- Sync before Python work: `uv sync --all-packages --extra cuda` from the repo root (never inside a service directory).
- Lint/type/format: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`.
- Tests: `uv run pytest <path>` scoped per phase; the full battery runs only in phase 8.
- Docker and the pinned compose binary (`~/.cache/boatyard/compose/v5.6.1/x86_64/docker-compose`, cache confirmed populated) are available. A live stack is running on this machine under project `placeframe-core-cuda` — phases 1–7 do not touch it.
- Never run bare `docker compose` against the placeframe artifacts; phase 2's spike fixture and phase 8's smoke are the sanctioned compose invocations.

## Coherence brackets

None. Every phase lands green at its boundary: the orchestrator's source, tests, and HTTP surface change together in phase 3; no codegen depends on the orchestrator's schema (the ADR records that no client exists); the score artifacts regenerate only in phase 6 after their sources change.

## Status

| # | Phase | Status | Completed |
|---|---|---|---|
| 1 | Boatyard replicas annotation | done | 2026-12-03, 967ad86a406b36434bdbcce020f617c4fece0828 |
| 2 | Mechanism spikes | done | 2026-12-03, bb69a22b105495a70fe009a704478acd4097d83e |
| 3 | Orchestrator count-allocation rewrite | done | 2026-12-03, 8a8fa7945c8dbb8d1c5eb582d30ec5163745c1b3 |
| 4 | gpu-policy count flags | done | 2026-12-03, 8faa671f6e48077b3228aaf5a85acd1ea911daea |
| 5 | API connection-refused retry | done | 2026-12-03, f85b6aa4ee42b54bbb997cffcacdd7ff8fc8bfc5 |
| 6 | Score tier, floor bump, and regen | done | 2026-12-03, d3b8561c43200e2ee13dfd7fee333bc27f12deee |
| 7 | Agent-doc hardening | done | 2026-12-03, 848fd72c0ed6e609d26f829cbf8a93e9724dfebc |
| 8 | Endgame verification and handoff | done | 2026-12-03, 883fdf3e987e044121a309170ca267b4ebe72200 |

## Phase 1 — Boatyard replicas annotation

Goal: boatyard accepts and renders the `boatyard/replicas` annotation, on a local branch at the bind mount, ready for the operator to push and release.

ADR cites: settled designs 3, 9.

Steps (repo `/workspace/boatyard`, clean tree required; `git checkout -b replicas-annotation` from `dev` first):

1. `src/boatyard/models/workload.py`: add `REPLICAS_ANNOTATION = "boatyard/replicas"`; register it in `SCALAR_ANNOTATIONS` and `STANZA_LABELS`; validate in `_validate_deployment_surface` that the value matches `^[1-9][0-9]*$` (a positive integer) or `^\$\{[A-Z][A-Z0-9_]*(?::-[^{}]*)?\}$` (a slot spelling with an optional default) — anything else raises a `ValueError` naming the two accepted shapes.
2. `src/boatyard/score_patch_templates/replicas.tpl`: a `restart.tpl` clone. Header comment records: the annotation sets the compose instance pool size (consumed by this compose patch only — no k8s twin; the k8s path accepts the annotation in the vocabulary and consumes nothing, activation there stays KEDA for the reconstructor and always-on for the localizer); the value is validated by the workload lens before generation (templates are data and cannot refuse); presence is the trigger, the annotation value the count. Body: dig `boatyard/replicas` per workload, set `services.{{ $workloadName }}-{{ $containerName }}.deploy.replicas` to the annotation value, and carry the self-gating empty-patches fallback (the `{{- if not $matched }}\n[]\n{{- end }}` shape every shipped template carries).
3. `src/boatyard/score_compose.py`: `REPLICAS_TEMPLATE = "replicas.tpl"`, added to the `templates=[...]` list in `generate_compose` immediately after `RESTART_TEMPLATE`.
4. Tests in `tests/test_score_generate.py`:
   - `SHIPPED_TEMPLATES` gains `replicas.tpl` (the exact-set and self-gating tests then cover it automatically).
   - Update every exact template-list assertion (the sites asserting `["probe-adapter-healthchecks.tpl", "restart.tpl", "docker-socket.tpl"]` and the gpu-variant twins) to include `replicas.tpl` in the position the registration list spells.
   - Lens tests: `3` and `${GPU_SLOTS:-1}` and `${REPLICAS}` pass; `0`, `-1`, `1.5`, `three`, `${lowercase}`, `${}`, `$unclosed` refuse with the shapes named.
   - A template-content test in the restart family: assert the `dig "metadata" "annotations" "boatyard/replicas"` line and the `deploy.replicas` path spelling.
   - A post-pass survival test: drive `generate_compose` with the `ComposeBashRecorder` harness and a rendered fixture whose localizer-style service carries `deploy.replicas: ${GPU_SLOTS:-1}`; assert the final artifact keeps the single-`$` spelling (proving the `COMPOSE_SLOT` pass-through, not assuming it).
5. `uv run ruff check .` and `uv run pytest` from `/workspace/boatyard`.

Commits: one code commit on `replicas-annotation` — `Add the boatyard/replicas annotation and compose template`.

Verification: ruff and pytest green in `/workspace/boatyard`; `git status` clean there. The yield must carry the branch name and HEAD SHA for the operator to push and release — phase 6 is gated on that release, phases 2–5 are not.

## Phase 2 — Mechanism spikes

Goal: the two mechanical facts settled design 3 gates the mechanism on, verified against the real tools, recorded here.

ADR cites: settled designs 2, 3.

Both spikes run in `/tmp/opencode/spike-replicas` and record their outcomes under Results below; the recording is the phase's deliverable, committed as this plan's prose update. A failed spike does not stop the plan — the ADR pre-ruled the fallbacks, and phase 6 substitutes the recorded mechanism. No source changes; no commits other than the plan amendment.

Spike 1 — the `${GPU_SLOTS:-1}` survival through the score tools:

1. Workdir `/tmp/opencode/spike-replicas`. Copy `/workspace/boatyard/src/boatyard/score_patch_templates/replicas.tpl` (phase 1's branch) there.
2. Write `app.yaml`: a score workload named `app` whose `metadata.annotations` carries `boatyard/replicas: "${GPU_SLOTS:-1}"`, one container `app` with `image: docker.io/library/busybox:1.36`.
3. `score-compose init --no-sample --patch-templates ./replicas.tpl` then `score-compose generate app.yaml --output compose-spike.yaml`.
4. PASS iff `compose-spike.yaml` carries `services.app-app.deploy.replicas` with the literal single-`$` spelling `${GPU_SLOTS:-1}`. A `$$`-doubled spelling, a dropped key, or a missing `app-app` service is FAIL.
5. k8s acceptance: in a second scratch dir, `score-k8s init --no-sample` then `score-k8s generate <the same app.yaml> --output k8s-spike.yaml` — PASS iff the command succeeds (the annotation is accepted and unconsumed); any refusal of the workload document is FAIL.
6. Interpolation: run `~/.cache/boatyard/compose/v5.6.1/x86_64/docker-compose -f compose-spike.yaml config` with `GPU_SLOTS` unset (expect `replicas: 1`) and with `GPU_SLOTS=3` (expect `replicas: 3`). Record both.

Spike 2 — `up -d --no-start` honoring `deploy.replicas`:

1. In the same workdir write `pool.yaml`: compose project `spike-pool` with two services — `localizer` carrying `deploy.replicas: ${GPU_SLOTS:-1}` and `other` without — both `docker.io/library/busybox:1.36` with `command: ["sleep", "3600"]`.
2. `env GPU_SLOTS=3 ~/.cache/boatyard/compose/v5.6.1/x86_64/docker-compose -f pool.yaml -p spike-pool up -d --no-start` (if the cached binary is missing, download it from the `v5.6.1` GitHub release URL into the same cache path and `chmod 755`).
3. PASS iff `docker ps -a` filtered on the `com.docker.compose.project=spike-pool` label shows exactly 3 `localizer` instances plus 1 `other`, all created and stopped; every localizer instance carries `com.docker.compose.service=localizer` and a distinct `com.docker.compose.container-number` (1, 2, 3); names are deterministic (`spike-pool-localizer-1` and siblings).
4. The selective-start shape: `docker-compose -f pool.yaml -p spike-pool start other` — `other` runs, all localizer instances stay stopped.
5. Teardown: `docker-compose -f pool.yaml -p spike-pool down -v`.

Results (filled in by this phase's session):

- Spike 1: FAIL — the surviving spelling is none: score-compose 0.42.0 (boatyard's pin) errors at generate, `json: cannot unmarshal string into Go struct field DeployConfig.services.deploy.replicas of type int`; 0.50.0 refuses identically (a pin bump does not rescue it); a static `3` control emits `services.app-app.deploy.replicas: 3` cleanly, confirming the fallback path; score-k8s acceptance PASS; interpolation unset=not run, `GPU_SLOTS=3`=not run (generate failed, no artifact).
- Spike 2: PASS — created counts 3+1, container-number label present YES, names spike-pool-localizer-1, spike-pool-localizer-2, spike-pool-localizer-3, spike-pool-other-1 (all created and stopped; selective `start other` ran it alone while every localizer instance stayed stopped).
- Fallback engaged: spike 1 → static annotation value.

Verification: the Results lines filled; the plan update committed as prose; `git status` clean in both repos; no source changes anywhere.

## Phase 3 — Orchestrator count-allocation rewrite

Goal: the orchestrator computes desired instance counts per class, converges instance sets, gates the address on health, and exposes the five knobs.

ADR cites: settled designs 1, 2, 4, 5 (the amended formula), 6, 7, 8; the Sources ledger's carried seams.

Steps:

1. `settings.py`: replace `gpu_contended` with `gpu_slots: int = Field(default=1, validation_alias="GPU_SLOTS")`, `localizer_provision: int = Field(default=1, validation_alias="LOCALIZER_PROVISION")`, `reconstructor_provision: int = Field(default=1, validation_alias="RECONSTRUCTOR_PROVISION")`. Extend the boot-clamp validator in the timer-floor style: `gpu_slots < 1` clamps to 1 and a provision `< 0` clamps to 0, each with an Error log.
2. `orchestrator.py`:
   - `BootState`: `gpu_contended: bool` is replaced by `gpu_slots: int`, `localizer_provision: int`, `reconstructor_provision: int` — runtime-mutable in place like the timers.
   - Instance plumbing: `CONTAINER_NUMBER_LABEL = "com.docker.compose.container-number"`; `_instances_by_service() -> dict[str, list[Container]]` — the label-filtered list per class (the filter set is unchanged), each list sorted by instance number (the label's int; if the label is missing on an instance, the numeric suffix of `container.name`). `require_managed_pair` in `main.py` and the convergence guard below both consume it.
   - Per pass: `effective_slots = min(state.gpu_slots, len(localizer instances), len(reconstructor instances))`; store `self.effective_slots` (init 1). When `effective_slots < state.gpu_slots`, log an Error naming `GPU_SLOTS`, both created counts, and the effective value, and naming the remedy (raise the pool with a matching `GPU_SLOTS` at `boatyard up` or lower `GPU_SLOTS` in `boatyard.values.yaml`) — once per rising edge (a `clamp_edge` flag beside `hint_edge`).
   - The decision, replacing the truth table inline in the pass (settled design 5 as amended):
     - localization demand active → `desired_local = min(state.localizer_provision, effective_slots)`;
     - localization idle and batch demand active → `desired_local = 0`;
     - nothing demanded → `desired_local = min(1, state.localizer_provision, effective_slots)` (the warm front door, bounded by the provision);
     - `desired_recon = min(state.reconstructor_provision, queued + in_flight, effective_slots − desired_local)`.
   - Store `self.desired_local` / `self.desired_recon` (init 0) for `/state`.
   - The held-out hint survives with new wording: held out = localization demand active and `desired_local < min(localizer_provision, effective_slots)`, or batch demand active and `desired_recon < min(reconstructor_provision, queued + in_flight, effective_slots)`; the Info log names `GPU_SLOTS` and the provisions as the values-file knobs, once per rising edge, never per tick.
   - `converge(desired_local: int, desired_recon: int)`: stop-first (frees slots before starting); stops run highest instance number first within a class — localizer instances each drain `LOCALIZATION_DRAIN_SECONDS` then `stop()`, reconstructor instances each `stop(timeout=RECONSTRUCTOR_STOP_TIMEOUT_S)`, `wait()` after each stop; starts run lowest instance number first; raise `ValueError` naming the class when the pool holds fewer instances than a desired count (the out-of-band-deletion guard — `effective_slots` should make it unreachable).
   - Health: `healthy_localizer_count()` — for each running localizer instance, `container.reload()` then read `attrs["State"]["Health"]["Status"]` (a container without a healthcheck reads as not healthy). `localizer_address()` returns the URL iff `healthy_localizer_count() >= 1`, else None. `running_counts() -> dict[str, int]` replaces `running_services()`.
   - `set_policy_values(...)` replaces `set_timer_values`, mutating the five BootState knobs with an old→new Info log per changed value.
3. `main.py`:
   - `StateReport` fields: `running_localizers`, `running_reconstructors`, `healthy_localizers`, `desired_localizers`, `desired_reconstructors`, `localization_demand_active`, `reconstruction_demand_active`, `queued`, `in_flight`, `effective_slots`, `boot_gpu_slots`, `boot_localizer_provision`, `boot_reconstructor_provision`, `boot_idle_window_seconds`, `boot_poll_interval_seconds`, `gpu_slots`, `localizer_provision`, `reconstructor_provision`, `idle_window_seconds`, `poll_interval_seconds`, `last_pass_at` — the unprefixed five are the effective values, the `boot_`-prefixed five the boot values, side by side per settled design 7. The old `running`/`managed`/`gpu_contended` fields are gone.
   - `PolicyUpdate` gains `gpu_slots`, `localizer_provision`, `reconstructor_provision` (`int | None`); `PolicyResponse` carries the five effective values.
   - `patch_policy` validation: timers below their floors → 400 (unchanged); `gpu_slots < 1` → 400; `gpu_slots > boot_gpu_slots` → clamp to `boot_gpu_slots` with an Error log naming both values (raising K cannot create instances); provisions clamp to `[0, gpu_slots]` after its own clamp. Every applied mutation logs old→new.
   - `get_localizer_address` response shape is unchanged (`address`, `retry_after_seconds`); non-null only when a healthy localizer exists.
   - `bootstrap` wires the new BootState fields and stores the boot values (the effective copy mutates; `boot_*` is captured at construction).
4. `tests/fakes.py`: `FakeContainer` gains `instance_number` (default 1, spelled into the `com.docker.compose.container-number` label) and a health status (default `"healthy"`, spelled into `attrs["State"]["Health"]["Status"]`), plus a no-op `reload()`; the collection and `boot_the_loop` key containers by service → list of instances (default one per class); `BASE_VALUES` gains `gpu_slots=1`, `localizer_provision=1`, `reconstructor_provision=1`.
5. Tests:
   - `test_orchestrator_settings.py`: the new boot clamps (slots below 1, negative provisions) beside the existing timer floors.
   - `test_orchestrator.py`: the K=1 equivalence proof — `test_k1_equivalence_matches_the_shipped_truth_table`, parametrized over the demand cells at provisions (1, 1), asserting desired counts and converge events equal the shipped truth table (localization active → localizer only; localization idle + batch → reconstructor only; nothing demanded → localizer only). Decision arithmetic beyond K=1: the K=2 cells (both demands → (1, 1); localization only → (1, 0); batch only → (0, 1); nothing → (1, 0)); the (2, 1) provisions at K=3 with ten queued → (2, 1); zero provisions (the class pauses, including the door yielding to `LOCALIZER_PROVISION=0`); demand gating; the `effective_slots` clamp with a shrunken pool and its rising-edge Error; the held-out hint's new wording once per rising edge. The poke/cadence/poll-holding tests carry over on the reworked fakes.
   - `test_converger.py`: start lowest / stop highest over 3-instance pools; per-class stop shapes preserved (drain + plain stop vs timed stop); drift repair; the missing-instance `ValueError`.
   - `test_http.py`: `/state`'s new fields (boot and effective side by side); `/localizer-address` health-gated (healthy → address; running-but-starting → null + `retry_after_seconds`; stopped → null); `/policy` five-knob PATCH (floor 400s, the boot-K clamp with Error, provision clamps, old→new logs).
   - `test_policy.py`: reworked to the five-knob validation surface.
6. `uv sync --all-packages --extra cuda` before the battery.

Commits: code commits at logical boundaries (the settings+orchestrator core; the HTTP surface; fakes+tests may share the commit of the source they cover).

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/gpu-orchestrator`. The equivalence test is the contract — a failure there is a regression, not a tuning question.

## Phase 4 — gpu-policy count flags

Goal: the operator verb speaks the five knobs.

ADR cites: settled design 7.

Steps on `scripts/src/scripts/gpu_policy.py`:

1. `set` gains `--slots`, `--localizer-provision`, `--reconstructor-provision` (plain `int` options, `Annotated` typer style, help naming the knob); the payload keys are `gpu_slots`, `localizer_provision`, `reconstructor_provision`; the "Nothing to set" guard covers all five options.
2. The output prints the five effective values from the `PolicyResponse`. `status` is unchanged (it pretty-prints whatever `/state` carries).
3. `scripts/tests/test_gpu_policy.py`: `STATE_BODY` updates to the new `/state` shape; the set tests gain the count options (payload assertion); the status test's key assertions update to the new fields.

Commits: one code commit — `Add the count knobs to gpu-policy set`.

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest scripts/tests/test_gpu_policy.py`.

## Phase 5 — API connection-refused retry

Goal: the localization proxy survives a DNS round-robin landing on a cold replica.

ADR cites: settled designs 8, 10.

Steps on `workloads/api/src/routers/localization.py`:

1. `resolve_localizer_address` returns the `LocalizerAddress` model: managed-null behavior unchanged (raises the 503 with the `Retry-After` header); unmanaged returns `LocalizerAddress(address=str(settings.localizer_router_address), retry_after_seconds=0)`. `get_localizer_version` uses `.address`.
2. The localizer call in `localize_image` moves into an extracted single-call-site helper — a two-attempt loop (the no-nested-try permission keeps it extracted): each attempt builds a fresh `ApiClient` (fresh transport → fresh DNS resolution); an `httpx.ConnectError` on attempt 1 leads to attempt 2; a second `ConnectError` raises `HTTPException` 503 with `UNAVAILABLE_DETAIL` and `Retry-After` set to the address response's `retry_after_seconds` (the orchestrator's hint, captured at resolve). `ApiException` propagates to the existing handling at the call site (422 → 422, else 503) on any attempt.
3. `localize_image` passes the resolved model's fields to the helper and keeps its response mapping unchanged.
4. Tests in `workloads/api/tests/test_localization_router.py`: the four existing resolve tests carry over against the model return; new tests monkeypatch the router module's `ApiClient`/`DefaultApi` to script connect-refused-then-success (assert one retry on a fresh client and the returned result) and refused-twice (assert the 503 with the `Retry-After` header).

Commits: one code commit — `Retry refused localizer connections once before the 503`.

Verification: `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest workloads/api workloads/gpu-orchestrator`.

## Phase 6 — Score tier, floor bump, and regen

Goal: the values knobs reach the artifacts, the pool is declared in the score sources, and the floor names the release.

ADR cites: settled designs 1, 2, 3, 9; Consequences (the boatyard release flow).

**Operator gate:** this phase requires the operator's release of phase 1's branch to exist. The released version is an operator input — the session pointing at this phase carries it (the handoff record or the pointing message names it). If the version is unknown or the release is not yet on the registry, stop and surface; do not guess a floor.

Steps:

1. `scripts/pyproject.toml`: `boatyard>=0.9.12` → `boatyard>=<released-version>`. Then `uv sync --all-packages --extra cuda` and `uv run lock-python` (the lock records the new boatyard before any generation runs).
2. `stack/score/compose/config.yaml`: replace `gpu_contended: ${GPU_CONTENDED:-true}` with `gpu_slots: ${GPU_SLOTS:-1}`, `localizer_provision: ${LOCALIZER_PROVISION:-1}`, `reconstructor_provision: ${RECONSTRUCTOR_PROVISION:-1}`. The k8s config twin carries no gpu outputs and is unchanged.
3. `stack/score/gpu-orchestrator.yaml`: replace the `GPU_CONTENDED` variable with `GPU_SLOTS`, `LOCALIZER_PROVISION`, `RECONSTRUCTOR_PROVISION` from `resources.config.*`.
4. `stack/score/localizer.yaml` and `stack/score/reconstructor.yaml`: add `boatyard/replicas: "${GPU_SLOTS:-1}"` to `metadata.annotations` with a one-line comment (the compose instance pool, interpolated from values at `up`; the k8s rendering consumes nothing). If phase 2 recorded a spike-1 fallback, the annotation value is instead the static spelling the ADR's first fallback names, and steps 2–3 keep the values knobs (the ceiling split the ADR accepted reluctantly).
5. Regenerate from a clean clone of the branch tip: `git clone --branch job-lifecycle . /tmp/opencode/clean` then in `/tmp/opencode/clean` run `uv run boatyard generate-score` (timeout 600000; the clone resolves boatyard from the registry — the release gate), and copy `stack/generated/**` back. Commit standalone, message exactly `Run generate-score`.
6. `scripts/tests/test_score_compose_generation.py`: the orchestrator env assertion drops `GPU_CONTENDED` and gains the three count passthroughs; the localizer and reconstructor service assertions gain `deploy.replicas == "${GPU_SLOTS:-1}"` (or the static spelling). Any other structure-test failure is a stop, not a test edit.
7. `boatyard.values.sample.yml`: replace the `GPU_CONTENDED` comment block with the three knobs — defaults shown commented, the migration mapping recorded (`true` → `GPU_SLOTS: 1`, `false` → `GPU_SLOTS: 2`, provisions default 1/1), the live-tunability note (`uv run gpu-policy`, floors: idle window 60 s, poll 5 s; K capped at boot K; provisions clamp to `[0, K]`). Its own commit.

Commits: the floor bump and score sources as code commits; the regen standalone canonical; the values sample as its own commit.

Verification: `grep` the compose core artifacts for `deploy.replicas: ${GPU_SLOTS:-1}` on the localizer and reconstructor services and the three count passthroughs in the orchestrator environment; review the k8s artifact diff (expect no functional change — the annotation rides the workload documents, nothing consumes it); `uv run ruff check .`, `uv run ruff format .`, `uv run basedpyright`, `uv run pytest scripts/tests`.

## Phase 7 — Agent-doc hardening

Goal: the co-located agent docs describe the shipped truth.

ADR cites: settled design 10; the AGENTS-SHARED doc rules (what a reader cannot derive from code; no status markers; prune by the mistake test).

Steps (one prose commit per doc):

1. Rewrite `workloads/gpu-orchestrator/AGENTS.md`: count allocation (the three knobs and defaults, `GPU_CONTENDED` retired with the migration mapping); the pool law (K stopped instances per class, never-create, `effective_slots` and its loud degradation); the amended policy formula (priority, the warm door and its provision bound, demand gating); start-lowest/stop-highest and instance identity; the health-gated address, DNS round-robin, and the api's one retry; the five-knob PATCH with boot-vs-effective reporting and restart evaporation; the two rising-edge logs.
2. `workloads/AGENTS.md`: the gpu-orchestrator service row and the data-flow localization paragraph — count-allocation wording, the 503 + `Retry-After` contract with the one connect-refused retry.
3. `stack/AGENTS.md`: record the `boatyard/replicas` annotation beside the autostart/restart annotation bullets — compose-only consumption, the values-interpolated pool size, no k8s twin.
4. `scripts/AGENTS.md`: the gpu-policy row gains the count flags.

Verification: prose only; `git status` clean after the commits.

## Phase 8 — Endgame verification and handoff

Goal: prove the branch, smoke the live stack, hand off.

ADR cites: Consequences (the equivalence contract, the field-verification list, the migration).

Steps:

1. `uv run --locked scripts/preflight.py` (timeout 600000) — the full battery. Fix anything it raises (fix, commit, rerun). No codegen gate can fail on this stream (the ADR records that no client exists).
2. Live smoke on this machine (the 4080 is the K=1 regression case; the stack is running under project `placeframe-core-cuda`):
   1. `uv run boatyard build --targets 'gpu-orchestrator api'` (timeout 600000) — the two images whose sources changed.
   2. `uv run boatyard up --quiet-pull` (timeout 600000) — re-creates the changed services and the now-replicated pool.
   3. Wait for the orchestrator's healthcheck to report healthy: `docker inspect --format '{{.State.Health.Status}}' placeframe-core-cuda-gpu-orchestrator-1` (bounded by the probe's timing: initial delay 30 s, 6 retries at 5 s).
   4. `uv run gpu-policy status` — record the output: the five knobs at boot defaults, `effective_slots: 1` (the values file sets no `GPU_SLOTS`, so the pool is 1+1).
   5. `docker ps -a --filter label=com.docker.compose.project=placeframe-core-cuda --format '{{.Names}} {{.State}}'` — exactly one localizer and one reconstructor instance, both created and governed by the loop (the orchestrator running, the GPU pair started per policy).
   6. `uv run gpu-policy set --slots 2` — the boot-K clamp engages (no 400, an Error log, the effective value stays 1); verify the log line via `docker logs placeframe-core-cuda-gpu-orchestrator-1`. Nothing to restore afterward — overrides evaporate at restart.
3. Update this plan: all phases `done`.
4. Yield with the handoff summary. It must list, explicitly:
   - the branch (`job-lifecycle`) and its HEAD SHA for the operator to push — the sandbox cannot push;
   - the boatyard branch `replicas-annotation` and whether the operator's release landed (phase 6's floor records it);
   - the values-file migration mapping for other operators (`GPU_CONTENDED: true` → `GPU_SLOTS: 1`, `false` → `GPU_SLOTS: 2`, plus the two provisions; defaults need no edit);
   - the field list for whoever has big-VRAM hardware: whether N localizers serve N concurrent clients, and whether N reconstructors share one GPU without allocator interference — untested here by design;
   - the landing intent: the operator squashes this stream into the branch's prior changes; no codegen commits ride the stream, so nothing constrains the reshape;
   - every error encountered across the phase and its resolution.

Verification: preflight green; the smoke's observations recorded in the yield; `git log --oneline` shows the `Run generate-score` commit standing alone.

## Out of scope (do not do)

- Measured VRAM feedback, measured-need scaling, per-replica idle detection, map-sharded routing, k8s localizer scaling, localizer request threading (the ADR's deliberately deferred list).
- Any change to the lease-server or the localizer's code.
- Adding the orchestrator to the client codegen (the operator's ruling: it is not a codegen surface).
- The capture-tool repo, the Unity packages, and any migration path beyond the values-file edit.
- boatyard's `AGENTS.md` (growing it is a human decision per its own rules).
