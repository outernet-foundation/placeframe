---
updated: 2026-12-03
---

# GPU orchestration generalization ADR

This ADR generalizes the gpu-orchestrator from a 1-bit slot swap ("which of the pair runs") to count allocation ("how many of each class runs"), with the shipped behavior as the budget-starved degenerate case. It subsumes the landed demand-driven orchestration design: the seams that design established — the heartbeat router seam, the queue seam, the 600 s idle window, the 60 s stop budget, the docker-socket bind, the never-create law — carry forward unchanged. The next session authors the execution plan and orchestration doc from this ADR.

## Status and session protocol

1. **Brainstorming session (complete, 2026-12-03).** The two constraints were framed: VRAM starvation on small cards (avoid OOM by never co-running the pair) and capacity surplus on large cards (run several localizers or several reconstructors at once). The degenerate-case insight — today's system is the count allocator at K=1 — fixed the frame.
2. **Design sessions (complete, 2026-12-03).** Pools-not-creation, the slot-not-ceiling resolution, count-only knobs (VRAM arithmetic refused), the pool-is-envelope correction, declared-not-computed allocation, the warm-up contract, and runtime mutability. Settled designs 1 through 10.
3. **Interview rounds (complete, 2026-12-03).** The operator approved the boatyard change; ruled count-only knobs over MB budgeting; interrogated the pool ceiling into the slot; corrected the pool to K instances per class; ruled this session writes the ADR only — the plan and orchestration doc are the next session's work.
4. **Planning session (complete, 2026-12-03).** The plan (`gpu-orchestration-generalization-plan.md`) and the orchestration doc (`gpu-orchestration-generalization-orchestration.md`) were authored from this ADR. Two operator rulings were folded in during planning: the warm door yields to batch under contention (settled design 5's amended formula), and no codegen rides the stream (settled design 10's strike).
5. **Execution sessions (pending).** Land on branch `job-lifecycle`. The operator intends the stream squashed into the branch's prior changes at landing for a clean reviewable branch.

## Problem

The orchestrator answers one question today: which of `localizer`/`reconstructor` holds the GPU. `GPU_CONTENDED=true` is the statement "only one fits"; `false` is "both fit." Neither spelling can express the two shapes the field actually presents:

- **A 16 GB card** (the development machine, a 4080): only one GPU workload fits at a time. This is the shipped world, and it stays the world of that hardware.
- **A 32–96 GB card**: several localizers should serve several concurrent clients from one GPU, and several reconstructors should drain a deep queue concurrently. The single-localizer shape cannot serve this at all: the localizer runs torch inference synchronously inside its async handler (`workloads/localizer/src/main.py:83`), so one replica serializes every request — replicas are the only concurrency that exists today.

The k8s rendering already answers the batch half: KEDA scales the reconstructor 0–8 on queued depth, and the lease architecture makes any number of workers safe by construction (fenced leases, reaper, preempt-back-to-QUEUED, resume from shards). Compose has no KEDA. This ADR is that mechanism's compose twin, extended to the interactive class.

The development constraint is real and shapes the verification strategy: no big-VRAM machine is available, so the starved case is the regression case — the generalized policy must provably reduce to today's truth table at K=1, and everything beyond that is decision arithmetic testable without the hardware.

## Sources and subsumption ledger

| Source | Disposition |
|---|---|
| The placeframe fork (placeframe-super, the Clickable City super-repo) | Evidence, not code. It runs on 96 GB-VRAM hardware (a Nebius RTX PRO 6000) and wants multiple localizers serving concurrent clients on one GPU. It vendors placeframe as an unchecked-out submodule of the pre-score hand-compose generation; nothing is ported, and where a mechanism ends up matching theirs, the overlap is credited. It is the requirements record for the surplus-capacity world. |
| The k8s rendering (KEDA ScaledObject on queued depth) | The polestar. Batch scaling semantics are already answered there; this design is KEDA's semantics on compose, plus the interactive class k8s does not arbitrate (its localizer is always-on). |
| `demand-driven-orchestration.md` (landed, expunged) | Shipped behavior lives in `workloads/gpu-orchestrator/AGENTS.md`. Every seam carries forward: the heartbeat, the queue poll with hold-last-sample, the idle window, the stop-first converge, the 60 s reconstructor stop budget, the docker-socket annotation, the loopback operator surface. This ADR changes what the pass computes and how many containers it actuates, not how demand is observed or how stops behave. |
| Job lifecycle ADR, settled design 7 | The orchestrator never writes to the job lifecycle. Unchanged and load-bearing here: scaling means starting and stopping containers, and every preemption still reaches the worker as SIGTERM. |

## Settled design

Each entry is closed by principle or by operator ruling. The rationale is recorded so later sessions do not work it out again.

### 1. Count allocation, not slot swap

**Decision: the pass computes desired instance counts per class from two provisions and a total slot cap. `GPU_SLOTS` (K) replaces `GPU_CONTENDED`; `LOCALIZER_PROVISION` and `RECONSTRUCTOR_PROVISION` join it. Defaults 1, 1, 1.**

VRAM arithmetic was rejected. A cost table would be false precision: the localizer's footprint grows with its per-replica map cache (`_maps`), the reconstructor's varies by pipeline phase, and PyTorch's caching allocator misreports both — so MB budgeting errs in exactly the direction that OOMs. The operator's empirical knowledge ("three of these fit on this card") is cheaper and more honest stated as a count. K is necessary and cannot be the only knob: with K alone the system must invent the split itself, which is settled design 4's refused problem. The three knobs are all integers counting containers; none is a byte count.

`GPU_CONTENDED` retires. Migration: `true` maps to `GPU_SLOTS: 1`, `false` to `GPU_SLOTS: 2`. At `(provisions 1, 1, K=1)` the policy is byte-for-byte today's contended truth table; at `(1, 1, K=2)` it is today's uncontended mode with demand gating. The equivalence to today's truth table at K=1 is a unit test, and it is the 4080's job.

### 2. Pools are derived, never declared

**Decision: compose creates K localizer instances and K reconstructor instances, all stopped. The orchestrator actuates only by starting and stopping pool members. The pool is not a knob.**

The never-create law survives: the orchestrator never creates containers. Creation stays compose's, at `up`, through the existing `boatyard/autostart: "false"` flow — `up` creates every instance stopped, the loop's first tick starts what the policy wants, one boot path in every deployment, `down` tears down what compose made. The orchestrator cloning containers by copying Docker inspect output was refused: it re-implements compose's creation semantics (network attach, healthcheck config, labels) and drifts.

The pool is K per class because the pool is the envelope of reachable states, and provisions are runtime-mutable: under a total cap of K no class can ever usefully exceed K instances (l, r ≤ K follows from l + r ≤ K), so K-per-class is the exact envelope — any smaller pool forecloses a state the operator can legally request at runtime, any larger creates instances that can never run. Tying the pool to the provisions was the refused alternative: it coupled the capacity envelope to the current policy and made runtime PATCHes hit pool clamps that only a re-up could lift.

Stopped instances are free: no image pulls beyond the shared image, no GPU device reservations held (device requests are runtime attributes of running containers), no runtime cost — disk metadata and `docker compose ps` noise.

### 3. The slot, not a static ceiling

**Decision: the score workload carries `boatyard/replicas: "${GPU_SLOTS:-1}"` on the localizer and reconstructor workloads; boatyard's replicas template emits `deploy.replicas` with that value; docker compose interpolates the slot from the per-run env file at `up`. Values is the single source of truth; the score file carries a marker, never a count.**

A static authored count in the score file was refused: it splits the truth between the score file (ceiling) and values (actual), the exact redundancy the operator rejected. The annotation value is the slot spelling itself, passing through the template like `boatyard/restart`'s value passes through its template. The annotation is compose-only — the k8s path accepts it in the vocabulary and consumes nothing (k8s activation stays KEDA for the reconstructor and always-on for the localizer, same as `boatyard/docker-socket`'s compose-only consumption).

Two mechanical spikes gate the mechanism, not the design, and the plan runs them first:

- Does a literal `${GPU_SLOTS:-1}` survive score-compose's patch pipeline un-dollar-doubled into the rendered artifact? (Score dollar-doubles `$` in some workload content; the ngrok command workaround exists because of it.)
- Does `docker compose up -d --no-start` honor `deploy.replicas` by creating all K stopped, with the shared `com.docker.compose.service` label and deterministic instance names?

Fallbacks, in order, if the spikes fail: a static annotation value (the ceiling split returns, accepted reluctantly); `--scale` flags computed from values in boatyard's up verb (no generation change, but instance count becomes invocation state rather than artifact truth).

### 4. Allocation is declared, not computed

**Decision: there is no utility function and none is derived. The provisions are the operator's spelled utility function.**

The units are incommensurable — client-facing latency in milliseconds against job completion in minutes — and the exchange rate is a business judgment living in the operator, not in any measurable signal. Localization demand is a boolean heartbeat; batch demand is exact counts; nothing in the tree relates a localize-query-second to a reconstruction-minute. The canonical puzzle — ten localizing clients, ten queued reconstructions, K=3: three localizers, two-and-one, or one-and-two? — has no derivable answer. Its three candidate answers are exactly the three settings of `LOCALIZER_PROVISION` (3, 2, 1), and the operator picks from knowledge the system does not have. The system's duties are the derivable ones: safety (never exceed K), demand gating (run nothing that is not demanded), priority (localization wins when K forces a choice), and degeneracy (defaults reproduce today). Proportional adaptation — the split following relative load — is deferred until field data exists.

### 5. The policy formula

**Decision: per pass, with the demand seams unchanged:**

- localization demand active ⟺ heartbeat age ≤ idle window (the router seam, unchanged);
- batch demand = `queued > 0 OR in_flight > 0` (the queue seam, unchanged; a paused job still counts in neither bucket);
- `desired_local = min(LOCALIZER_PROVISION, effective_slots)` when localization demand is active;
- else 0 when batch demand is active — the door yields to batch under contention, exactly today's swap;
- else 1 — the warm front door, warm only when nothing else is demanded;
- `desired_recon = min(RECONSTRUCTOR_PROVISION, queued + in_flight, effective_slots − desired_local)` — unchanged.
- `effective_slots = min(GPU_SLOTS, instances compose actually created)` — the clamp that lets the code land before the score-tier wiring does, and that degrades loudly (an Error log per rising edge, like the held-out hint) when values name a K the artifacts do not provide.

When K ≥ the sum of provisions both min-terms reduce to the provisions: run what is demanded, no cross-class contention — the uncontended world, emergent. When K forces a choice, localization wins and batch takes the remainder — today's law, generalized. Scale-up starts the lowest-numbered stopped instance of a class first, so instance #1's map cache stays warm across idle windows; scale-down stops the highest-numbered running instance first. Worker busy-ness is invisible to the orchestrator (lease rows carry no worker identity), so worker eviction is arbitrary by instance number, and the existing preempt protocol absorbs a busy victim — one checkpoint cycle inside the 60 s stop budget. The idle window is the anti-thrash hysteresis, as it already is for the swap: expiry scales down, a heartbeat scales up, and no new oscillation guard is added.

### 6. Demand stays boolean in v1

**Decision: localization demand remains a boolean heartbeat. Provisions run whenever the class is demanded; nothing scales on measured load.**

The fork's ten clients get all P_L localizers the moment one client queries, which over-provisions in the safe direction (idle VRAM, not failed requests). Measured need — heartbeat rate or the API's outstanding-request count driving the count — needs field data for throughput constants and smoothing, none of which exists. Deferred, not open.

### 7. Runtime mutability

**Decision: `PATCH /policy` extends from the two timers to all five knobs, in-memory, evaporating at restart. `gpu-policy set` gains the flags. `/state` reports boot and effective values side by side.**

Zero is a legal provision. `RECONSTRUCTOR_PROVISION: 0` is the class-level pause — "completely stop reconstructing" — and it is a different axis from per-job `PAUSED` (an operator hold on one job); both exist, and the docs state the distinction. Runtime K is capped at boot K — raising it cannot create instances that do not exist, and the clamp logs loudly. Provisions clamp to `[0, effective K]`. Durability stays "values is truth at boot": no state volume, no persistence — the operator who wants a durable change edits values and re-ups, which is the same path that changes the pool. The drift risk (restart mid-override silently reverting capacity policy) is covered by visibility, not persistence: `/state` shows boot-vs-effective so `gpu-policy status` surfaces it.

### 8. The warm-up contract

**Decision: `/localizer-address` answers with the address of one specific healthy localizer instance, rotating among the healthy ones, and null when none is healthy. No consumer-side retry exists.**

A running localizer container is not a serving localizer: models load at module import (`workloads/localizer/src/main.py:66`) before uvicorn accepts, so a starting replica is in DNS but behind a closed door. With one replica this window is the deliberate null-answer. With N, Docker's embedded DNS resolves the service name round-robin across running containers — the moment a second replica's container starts, roughly 1/N of requests would be steered to the not-ready-yet instance and die with connection-refused, which the API would turn into an uncoordinated 503 indistinguishable from a warm-up gap. A health gate alone does not close this: guaranteeing a warm replica exists and then answering the service DNS name hands the caller a round-robin lottery ticket. So the orchestrator answers with a specific healthy replica's address — it already lists the instances and reads `State.Health` (the deferred item from the shipped design, now load-bearing), container names resolve on the compose network's embedded DNS, and the API resolves the address per request, so per-request rotation through the orchestrator preserves load spreading. The localizer already carries `/version` liveness and readiness probes (`stack/score/localizer.yaml`) and boatyard's healthcheck template converts them, so "healthy" ≈ "serving" is already true. The 503 + `Retry-After` wire contract is unchanged.

Per-replica addressing does not reach map-sharded routing: every replica still serves every map, and the accepted v1 cost stays — every replica eventually caches every hot map (N× duplicated map memory). What remains deferred is shard-aware selection, which needs map-to-replica assignment, not just replica addresses.

### 9. The boatyard replicas annotation

**Decision: a new `boatyard/replicas` annotation joins the restart family: a scalar annotation validated as a positive integer or a `${...}` slot spelling, consumed by a new compose patch template that sets `deploy.replicas` on the workload's service.**

The change is a `restart.tpl` clone: the annotation constant and vocabulary entries in `src/boatyard/models/workload.py` (the closed `boatyard/*` label list refuses unknown labels, so registration is required), a value validator, the template, the registration in `score_compose.py`, and tests. No up/down/compose changes — the `up -d --no-start` flow and the held-service selective start already do the right thing with N instances, and the compose document models are `extra="allow"`. No k8s twin. Boatyard is an external repo: the change is committed on a local branch at the boatyard bind mount and handed to the operator to push and release; placeframe consumes it via the floor bump and relock, and the score-tier phase of the plan is gated on that release existing.

### 10. Wire, docs, tests

The lease-server has zero changes. The localizer has zero code changes. The api has zero changes: the orchestrator's answer is already a serving address, so the proxy carries no retry. The orchestrator's OpenAPI schema changes on `/state` and `/policy` shapes, but the orchestrator is not a codegen surface — `openapi-client-codegen.yaml` carries exactly three projects (api, localizer, lease-server), no orchestrator client exists, and both of its consumers (the api's router, `gpu-policy`) speak raw httpx by design — so no codegen rides this stream at all; the `/localizer-address` response shape is unchanged.

Docs: `workloads/gpu-orchestrator/AGENTS.md` is rewritten (count allocation, the pool law, the formula, the knobs, the warm-up contract, the runtime-mutability semantics); the data-flow and policy paragraphs of `workloads/AGENTS.md` update; `stack/AGENTS.md` records the replicas annotation; the values sample replaces `GPU_CONTENDED` with the three knobs.

Tests, at minimum: the K=1 equivalence proof against today's truth table; the decision arithmetic (demand gating, warm door, remainder allocation, clamps); converge over instance sets (start lowest, stop highest, stop-first ordering preserved); the healthy-replica address (rotation across healthy instances, a starting replica never answered); the PATCH knobs with floors and boot-vs-effective reporting.

## Open questions

None. The two spikes in settled design 3 are mechanical verifications with fallbacks already chosen; they gate the plan's mechanism choice, not this design.

## Deliberately deferred (not open)

- **Measured VRAM feedback** (nvidia-smi scale-until-pressure). Untestable on the development hardware; static counts are the declared, honest floor.
- **Measured-need scaling** for the localizer (heartbeat rate or outstanding requests driving the count). Needs field data for throughput constants and smoothing.
- **Per-replica idle detection** for worker eviction. Needs worker identity in lease rows, which the lease-server does not carry.
- **Map-sharded routing** to deduplicate per-replica map caches. Needs map-to-replica assignment beyond the plain healthy-replica addressing the router already answers with.
- **k8s localizer scaling.** The annotation is compose-only; the k8s localizer stays always-on single-replica.
- **Localizer request threading.** The sync-inference-in-async-handler serialization is the localizer's own deferred work; replicas are the concurrency answer until then.

## Consequences

- The next session authors the plan and orchestration doc from this ADR; execution lands on `job-lifecycle`, and the operator reshapes the stream into the branch's prior changes at landing (codegen commits stay canonical and standalone through any reshape, per the rebase style guide).
- The boatyard change rides the external-repo flow: local branch at the bind mount, operator push and release, then the placeframe floor bump and relock. The score-tier phase is blocked until the release exists; the orchestrator code phases are not — the `effective_slots` clamp keeps the tree coherent against today's 1+1 artifacts.
- Migration is a values-file edit: `GPU_CONTENDED: true` → `GPU_SLOTS: 1`, `false` → `GPU_SLOTS: 2`, plus the two provisions. No database, wire, or client migration; no codegen rides this stream at all.
- What the 4080 cannot verify, stated for whoever has the hardware: whether N localizers actually serve N concurrent clients, and whether N reconstructors share one GPU without allocator interference. The decision layer is covered by unit tests; the field list above is not.
- The equivalence test is the contract that the generalization changes nothing for starved hardware. Breaking it is a regression, not a tuning question.
