---
updated: 2026-12-03
---

# Plan orchestration strategy

Execution protocol for `ruleset-conformance-plan.md` (the plan) on branch `job-lifecycle`. The operator points a fresh session at this file and says go; that session is the orchestrator. The orchestrator never executes a phase itself and never touches workload code — its only commit kind is a prose commit amending the plan or this file — but it spawns every agent itself: phase agents, writer agents, and audit agents, switching between them as the phase's mechanics require. No agent spawns another; each yields back to the orchestrator at its switch point.

## Style guides

Canonical for this orchestration: `/workspace/code.md` and `/workspace/comments-v2.md` (shape and comments — they supersede the agent-style-guides code-quality and commenting guides). AGENTS-SHARED governs suppressions, commit discipline, and doc tiers. `/workspace/agent-style-guides/rebase-style-guide.md` governs landing shape. Where the plan, any agent doc, or the superseded guides conflict with these, these win.

## Role split

- **Orchestrator** (the session running this file): spawns every agent — phase, writer, and audit — switching between kinds as the phase's mechanics require; runs the strip-check gate on writer output (command only — it never edits workload code); measures each session; enforces the sizing rule; amends the plan on sizing failure; reports; and yields at the end or on a stop condition.
- **Phase agents** (subagent, `general`, fresh context each): execute one phase's work at the tip per the plan's Session mechanics — the ruled class rewrites, shape and form conformance, mechanical test updates, and the AGENTS.md prose, each landing as a `git commit --fixup <target>` under the plan's attribution law. For Tier A phases they materialize the stripped copies from the tip tree and yield the module report (module list, fixup target per module, stripped-copy paths). They never rebase, amend, or push. Non-Tier A phases and phase 8 run to phase end in one session: the agent runs the phase's Verification block, flips the status to `done` with date and HEAD SHA, and commits the plan update. Phase 8's agent runs the single `--autosquash` rebase, resolving conflicts autonomously per the plan. Every phase session returns a summary listing every error and its resolution.
- **Writer agents** (Tier A, `general`, fresh context each, one module at a time): rewrite one module's comment layer per the plan's stripped-file protocol. They receive only stripped copies plus prose, never the repo originals, and emit complete rewritten files to `/tmp`. The strip-check gate is their fold condition: identical stripped forms, or stop and report.
- **Audit agents** (Tier A, `general`, fresh context each): land one module's gated writer output — copy the file over the repo original, `git commit --fixup <target>` — then judge the landed comments per comments-v2's audit procedure: extract the comments in order, restate the function from them alone, emit the restatement in the report. They may see the new comments; they do not write them (a violation goes to the orchestrator, which respawns the writer; the replacement output lands and is re-audited through a fresh audit session, which inherits any closing duty the violated session carried). A phase's closing audit session — the only module in phases 1 and 2, the final module in phases 6 and 7 — also runs the phase's Verification block, flips the status to `done` with date and HEAD SHA, and commits the plan update.

## Audit scope

Phase agents fix what the rulesets flag on the lines each fold target introduced, plus the ruled class rewrites (which fold whole). Excluded everywhere: `packages/generated/`, `stack/generated/`, lock files, all prose, all test style (mechanical breakage fixes only). A violation whose correct fix requires touching lines outside the phase's fixable surface is report-only: recorded in the yield, surfaced by the orchestrator in the final ledger, never fixed.

## Per-phase procedure

1. Read the plan's Status table; take the first phase whose status is not `done`. Never run two phases concurrently, never reorder, never re-run a done phase.
2. Require a clean tree at `/workspace/placeframe` on `job-lifecycle`. Dirty tree ⇒ stop and report.
3. Spawn the phase agent: the repo root and branch, the plan path, the phase number, the instruction to follow the plan's Session mechanics and Conformance mechanics for that one phase (fixup discipline, no rebase, no amend, no push), and the error-and-resolution yield requirement. Non-Tier A phases and phase 8 run to phase end in this one session.
4. On the module report: for each module in the report's order, one at a time — spawn the writer agent (stripped-copy path plus the plan's prose pointers only), gate its returned file with `strip-source check`, then spawn the audit agent to land it and judge the landed comments. A failed gate returns to its writer to fix; a strip-check failure the writer cannot resolve without touching code is the stop condition below. Phases 1 and 2 carry one module, so their single audit session also closes the phase; in phases 6 and 7 the final module's audit session closes.
5. On an audit violation: respawn that module's writer, gate its output, and spawn a fresh audit session to land and re-audit the module.
6. Measure every agent session alike per the queries below. Apply the sizing rule before the next phase starts.
7. Report one line: phase, outcome, audits (fixed N / clean / skipped), sessions by kind (phase / writer / audit), cumulative tokens across the phase's sessions, peak context (max across them), cost.
8. Repeat until all phases are `done`, then yield with the phase-9 handoff summary, the full per-phase ledger, every report-only finding, and every error with its resolution.

## Measurement

Database `~/.local/share/opencode/opencode.db`, one set per session (phase, writer, and audit alike):

- Cumulative tokens and cost (work/cost figure):
  `SELECT tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, tokens_cache_write, cost FROM session WHERE id = '<ses>';`
- Peak context (sizing figure — the model's working memory at its worst turn):
  `SELECT MAX(json_extract(data,'$.tokens.input') + json_extract(data,'$.tokens.cache.read')) FROM message WHERE session_id = '<ses>';`
- Compaction check (any role beyond `user`/`assistant` means the session compacted):
  `SELECT DISTINCT json_extract(data,'$.role') FROM message WHERE session_id = '<ses>';`

## Sizing rule

A session is mis-sized if peak context exceeds **300,000 tokens** (operator ruling, 2026-12-04: raised from 200,000 for the remainder of this orchestration session; the 200,000 original drove the phase-3 split, which stands), or if it shows compaction artifacts (compaction resets peak context and masks the first signal). Rationale: the routing model is `glm-5.2` (1M window, 128K output); the original 200K threshold was the previous-generation window of the family — a phase that fits there lives inside the proven quality envelope, and beyond it leans on long-context training, which is precisely when a phase is too big for one fresh context. The threshold applies to writer and audit sessions identically: a blown writer means the module is too big for one stripped context, which is the same signal and routes to the same split path. Cumulative tokens carry no threshold; report only. The threshold is not re-deliberated during execution.

## On a sizing failure

1. **Discard.** `git reset --hard <pre-phase SHA> && git clean -fd` at the repo root (plain clean, never `-x` — gitignored files like `boatyard.values.yaml` must survive). Under the fixup flow this discards only the phase's fixup commits — the base history never moved. This is the operator-approved exception to the no-history-rewrite rule; it applies to this branch only.
2. **Amend the plan.** Split the oversized phase into lettered sub-phases (6a, 6b, …), redistributing the steps or the module list; each sub-phase gets its own Verification block and status row; downstream phases are not renumbered. Committed as its own prose commit.
3. **Retry.** One fresh subagent per sub-phase, sequential, same mechanics and measurement.
4. **Recursion and floor.** A sub-phase that still fails sizing is split again. A phase that is one coherent step and cannot meaningfully be split stops and surfaces to the operator.

## Stop conditions — surface to the operator, no retry, no split

- Tree dirty at phase entry.
- The phase agent invokes the plan's ambiguity rule (Session mechanics 6).
- A strip-check failure a writer cannot resolve without touching code.
- A Verification block the closing session cannot get green.
- Any subagent — phase, writer, or audit — errors out without completing.
- Any phase still cannot fit after splitting.

Rebase conflicts during phase 8 are not a stop condition: the pre-rebase tip is the known-good end state, so the phase-8 agent resolves and continues, recording each conflict and its resolution in the yield. Report-only findings are not a stop condition: record them and surface them in the final yield.

## Reporting

Per phase: `Phase N — done | reset (sized wrong) | stopped (reason)` with audit outcomes (fixed N / clean / skipped), cumulative tokens (across the phase's sessions), peak context, and cost. Final yield: the phase-9 handoff summary, the per-phase ledger, every report-only finding, and every error encountered with its resolution.
