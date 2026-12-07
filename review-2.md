---
updated: 2026-12-05
---

# job-lifecycle-redux review — pass 2 (pending rulings)

Entry point for a fresh session working through the operator's remaining review items. Pass 1 (see `review.md`) landed the six obviously-correct changes via the history reshape; this file carries everything still open, with full context. The operator rules each item in conversation; the session then executes per the mechanics below.

## Branch state and mechanics

- Repo root `/workspace/placeframe`, branch `job-lifecycle-redux`. Clean tree expected. The branch has been reshaped ahead of `origin/job-lifecycle-redux` (still at the pre-review tip) — **never push**; the operator force-pushes. `backup-pre-review-reshape-2` and `golden-reference` preserve the pre-reshape state.
- Pass 1's landed changes (context for everything below): `queue_state.py` and `operator_intent.py` folded into `workloads/lease-server/src/lease_server/routers/leases.py` (one file = the lifecycle law, three Router objects preserved); `# noqa-wrapper:` headers on both `lease_client_types.py` copies; the stage-declaration preamble deduplicated into `scan_outcome` (shards.py) + `declare_live` (progress_publisher.py); strip_source expunged; PLE-233 tags restored on keyframes.py/pairs.py. Wire-neutral, proven by tree-hash and patch-id equality.
- Read before working: `review.md` (pass 1 record), `workloads/AGENTS.md`, `workloads/lease-server/AGENTS.md`, `workloads/reconstructor/AGENTS.md`, `workloads/gpu-orchestrator/AGENTS.md`, and for items that reverse rulings, the ADR named in the item.
- **Spec-first for every ruling reversal**: items 1, 3, 4, and 5 reverse recorded operator rulings in ADRs that live at the repo root. Amend the ADR to record the new ruling first (prose commit), then change code. Prose and code never share a commit; codegen commits are standalone with canonical messages (`Run generate-datamodels` / `Run generate-clients` / `Run generate-score`); commit as you go; never push.
- Environment: `PATH="$HOME/.local/bin:$PATH" uv run ...` (the pinned uv is shadowed); sync with `uv sync --all-packages --extra cuda` before Python work; verify with `uv run ruff check .`, `uv run ruff format --check .`, `uv run basedpyright`, scoped `uv run pytest` while iterating; run `uv run --locked scripts/preflight.py` before claiming CI-clean (needs the docker database battery; timeout 600000).

## Item 1 — Fix the router address instead of retrying refused connections

**Operator (pass 1):** "The primary change in 562f33ce seems sketch. Whatever bug it solved, this fix seems like a hack."

**What exists:** `workloads/api/src/routers/localization.py` — `request_localizations` (~line 159) retries a refused localizer connection once on a fresh `ApiClient`, then answers 503 + `Retry-After` (commit "Retry refused localizer connections once before the 503").

**Why it exists:** `/localizer-address` on the gpu-orchestrator is health-gated — non-null only when at least one localizer instance reads `healthy` from Docker's healthcheck — but it returns the *service DNS name*, and Docker's embedded DNS round-robins across all *running* replicas, including cold ones still loading models (models load at import before uvicorn accepts). So the health gate guarantees a warm replica exists, then hands the caller a round-robin lottery ticket; the retry is a probabilistic (N−1)/N patch at the consumer.

**The fix under this ruling:** `localizer_address()` in `workloads/gpu-orchestrator/src/gpu_orchestrator/orchestrator.py` returns the address of one *specific* healthy replica, round-robin among healthy instances (it already lists instances via `instances_by_service` and reads `State.Health`). The API resolves the address per request, so per-request round-robin through the orchestrator preserves load spreading; no map-sharded routing is needed. Then delete the retry from `request_localizations` and update both services' tests. The GPU ADR (`gpu-orchestration-generalization.md`, settled design 8) deferred "per-replica addressing" only in the context of map-sharded routing; this ruling records that plain healthy-replica addressing is in scope. Amend that ADR plus `workloads/gpu-orchestrator/AGENTS.md` and the localization paragraphs of `workloads/AGENTS.md` first.

**Ruling (2026-12-05):** fix the router and delete the retry — the pure drop. The residual refused connection (a replica stopping between the health read and the call) stays the caller's unhandled 5xx; no `ConnectError` mapping was added. The rotation cursor races benignly under concurrent requests (two requests may pick the same replica); no lock. Landed: the orchestrator change and its tests folded into the gpu-orchestrator rewrite commit, the api retry commit dropped from history (`localization.py` and its tests return to dev's shape), and the ADR/plan/agent-doc amendments folded into the ADR and doc commits.

## Item 2 — Delete the ApiException suppression wrappers at the generator

**Operator (pass 1):** "Same question for lease_client_types.py — can that be squashed into some other file? What is that file for?"

**What exists:** two 13-line copies of `lease_client_types.py` (reconstructor: `workloads/reconstructor/src/reconstructor/lease_client_types.py`; api: `workloads/api/src/lease_client_types.py`), each with a `# noqa-wrapper:` header, exposing `api_exception_status` / `api_exception_body` over the generated client's `ApiException` — whose `status`/`body` fields are unknown-typed, so reading them typed requires pyright ignores that the shared conventions isolate in wrapper modules. Consumers: the reconstructor's `progress_publisher._handle_flush_result` (refusal routing) and the api's `raise_transition_refusal` (`workloads/api/src/routers/reconstructions.py`).

**The fix under this ruling:** make [`openapi-client-codegen`](https://github.com/outernet-foundation/openapi-client-codegen) — our own generator, an external repo — emit typed `status: int | None` / `body: str | None` on `ApiException` (or typed accessor methods) in every generated client. Then both wrappers delete, both consumers read the generated fields directly, and the suppression disappears from the repo entirely. Flow: branch at the `/workspace/openapi-client-codegen` bind mount, commit locally, hand branch + SHA to the operator to push and release, then bump the floor here, relock, regen (`Run generate-clients`), and land the consumer edits. This is the architecturally correct fix for the duplication; keeping the wrappers is the status quo.

**Ruling needed:** go or no-go on the external-repo change.

## Item 3 — Unwind (or keep) the `resuming` display field

**Operator (pass 1):** "In 21_reconstructions.sql, it seems wrong that resuming is an entirely additional field. That field smells — a higher-level design mistake was made that required it."

**What exists:** the `resuming boolean` column on `reconstructions` (`database/21_reconstructions.sql`), the `ProgressUpdate.resuming` field and its write in the lease-server's `leases.py`, the api's read gate in `to_reconstruction_with_queue` (`workloads/api/src/routers/reconstructions.py` — true only on WORKING rows), and the worker half: the publisher's `resuming` state, seeded at grant from the remembered phase, one immediate flush at construction, cleared by the first live `set_phase`/`set_total` (`workloads/reconstructor/src/reconstructor/progress_publisher.py`, `main.py`).

**Why it exists (the chain of rulings):** (1) display state is the remembered worker-reported position, preserved across every non-terminal transition (the anti-flash law); (2) the resume replay has a long, deliberately invisible pre-phase window — the capture tar always re-downloads, prepare is not checkpointed, finished stages rehydrate silently; (3) the ruled UX says a client must distinguish "resuming" from "stuck," and phase+progress provably cannot (both read as a frozen bar with a live heartbeat). Given (1)+(2) the signal can only travel on `ProgressUpdate`; given the single-writer law (worker-eviction design 11) only the worker can assert both its start and its end — hence a stored worker observation. The pass-1 analysis located the actual design smell upstream: the un-checkpointed pre-work window (both shrink paths — jump-table resume and prepare checkpointing — were explicitly deferred: "the markers are the jump table"), with the flag as its compensating control; and the column's janitor-free lifecycle (stored value allowed stale, masked at read) is a projection stored as state.

**Unwind, if ruled:** drop the column, the `ProgressUpdate` field, the server write, the api read gate, and the publisher's seeding/grant-time flush, plus their tests. On the branch, "Add the resuming display to the lease-server wire" (19e9c093) and "Carry the resuming signal from grant to first live publish" (4860f294) dissolve; the regen commits shrink accordingly. The accepted cost: the client cannot distinguish a resuming row from a stuck one during the replay window. **Timing:** the capture-tool app has NOT shipped the "Resuming…" rendering (nothing in its code matches), so unwinding now costs nothing client-side; after the paired release it becomes a coordinated release. Reverses worker-eviction designs 10/12 — amend `worker-eviction-and-resume-continuity.md` first, then `workloads/lease-server/AGENTS.md` and `workloads/reconstructor/AGENTS.md`.

**Ruling needed:** unwind now, or keep the field.

## Item 4 — Stage-owned phase declarations (design 14), keep or replace

**Operator (pass 1):** "I did not realize that what we had landed on with 60d6b454 was that the stages themselves are now setting the current stage using set_phase. I do not like that. But I guess it must have had to do with the way we handled resumption."

**What exists:** each checkpointed stage entry declares its own display after its marker scan (`set_phase` from the stage, never from the sequencer — commit "Declare the phase from each stage's marker scan", now 986ef9bc, with the pass-1 `scan_outcome`/`declare_live` helpers). `run_reconstruction.py` is sequencing-only and holds no phase knowledge. The three post-scan branches: all-valid markers → silent rehydration (no display writes); unmarked work → flip own phase + `set_total` at the durable offset; marker mismatch → flip + `set_total(0)` + recompute from zero.

**Why it is load-bearing:** on a resume the pipeline re-enters earlier stages that silently rehydrate; whoever flips the label must know whether the stage will compute or rehydrate, and only the stage's marker scan knows. The design space is exactly three: the sequencer flips unconditionally (the resume flash returns); the publisher suppresses below-floor writes (the publisher then holds a hand-maintained model of stage ordering — rejected as the in-process twin of the wire mirror design 13 deleted); or the stage declares after its scan (landed, via worker-eviction design 14, the operator ruling of 2026-12-05). What the landed shape gave up: the phase map visible in one function. The dedup of the repeated preamble is already done (pass 1); the remaining complaint is ownership, not duplication.

**The untried fourth shape, if ruled:** the stage returns a replay verdict from its scan and the *sequencer* declares — the phase→stage table lives beside the call order (the sequencer is the pipeline), restoring the one-function phase map. Cost: two-phase stage entries (a scan/verdict step the sequencer calls before each stage, or verdict-returning entries), and the declaration machinery moves rather than shrinks. If ruled, rework the stage entries + sequencer; `scan_outcome` is the substrate either way. Amend `worker-eviction-and-resume-continuity.md` (design 14) and the phase-ownership paragraphs of `workloads/reconstructor/AGENTS.md` first.

**Ruling needed:** keep design 14, or take the fourth shape.

## Item 5 — Collapse the matcher kernel's two callbacks into one

**Operator (pass 1):** "I do not think should_stop should be nullable (nor should on_progress be nullable either), why are those nullable? And then further, I think both of those callbacks can and probably should be collapsed into a single callback."

**What exists:** `packages/python/core/src/placeframe_core/lightglue.py` — `lightglue_match` / `lightglue_match_tensors` take `should_stop: Callable[[], bool] | None = None` and `on_progress: Callable[[int], None] | None = None`; the batch loop calls `should_stop` at the batch top (truthy → return the partial match indices) and `on_progress` at the batch bottom. `model_wrappers.py` mirrors both parameters. Consumers: the reconstructor's `matching.py` passes both — its `should_stop` closure (~line 97) *always returns False* and cancels only by raising `LeaseLostError` through `raise_if_cancelled`; the localizer's `localize.py` (~line 150) passes neither (single batch, no hooks). Landed by "Cancel reconstruction work per item on pause" (now 7d5c2b91), per worker-eviction design 15.

**The shipped evidence for the collapse:** the graceful truthy-return path has zero production consumers (only the kernel test in `workloads/reconstructor/tests/test_matching.py` exercises it); production has already collapsed the two callbacks into "one per-batch hook that may raise."

**The fix under this ruling:** a single required `on_batch(completed: int) -> None`, called once per batch, exceptions propagate, contract documented at the seam. Abort latency is unchanged (the boundary is the batch either way); the localizer passes a no-op; the matching stage passes a module-level `partial` over a two-argument function (check cancellation, then report) — cleaner under the no-closures rule than the current nested def. Delete `should_stop` and the dead graceful-return path (plus its test arms). Design 15's recorded objections (cadence coupling, cancel-without-report, undocumented exception tolerance) all dissolve under a merged hook with a documented raise contract. Amend `worker-eviction-and-resume-continuity.md` (design 15) and the publisher/matching paragraphs of `workloads/reconstructor/AGENTS.md` first.

**Ruling needed:** collapse to one required callback, or keep design 15.

## Item 6 — Tag the remaining bare TID251 pragmas

**Operator context (pass 1 residue):** the repo bans `numpy.typing.NDArray` (TID251, `ruff.toml`); the shared suppression law requires each `# noqa` either inside a `noqa-wrapper` module or tagged with an open ticket id. Pass 1 restored the `— tracked in PLE-233` tag on `keyframes.py` and `pairs.py` only (f29bd49d's regression).

**What remains bare:** `prepare.py`, `rig.py`, `opq_training.py`, `feature_extraction.py` (including an inline statement-level pragma), `matching.py`, `verification.py`, `sfm.py` — all in `workloads/reconstructor/src/reconstructor/`. The sibling packages (`placeframe_core`, `neural-networks`, the localizer) carry the tag in place.

**The fix under this ruling:** add `— tracked in PLE-233` to each bare pragma (verify PLE-233 is open — the siblings carry it, so the ticket exists), landing as fixups toward each pragma's introducing commit per the pass-1 reshape discipline, and update the TID251 paragraph in `workloads/reconstructor/AGENTS.md` (it currently enumerates the bare set). Small, mechanical, no behavior.

**Ruling needed:** yes or no on the conformance pass.
