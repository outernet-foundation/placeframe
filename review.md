---
updated: 2026-12-05
---

# job-lifecycle-redux review — first pass

The operator's initial review of the branch (2026-12-05), recorded verbatim in substance, with the working session's responses. Rulings on items 5, 7, and 8 are pending; each reverses a recorded operator ruling and is the operator's to make or keep. Item 3 is ruled and landed (pass 2).

## 1. Does queue_state.py need its own file?

**Operator:** Does queue_state.py need its own file? What is that file for? I suspect it should be squashed into a different file, and that change squashed into 8ffb4e3b.

**Response:** The file is one GET endpoint (49 lines) whose whole content is a projection of lease state — three COUNT queries over `reconstructions.status` — importing `TERMINAL_STATUSES` from `leases.py`, so the coupling already points at its real home. It was created on dev (6a22de30) during the gpu-orchestrator stream; this branch only added the `paused` bucket to it (c794770c). Fold it into `leases.py`. Squash into 8ffb4e3b is right: PAUSED's exclusion from queue-state is lifecycle-ADR semantics (settled design 9 — "queue-state counts PAUSED in neither bucket"), so the third bucket belongs to the lifecycle rewrite's story, and 8ffb4e3b already rewrites the lease-server wholesale. One catch: c794770c also carries the `resuming` column and server write, which must not land in 8ffb4e3b — see item 5: if `resuming` is unwound, c794770c collapses to exactly the paused bucket and the fold becomes clean.

## 2. Does lease_client_types.py need its own file?

**Operator:** Same question for lease_client_types.py — can that be squashed into some other file? What is that file for?

**Response:** Don't squash it; it is a suppression boundary, and it is already duplicated. It exists because the generated client's `ApiException.status`/`.body` are unknown-typed, and reading them typed requires pyright-ignores — the shared conventions require such suppressions isolated in an auditable wrapper module, never spread through consumers. Squashing into `progress_publisher.py` would scatter the pragmas. Two real defects found:

- The api carries a second, identical copy (`workloads/api/src/lease_client_types.py`, consumed by `raise_transition_refusal` in `routers/reconstructions.py`) — the "boundary" is two copies, one per service.
- Neither copy carries the convention's `# noqa-wrapper:` header.

The architecturally correct fix is upstream: openapi-client-codegen is our own repo — emit typed status/body accessors on the generated `ApiException`, and both wrappers delete with zero suppressions anywhere. External-repo change plus regen, same flow as the boatyard change.

## 3. The localizer connection retry looks like a hack

**Operator:** The primary change in 562f33ce seems sketch. Whatever bug it solved, this fix seems like a hack. Opine.

**Response:** Symptom-level patch, and the real fix is one design decision away. The bug: `/localizer-address` is health-gated (non-null only when at least one healthy localizer exists) but returns the service DNS name, which Docker round-robins across all running replicas — including cold ones still loading models. The health gate guarantees a warm replica exists, then hands the caller a lottery ticket. The retry-on-fresh-client (`request_localizations` in `workloads/api/src/routers/localization.py:159`) is a probabilistic (N−1)/N patch at the consumer for a gap the router could close: the orchestrator already knows which replicas are healthy — return a specific healthy replica's address, round-robin among healthy ones, and both the retry and the residual failure probability vanish. The GPU ADR deferred "per-replica addressing" only in the context of map-sharded routing (a bigger feature); plain healthy-replica addressing does not need it. Verdict: a hack — honest and documented as v1-accepted, but the better move is to fix the router and shrink `request_localizations` back.

## 4. Expunge the stripper from f29bd49d

**Operator:** The strip_source.py and test_strip_source.py changes in f29bd49d should be expunged from this branch's history — they should never have been committed. What remains of f29bd49d should probably get squashed into other commits. Opine on which ones.

**Response:** Agree on expunging. `strip_source.py` is orchestration-process tooling for a finished initiative; nothing standing consumes it. It formally satisfied the no-ephemeral-artifacts rule (durable verb, tests) but in substance it is exactly the throwaway artifact that rule bars. Two things ride the expunge:

- `scripts/AGENTS.md` documents the verb with a garbled name — the row says `n` / `n.py` / `test_n.py`, matching no file (actual: `strip-source` / `strip_source.py`) — so the doc row is already wrong and must be deleted (or fixed) in a prose commit either way.
- The residue is not just comments: `keyframes.py`/`pairs.py` also drop the `— tracked in PLE-233` tag from the TID251 pragmas. That tag drop is the actual harm in the commit — it leaves the reconstructor's suppressions bare, non-conforming to the tracked-ticket law. The reconstructor AGENTS.md documents this state as fact, not as sanctioned.

Landing: squash the keyframes/pairs residue into d4b23468 (the stage-split commit — the branch's reconstructor-structure commit, least-bad attribution for pre-branch code), and restore the PLE-233 tags while doing it: keep the comments, revert the tag removal.

## 5. The resuming column smells of a design mistake

**Operator:** In 21_reconstructions.sql, it seems wrong that resuming is an entirely additional field. That field smells — a higher-level design mistake was made that required it. That the resuming status must exist as a separate field on a reconstruction row feels wrong.

**Response:** The smell is real, and it points at a specific deferred decision, not at the flag itself. The chain that forced the field:

1. Display state is the remembered worker-reported position, preserved across claims (the anti-flash law).
2. The resume replay has a long, deliberately invisible pre-phase window — the tar always re-downloads, prepare is not checkpointed, finished stages rehydrate silently.
3. The ruled UX says a client must distinguish "resuming" from "stuck," and phase+progress provably cannot — both read as a frozen bar with a live heartbeat.

Given 1+2, the signal can only travel on `ProgressUpdate`; given single-writer (worker-eviction design 11), only the worker can assert both its start and its end; hence a stored observation column. The field is the minimal consequence of recorded rulings, not an accident. Where the design mistake actually sits: the un-checkpointed pre-work window — shrink it and the flag's value collapses. The ADR explicitly deferred both shrink paths (no jump-table — "the markers are the jump table"; tar unconditional). And the column's janitor-free lifecycle — stored value allowed to be stale, masked at read — is a projection stored as state, which is the smell being sensed.

Practical: the capture-tool has not shipped the "Resuming…" rendering (nothing in its app code matches), so unwinding designs 10/12 now costs nothing client-side; after the paired release it would not. Unwind = drop the column, the `ProgressUpdate` field, the server write, the api read gate (`to_reconstruction_with_queue`'s mask), and the publisher's grant-time seeding. The cost: the frozen bar with no distinction during replay. Reverses recorded operator rulings (designs 10 and 12, 2026-12-05); now is the only cheap moment.

## 6. operator_intent.py is a weird name

**Operator:** operator_intent.py is a weird name for a file, and I am not clear on what that file is based on that name.

**Response:** It holds the row's pause/resume transitions; "operator intent" names the caller, not the content — it is ADR jargon carried into a filename. The lease-server is one small service whose entire job is one row's lifecycle; three router files with cross-imports (both `queue_state.py` and `operator_intent.py` import `TERMINAL_STATUSES` from `leases.py`) is structure for structure's sake — the agent doc already describes one law "enforced in `leases.py` and `operator_intent.py`". Recommendation: fold all three into `leases.py` (~440 lines = the whole lifecycle law, one router registered in `main.py`). Attribution: the operator-endpoints fold rides 86264609 (where the endpoints landed), not 8ffb4e3b.

## 7. Stage-declared display (60d6b454) — what happened, and the duplication

**Operator:** I don't understand 60d6b454 generally. It is unclear what that change is doing; I know it was addressing a concrete issue, but the way it addressed it smells like a design mistake. There seems to be some major duplicated pattern happening here that we need to deduplicate.

**Operator (follow-up):** Actually wait — I did not realize that what we had landed on with 60d6b454 was that the stages themselves are now setting the current stage using set_phase. How did that happen? I do not like that. But I guess it must have had to do with the way we handled resumption, which I admit I do not fully understand.

**Response:** Before this commit the sequencer flipped all seven labels — that was the stage-architecture ruling ("the orchestrator flips phase labels; stages set their denominators", landed in d4b23468). 60d6b454 moved each flip into the stage entry, after the stage's marker scan, with three branches: all-valid markers → silent rehydration, zero display writes; unmarked work → flip own phase + `set_total` at the durable offset; marker mismatch → flip + `set_total(0)` + recompute from zero. It happened via worker-eviction design 14, the operator ruling of 2026-12-05 after the plan review reopened the lock, superseding the earlier floor designs.

Why it is structurally load-bearing — the resumption guess is correct: on a resume the pipeline re-enters earlier stages that silently rehydrate; whoever flips the label must know whether the stage will compute or rehydrate, and only the stage's marker scan knows. The design space is exactly three: sequencer flips unconditionally (the flash returns); the publisher suppresses below-floor writes (publisher holds a hand-maintained model of stage ordering — rejected as the in-process twin of the wire mirror design 13 deleted); or the stage declares after its scan (landed). What was given up: the phase map visible in one function — design 14's acknowledged "largest diff." An untried fourth shape exists if stage-owned flips are unwanted: the stage returns a replay verdict from its scan and the sequencer declares — the phase→stage table then lives beside the call order (the sequencer is the pipeline, arguably the right home) — at the cost of two-phase stage entries.

The duplication is real: four shard stages (canonicalization, feature_extraction, matching, verification) repeat the same ~10-line preamble — scan → count → first-unmarked → mismatch-zero → silent-test → flip → `set_total(offset)` — plus a two-branch variant in each training stage. Dedup: a shared declaration helper in `shards.py` beside `scan_shard_markers`, taking `(publisher, phase, scan, total, initial)` and returning live-or-silent, collapses each preamble to one call. Stages keep their differing rehydration placement (canonicalization rehydrates before the silent return, matching inside it), so it is a partial dedup, but it removes the repeated branch logic.

## 8. The matcher kernel's two nullable callbacks (bbe5947c)

**Operator:** I think there is a major mistake in bbe5947c. First, I do not think should_stop should be nullable (nor should on_progress) — why are those nullable? And further, I think both of those callbacks can and probably should be collapsed into a single callback. Opine.

**Response:** Agree on both counts, and the shipped code already proves the point.

Nullability: both parameters are optional purely so the localizer's one call site stays untouched (`workloads/localizer/src/localize.py:150` — a single batch, no hooks). Retrofit cost, not design.

Collapse: the reconstructor's `should_stop` closure (matching.py:97) always returns False and cancels only by raising — the kernel's documented graceful path ("a truthy return stops matching at the batch boundary and returns the partial match indices") has zero production consumers; it exists only in a test. Production has already collapsed the two callbacks into "one per-batch hook that may raise." Merge them: a single `on_batch(completed: int) -> None`, called once per batch, exceptions propagate, contract documented. This preserves abort latency exactly (the boundary is the batch either way); design 15's cadence-coupling objection dissolves (the kernel calls the hook every batch unconditionally — throttling is the closure's business, not the kernel's); cancel-without-report is still expressible (check-then-report inside the closure); and the matching stage's wiring becomes a module-level `partial(on_batch, context.publisher)` — cleaner under the no-closures rule than the current nested def. Delete `should_stop` and the dead graceful-return path with it. Design 15 was the operator's ruling; the shipped evidence says it over-engineered the seam.

## Composition and next steps

- Landed 2026-12-05: item 4's expunge and the six obviously-correct changes. The `queue_state.py` fold rode 80a3fa41 (8ffb4e3b), the `operator_intent.py` fold rode d89a4ede (301536ac), the `# noqa-wrapper:` headers on both `lease_client_types.py` copies rode 536a6f18 (b30a8497) and ed233099 (86264609), the stage-preamble dedup (`scan_outcome` + `declare_live`) rode 986ef9bc (60d6b454), and the doc updates for the folded layout rode f21f8cf4 (fd68baf5). f29bd49d is expunged: the strip_source tooling is gone from history, and its keyframes/pairs comment residue landed in ef1767e1 (d4b23468) with the `— tracked in PLE-233` pragma tags restored.
- Landed 2026-12-05 (pass 2, review-2 item 1): item 3 — the orchestrator's `/localizer-address` answers a specific healthy replica's address, rotating among healthy instances (folded into the gpu-orchestrator rewrite commit, `359d5906`); the api's connect-refused retry commit is dropped from history, so `localization.py` and its tests return to dev's shape; the ADR (designs 8 and 10, the deferred list), the plan (phase 5), and the agent docs are amended to the healthy-replica ruling.
- Items 5, 8, and item 7's fourth shape (sequencer-declared display) remain ruling-pending; each reverses a recorded operator ruling (worker-eviction designs 10/12, 15, and the untried fourth shape of 14) and is the operator's to make or keep. Per spec-first, the ADRs at the tip are amended to record the new rulings before any code changes.
- Items 1 and 5 compose: the paused bucket already folded into 8ffb4e3b with the queue-state fold, so unwinding `resuming` would leave c794770c ("Add the resuming display to the lease-server wire") empty and droppable.
- The reshape was standard landing discipline: a rebase of the branch onto dev, pointer moves recoverable through the reflog plus the backup branch; the push is the operator's.
