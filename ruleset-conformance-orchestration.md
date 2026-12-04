---
updated: 2026-12-03
---

# Plan orchestration strategy

Execution protocol for `ruleset-conformance-plan.md` (the plan) on branch `job-lifecycle`. The operator points a fresh session at this file and says go; that session is the orchestrator. The orchestrator never executes a phase itself and never touches workload code — its only commit kind is a prose commit amending the plan or this file. All phase, writer, and audit work is done by spawned subagents.

## Style guides

Canonical for this orchestration: `/workspace/code.md` and `/workspace/comments-v2.md` (shape and comments — they supersede the agent-style-guides code-quality and commenting guides). AGENTS-SHARED governs suppressions, commit discipline, and doc tiers. `/workspace/agent-style-guides/rebase-style-guide.md` governs landing shape. Where the plan, any agent doc, or the superseded guides conflict with these, these win.

## Role split

- **Orchestrator** (the session running this file): spawns the agents for each phase in sequence, measures each session, enforces the sizing rule, amends the plan on sizing failure, reports, and yields at the end or on a stop condition.
- **Phase agent** (subagent, `general`, fresh context): executes exactly one phase per the plan's Session mechanics — backup branch, edit-stop rebase at the phase's fold commits, conform the stops, apply the ruled class rewrites, run the phase's Verification block, update the plan status, and return a summary listing every error and its resolution.
- **Writer agents** (Tier A, `general`, fresh context each): rewrite one module's comment layer per the plan's stripped-file protocol. They receive only stripped copies plus prose, never the repo originals, and emit complete rewritten files. The strip-check gate is their fold condition: identical stripped forms, or stop and report.
- **Comments audit agents** (Tier A, `general`, fresh context each): judge one landed module's comments per comments-v2's audit procedure — extract the comments in order, restate the function from them alone, emit the restatement in the report. They may see the new comments; they do not rewrite them (a violation goes to the orchestrator, which respawns the writer).

## Audit scope

Phase agents fix what the rulesets flag on the lines each fold commit introduced, plus the ruled class rewrites and inlines (which fold whole). Excluded everywhere: `packages/generated/`, `stack/generated/`, lock files, all prose, all test style (mechanical breakage fixes only). A violation whose correct fix requires touching lines outside the phase's fixable surface is report-only: recorded in the yield, surfaced by the orchestrator in the final ledger, never fixed.

## Per-phase procedure

1. Read the plan's Status table; take the first phase whose status is not `done`. Never run two phases concurrently, never reorder, never re-run a done phase.
2. Require a clean tree at `/workspace/placeframe` on `job-lifecycle`. Dirty tree ⇒ stop and report.
3. Spawn one phase agent: the repo root and branch, the plan path, the phase number, the instruction to follow the plan's Session mechanics and conformance mechanics for that one phase, and the error-and-resolution yield requirement.
4. For Tier A phases, the phase agent itself spawns the writer agents per the plan's stripped-file protocol at each edit stop (materialized from the stop's tree), gates them with `strip-source check`, and after the rebase spawns the comments audit agents. The orchestrator measures every agent session alike.
5. Measure per the queries below. Apply the sizing rule before the next phase starts.
6. Report one line: phase, outcome, audits (fixed N / clean / skipped), cumulative tokens across the phase's sessions, peak context (max across them), cost.
7. Repeat until all phases are `done`, then yield with the phase-8 handoff summary, the full per-phase ledger, every report-only finding, and every error with its resolution.

## Measurement

Database `~/.local/share/opencode/opencode.db`, one set per session (phase, writer, and audit alike):

- Cumulative tokens and cost (work/cost figure):
  `SELECT tokens_input, tokens_output, tokens_reasoning, tokens_cache_read, tokens_cache_write, cost FROM session WHERE id = '<ses>';`
- Peak context (sizing figure — the model's working memory at its worst turn):
  `SELECT MAX(json_extract(data,'$.tokens.input') + json_extract(data,'$.tokens.cache.read')) FROM message WHERE session_id = '<ses>';`
- Compaction check (any role beyond `user`/`assistant` means the session compacted):
  `SELECT DISTINCT json_extract(data,'$.role') FROM message WHERE session_id = '<ses>';`

## Sizing rule

A session is mis-sized if peak context exceeds **200,000 tokens**, or if it shows compaction artifacts (compaction resets peak context and masks the first signal). Rationale: the routing model is `glm-5.2` (1M window, 128K output); 200K is the previous-generation window of the family — a phase that fits there lives inside the proven quality envelope, and beyond it leans on long-context training, which is precisely when a phase is too big for one fresh context. The threshold applies to writer and audit sessions identically: a blown writer means the module is too big for one stripped context, which is the same signal and routes to the same split path. Cumulative tokens carry no threshold; report only. The threshold is not re-deliberated during execution.

## On a sizing failure

1. **Discard.** `git reset --hard <pre-phase SHA> && git clean -fd` at the repo root (plain clean, never `-x` — gitignored files like `boatyard.values.yaml` must survive). This is the operator-approved exception to the no-history-rewrite rule; it applies to this branch only.
2. **Amend the plan.** Split the oversized phase into lettered sub-phases (6a, 6b, …), redistributing the steps or the module list; each sub-phase gets its own Verification block and status row; downstream phases are not renumbered. Committed as its own prose commit.
3. **Retry.** One fresh subagent per sub-phase, sequential, same mechanics and measurement.
4. **Recursion and floor.** A sub-phase that still fails sizing is split again. A phase that is one coherent step and cannot meaningfully be split stops and surfaces to the operator.

## Stop conditions — surface to the operator, no retry, no split

- Tree dirty at phase entry.
- The phase agent invokes the plan's ambiguity rule (Session mechanics 6).
- A strip-check failure a writer cannot resolve without touching code.
- A Verification block the phase agent cannot get green.
- Any subagent, phase, writer, or audit, errors out without completing.
- Any phase still cannot fit after splitting.

Report-only findings are not a stop condition: record them and surface them in the final yield.

## Reporting

Per phase: `Phase N — done | reset (sized wrong) | stopped (reason)` with audit outcomes (fixed N / clean / skipped), cumulative tokens (phase plus its agents), peak context, and cost. Final yield: the phase-8 handoff summary, the per-phase ledger, every report-only finding, and every error encountered with its resolution.
