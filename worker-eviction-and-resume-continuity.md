---
updated: 2026-12-04
---

# Worker eviction and resume continuity ADR

This ADR owns three concerns exposed by one incident (2026-12-04, live `core-cuda` stack, reconstruction `57cae49e`): the resume-display flash, the orphaned-lease wedge, and the pause-demand policy they forced a ruling on. It sits on top of the lifecycle law (`workloads/lease-server/AGENTS.md`, landed via `reconstruction-job-lifecycle.md`) and changes none of it — the fence, the refusal channel, the heartbeat/timeout model, and the marker-based resume are all retained. What changes is who acts on the lease at worker exit, what the row displays during a resume, and how pause's demand-inertness is expressed.

## Status and session protocol

This document is the entry point for a fixed sequence of sessions. A session that opens by reading this doc must check this section first.

1. **Framing session (complete, 2026-12-04).** Incident diagnosed from logs and code; settled designs recorded; open questions enumerated under the strict bar. The operator ruled the pause-demand policy (settled design 7) during framing.
2. **Question-resolution sessions.** Work the open questions in listed order, one at a time, ruled in conversation by the operator. A ruling is closed only when folded back into this ADR as a settled design or a closed-question record, committed as its own prose commit.
3. **Lock.** When no open questions remain, record the lock in this section.
4. **Planning session.** A separate session turns the locked ADR into a plan per `processes/plan.md` in the shared style guides.

## Problem

An operator pause/resume cycle on a live reconstruction exposed two defects and one undecided policy. All three share one root: the row is shared mutable state coupled asynchronously to a worker that replays its entire control flow on every claim, while three independent actors (api, worker, gpu-orchestrator) react to one operator action through three channels with three latencies.

**Defect 1 — the resume flash.** Pause preserves the row's display state (phase `extracting_features`, progress 704/1968); resume flips the row to `QUEUED`, still preserving display state, so the UI correctly shows the resumed position. But resume means a full re-claim, and `run_reconstruction` always replays from the top: 606 MB tar download, rig rebuild, keyframe pass, then `set_phase(CANONICALIZING_IMAGES)`. A phase *change* clears the local progress numbers, so for the whole pre-work window the row reads `canonicalizing_images` with NULL progress — the UI's "preparing images, no counter" — until the pipeline re-reaches extraction and `set_total` restores the bar. The flash is a read projection of the replay: transient replay states are published as if they were job state.

**Defect 2 — the orphaned lease.** Pause drops the row into `PAUSED`, which counts in neither `queued` nor `in_flight`, so batch demand falls to zero and the gpu-orchestrator SIGTERM-evicts the reconstructor. The eviction handler (`_on_sigterm`) binds the then-current lease snapshot (attempt 5) as call parameters and spawns a concurrent task that first drains the uploader (~17 s here) and only then preempts. Meanwhile `worker_loop` — which does not stop on SIGTERM — abandons on the pause refusals, keeps polling, and after the operator's resume re-queued the row, the same dying process wins the fresh grant (attempt 6) and starts the job. The delayed preempt then fires with the stale attempt-5 echo, is refused 409 `superseded`, and `os._exit(0)` runs unconditionally — killing the process with attempt 6 orphaned: row `WORKING`, heartbeat frozen, no holder. Grants select `QUEUED` only, so the replacement worker cannot see the row; the reaper's stale filter is `lease_heartbeat_at < now() - 1800 s`, so the wedge lasts the full lease timeout. Two concurrent writers to one lease's fate, no synchronization.

**The policy gap.** Pause meant three different things at once: row-held display state to the api, a 409 refusal (information the worker treats identically to losing the lease) at the worker's next write, and zero batch demand to the orchestrator — which is what invited the eviction that raced the resume. No single place expresses what pause is supposed to do to the system.

## Settled design

Each entry was held against the strict bar and closed by principle or by operator ruling. The rationale is recorded so later sessions do not work it out again.

### 1. Eviction is a state of the worker loop, not a concurrent actor

**Decision:** SIGTERM sets a stop event and does nothing else. The concurrent preempt-and-exit task, its signal-time lease snapshot, and its unconditional `os._exit(0)` are deleted. The worker loop is the sole actor that drains, preempts, and exits; the pipeline's existing checkpoint machinery (the `raise_if_lease_lost` sites) gains a stop check alongside the lost check.

The incident's orphan is not a missing guard on one call; it is the shape of having two actors. A concurrent eviction handler must snapshot the lease because it cannot safely read shared state later — and a snapshot plus a long drain is exactly a stale-echo preempt racing a live re-claim. Folding eviction into the loop removes the race by construction: while the loop runs its exit sequence it is not polling, so no new claim can exist, and the lease it preempts is the lease in scope, read at exit time.

### 2. The exit invariant

**Decision:** the worker process exits holding no lease, where "holding" is read at exit time from exactly one place — the loop's own state. The exit sequence is: stop event observed → drain the uploader within the existing 55 s budget → preempt with the in-scope lease → exit by ordinary loop return (the `Worker stopped` log line already exists). `os._exit(0)` survives only as the uninterruptible-stage fallback and only *after* the preempt has been attempted from loop state.

The invariant, not any particular code shape, is the load-bearing rule. It is what makes the preempt-before-exit ordering non-negotiable: an exit that happens while a preempt was refused is an exit that may still own something. The one stage family that cannot checkpoint (SfM through pycolmap; also whole-phase compute in BA and OPQ/PQ) is why the fallback exists: when the drain budget expires with the pipeline thread still alive, the loop preempts from its own state anyway — the preempt succeeds even mid-SfM, the row returns to `QUEUED`, the dying thread's subsequent writes become superseded-refused noise, and the next worker re-runs SfM whole, which is already the documented SfM resume semantics.

### 3. No claims while stopping

**Decision:** once the stop event is set, the loop requests no new leases. A grant response that arrives racing the event (received before, observed after) is preempted immediately as part of the exit sequence rather than run.

The "dying process wins a fresh grant" path from the incident is deleted, not defended against. This is the loop-side complement of design 1: the same single-actor rule, applied at the claim boundary.

### 4. Exit refusal semantics

**Decision:** a refused preempt at exit is log-and-exit in every reachable shape, because each refusal reason independently proves the lease is not ours to return: `paused` — the row is PAUSED, claimable by nobody until the operator resumes; `superseded` — a newer attempt or a terminal state owns the row; a QUEUED-row refusal — the row was reaped or preempted by another path and is already claimable. The exit invariant holds in all three.

With designs 1–3 in place the self-race that produced the incident is unreachable; the remaining refusal shapes are external (another replica's poll running the reaper, an operator action) and each resolves to "the lease is not ours." Nothing at exit retries a preempt: a retry would re-introduce a second actor's timing judgment, which is the disease.

### 5. Display state is monotone across a claim: the phase floor

**Decision:** the publisher seeds a phase floor from the Lease response's remembered phase — the machinery already exists, the grant returns it. All writes originating from stages below the floor are suppressed: `set_phase`, `set_total`, and progress ticks, including the local numbers-clear that a phase change performs. A stage the pipeline passes *through* on its way to rehydrating a later stage is an implementation detail of resume, not job progress. Re-entering the floor phase publishes (numbers preserved, as today); advancing above it publishes normally.

Suppression must include the numbers-clear, not just the write: a suppressed `set_phase(CANONICALIZING_IMAGES)` that still cleared the local numbers would republish `extracting_features` with NULL progress — the flash by another door. The floor's ordering is the pipeline's stage order (the phase enum's declaration order), not any lexical order. The heartbeat continues to re-dispatch the last update — the remembered position — so the no-op progress write keeps stamping `lease_heartbeat_at` and the row reads as live throughout the rehydration window.

With the floor, pause→resume reads: bar freezes at 704/1968 → heartbeat keeps the row observably live → bar continues at 704/1968. No regression, no counterless interlude. The reaper's progress-nulling composes: a reaped row carries phase with NULL progress, the floor seeds from phase, and the first in-floor `set_total` restores the denominator at its durable offset.

### 6. Stage-initiated floor reset on genuine recompute

**Decision:** the floor is lowered only by a stage that proves its work is real: when a stage's marker validation fails (options-hash or pipeline-version mismatch — the existing marker contract), that stage resets the floor to itself and announces honestly ("canonicalizing 0/984").

Phase regression becomes legal exactly when it is true. Options are fixed per row, so within a row the only genuine-recompute trigger is a pipeline-version bump; that case must regress visibly, because the job really is starting over. The stage is the only actor that knows this — it owns its markers — which is why the reset lives stage-side rather than in the orchestrator or the publisher.

### 7. Pause stays demand-inert (operator ruling, 2026-12-04)

**Decision:** a PAUSED row continues to count in neither `queued` nor `in_flight`; batch demand falls to zero and the orchestrator stops the reconstructor. GPU-utilization semantics: a held job frees the slot, eviction is preempt-protected, and resume is cheap through the shard markers. The alternative — operator-hold semantics, where a recently-paused job keeps the worker warm for a grace window — was considered and rejected by the operator.

The accepted cost is the swap dance: under localization contention, a pause/resume cycle stops the reconstructor, brings the localizer up, then reverses it on resume, paying the reconstructor's boot-time model load each time. That is the price of demand-inertness and it is accepted deliberately. This ruling is what makes designs 1–4 load-bearing rather than defensive: the eviction path is not a rare spot-instance event here, it is the *expected* response to every pause.

### 8. queue-state carries `paused` explicitly

**Decision:** the queue-state response gains a `paused` count alongside `queued` and `in_flight`, so the exclusion of PAUSED from demand is an authored fact in one place — the lease-server's queue-state — rather than an inference from absence spread across the orchestrator's predicate. The orchestrator's demand predicate is unchanged: `queued > 0 or in_flight > 0`.

The lifecycle law's rule that PAUSED is excluded from every "holds no lease" set stays intact; this makes one of those exclusions visible on the wire. The field is additive: response model, OpenAPI spec, generated clients, orchestrator consumer. No schema change.

## Open questions

Held against the strict bar — open only while the desired behavior or the architecturally correct design is genuinely ambiguous.

### 1. Pause promptness at the checkpoint

Today a `paused` refusal sets the lost-flag and raises at the next checkpoint (`set_phase`, shard-loop iteration, post-reconstruct, pre-report); on slow stages the observed gap from operator pause to compute stop was on the order of minutes of GPU burn on a job whose writes were already being refused. Post-design-1 the *safety* consequences are gone (the exit sequence does not wait for the pipeline thread), so the question is purely about wasted compute and operator expectation: should a `paused` refusal — as distinct from `superseded` — abort pipeline compute promptly (a cancellation flag checked inside the per-item loops, distinct from the lease-lost checkpoint), or is checkpoint granularity the acceptable cost of not threading another flag through every stage loop? Desired behavior is genuinely ambiguous: an operator pausing expects the GPU to stop soon; every per-item check is machinery the checkpoint design deliberately avoids.

### 2. The `resuming` display signal

With the floor (design 5), a resuming row presents a frozen-but-monotone bar whose heartbeat keeps moving — observably live to a client that reads liveness, indistinguishable from a stuck bar to one that does not. The read model already carries `updated_at`, and `lease_heartbeat_at` is row state the read could expose; an explicit flag or phase-adjacent signal ("resuming…") would make the state legible without the client inferring it. Cost: additive column or response field, codegen, phone UI — and the phone/box pair ships together. Whether heartbeat-derived liveness in the existing read suffices, or the state deserves to be explicit on the wire, is a desired-behavior question the operator has not ruled on.

## Deliberately deferred (not open)

- **No reaper timer service.** Piggyback-on-poll stays, as does `lease_timeout_s = 1800`. Post-design-1, orphaning requires a hard kill (OOM, node loss) — the exact case the reaper is the designed backstop for. A timer service buys latency reduction on a rare event at the cost of a standing background process the no-timer design explicitly rejects.
- **No jump-table resume.** The markers are the jump table; an orchestrator-level stage jump duplicates that logic in a second place and creates a coherence problem between table and markers for zero behavioral gain. The replay-plus-skip design is retained; only its projection was wrong.
- **No server-derived display state.** `phase` stays worker-reported display state per the lifecycle law. Computing it from markers at read time changes the law and moves shard knowledge into the reader for no gain over the floor.
- **No phone-side workaround.** The app does not paper over server-side display churn; server truth is fixed server-side. The paired-version policy makes an app-side masking fix a coordinated release for a server bug.
- **No `lease_timeout_s` change.** The 30-minute floor exists because whole legitimate phases emit no progress; shortening it trades rare orphans for wrongful reaps of live workers.
- **k8s twin.** The gpu-orchestrator is compose-only by design; the queue-state change is tier-neutral and additive, so nothing k8s-side flows from these decisions.

## Consequences

- **reconstructor `main.py`** — delete `_on_sigterm`'s snapshot binding and `_preempt_and_exit` as a concurrent task; add the stop event, the loop-side exit sequence (drain → preempt from in-scope state → return), the no-claims-while-stopping gate, and the timeout fallback preempt. `WorkerState` loses its concurrency hazards; the eviction drain budget (55 s inside the orchestrator's 60 s stop timeout) is preserved.
- **`progress_publisher.py`** — the phase floor, suppression of below-floor writes including the numbers-clear, and the stage-facing floor-reset hook.
- **Stage modules** — each checkpointed stage's marker-validation miss calls the floor reset (one hook per stage; canonicalization, extraction, matching, verification, and the two training markers).
- **lease-server `queue_state.py`** — the `paused` count; OpenAPI spec and generated clients regenerate; the orchestrator's consumer picks up the field without predicate change.
- **Tests** — the incident's interleavings become acceptance scenarios: SIGTERM received while paused with a resume re-queue in flight (must not claim, must preempt nothing or the in-scope lease, must exit clean); SIGTERM mid-uninterruptible-stage with the drain budget expired (preempt fires from loop state before exit); below-floor writes suppressed end-to-end through a re-claim; marker-miss regression publishes honestly; queue-state bucket arithmetic including `paused`.
- **Doc folds at execution time** — the lease-server law gains the queue-state bucket change; the reconstructor lease-loop section gains the single-actor eviction and the exit invariant; the pause semantics in `workloads/AGENTS.md` gain the demand-inertness statement. This ADR and its plan are then expunged per protocol.
- **Acceptance from the incident** — a pause/resume cycle displays a monotone bar that never regresses and never loses its counter; a pause under eviction pressure re-claims within one poll interval of resume; no row remains `WORKING` with a dead holder longer than the drain budget plus one preempt.
