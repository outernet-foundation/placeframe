---
updated: 2026-12-08
---

# ADR: Docs site, README rewrite, and generated config reference for Placeframe 2.0

## Status and session protocol

Locked 2026-12-08. Framing and question-resolution happened in one session with the operator, 2026-12-07 through 2026-12-08. Every question that survived framing was ruled on and folded in; the rulings are recorded under the decisions they amended. No open questions remain. Amended 2026-12-08 by operator ruling after lock: delivery is staged-then-landed (§9) and prune interplay is resequenced (§10) — the prose work starts immediately, parallel to the prune, because the pruned prose is already immutable in git history. The lock otherwise holds.

This ADR is transient. It lives at the repo root while its plan runs and is expunged from branch history before merge, together with the plan. Hardened outcomes fold into the co-located `AGENTS.md` files at execution time.

Research inputs — authoritative evidence cited by the decisions below. They live in the pulsar workspace root (`/workspace/`), persist across sessions, and are never committed to the repo:

- `/workspace/readme-guidance.md` — README best practices
- `/workspace/docs-guidance-structure.md` — docs information architecture
- `/workspace/docs-guidance-mkdocs.md` — MkDocs/Material tooling and implementation recipe
- `/workspace/docs-guidance-exemplars.md` — thirteen project teardowns
- `/workspace/competitor-comparison.md` — competitor fact sheets and draft comparison table

## Problem

Placeframe is preparing a 2.0 release. The current README carries a mission statement that duplicates messaging the Outernet Foundation website now owns, and it is far thinner than an evaluator needs. The operational knowledge that would fill the gap (deployment shapes, configuration knobs, GPU orchestration, client integration) lives only in `AGENTS.md` files — the agent tier — and an aggressive prose prune of those files is deleting exactly the operator-audience material (rationale, architecture narrative, recipes) because it fails the "expensive to rederive" bar for agents. Nothing user-facing replaces it.

The repo therefore needs a fourth documentation tier for humans, a rendered site for it, a rewritten README, and a config reference that cannot drift.

## Settled design

### 1. Four-tier documentation architecture

**Decision:** README is the landing page (what is this, can I trust it, how do I try it). `docs/` is user-facing product documentation for operators and integrators (how to deploy, configure, integrate, operate; why the system is shaped as it is). `AGENTS.md` files stay agent-facing facts. `design/` stays pre-implementation. `docs/` is organized by reader job, never by code topology. Single-home-per-fact applies across all tiers: a fact lives once, in the tier whose audience owns it, cross-referenced elsewhere.

Rationale: the audiences differ (evaluator, operator, integrator, agent, contributor) and each tier's organization follows its audience. Humans arrive at docs by job, not by path. `docs/*.md` files are not `AGENTS.md`, so they never auto-inject into agent context — docs growth does not tax agent sessions, which makes this tier complementary to the prune rather than in tension with it. Evidence: `docs-guidance-structure.md` (job-organized nav validation, Traefik precedent), `docs-guidance-exemplars.md` (NetBox as the peer with the identical audience stack).

### 2. Renderer: MkDocs + Material, pinned, with a scheduled successor rehearsal

**Decision:** MkDocs `1.6.1` and Material `9.8.x`, pinned exactly, minimal plugin surface (bundled search only), no `mkdocs-gen-files`, no hooks. All pages use GitHub-alert callout syntax (`> [!NOTE]`) via `markdown-callouts` (≥0.4.0, the `github-callouts` extension, plus one CSS rule for `IMPORTANT`). Before 2027-05-05, run a side-by-side Zensical validation build and record the result. Escape hatches if Material rots: Zensical (same team, reads `mkdocs.yml`), ProperDocs, MkDocs NG.

Rationale: all components are FOSS (MkDocs BSD, Material MIT, Zensical MIT). Material's maintenance window ends 2027-05-05 and MkDocs core is unmaintained, but the failure mode is benign: a pinned static-site build tool keeps producing the same HTML, the authored content is portable markdown, and the successor is config-compatible. The single-maintainer governance risk is accepted as "capture risk low, exit cost low" (~84k dependent repos; static HTML outlives the tool). Evidence: `docs-guidance-mkdocs.md` §governance, §risk register.

### 3. Hosting: GitHub Pages, artifact-based deploy, zero external requests

**Decision:** Site URL `https://outernet-foundation.github.io/placeframe/`. Deploy via a GitHub Actions workflow using `upload-pages-artifact` + `deploy-pages` (Pages source set to "GitHub Actions"), triggered on push to the release branch plus `workflow_dispatch`. No custom domain. No analytics. Built-in search. `font: false` (or the privacy plugin) so the rendered site makes zero external requests.

Rationale: the artifact-based shape is what Material's own workflow uses and avoids `gh-pages` branch drift. No analytics is on-brand for a data-sovereignty product. Evidence: `docs-guidance-mkdocs.md` §deploy, §search/analytics.

### 4. Site structure: job-organized sections, generated reference, evergreen

**Decision:** The page tree:

```
docs/
  index.md                     audience router; includes a blocked route (direct troubleshooting link)
  Deployment/
    index.md
    getting-started.md         continuation of the README quick start — values, bundles, first up, verification
    deployment-shapes.md       tunneled+auth / tunneled+anonymous / air-gap LAN; k8s tier
    configuration.md           GENERATED (see decision 5); banner marks it generated
  Integration/
    index.md
    client-auth.md             /server-info discovery, OIDC flow, anonymous handler
    unity.md                   Unity SDK lifecycle, GeoPose, platform support
    python-client.md           per-SDK pages
    typescript-client.md
    csharp-client.md
  Operations/
    index.md
    monitoring.md              Loki/Grafana, where each service logs, phone/box drain
    troubleshooting.md         runbook recipes (log queries, object-store inspection, job auditing)
    backup-and-data-lifecycle.md
    security.md                operator-facing security posture
    faq-known-limitations.md
  Concepts/
    index.md
    architecture.md            service inventory, data flow, lease/worker-pull model
    reconstruction.md          the pipeline story (OPQ/PQ, priors, keyframing)
  migration-2.0.md
```

Section index pages via `navigation.indexes`. The former "gpu-orchestration page" is split three ways: knob reference into the generated configuration page; the runtime policy API (`GET /state`, `PATCH /policy`, `gpu-policy` CLI) into the Operations and client pages with the Scalar pointer; orchestration explanation into `architecture.md`. No versioned docs: evergreen pages plus the migration page plus inline "2.0+" markers. mike is deferred; the fork trigger for adopting it is a still-supported release line whose instructions diverge.

Rationale: matches the peer consensus structure with Placeframe's page inventory; the gpu-orchestration split is required by single-home-per-fact. Evidence: `docs-guidance-structure.md` §evaluation of the proposed structure, `docs-guidance-exemplars.md` synthesis.

### 5. Config reference: annotate in code, generate deterministically

**Decision:** The configuration reference page is a committed generated artifact, produced by a new `generate-docs` verb in `scripts`, from two annotated sources:

- **Service env vars**: every pydantic-settings class under `images/*/src` gains `Field(description="...")` with literal strings. The verb extracts fields by source-parsing (literal keyword arguments; no imports — services hold separate venvs). A settings field without a description fails the verb.
- **Deployment values**: `boatyard.values.sample.yml` gains a structured annotation line above each key: `# @docs: <required|optional> | <type> | <default or -> | <description>`, parsed by a line-based parser (no YAML dependency). Existing freeform comments stay.

A completeness gate cross-references both ways: every `${VAR}` interpolation in `deploy/score/*.yaml` must map to an annotated key, and every annotated key must be referenced (or carry an explicit ignore marker). The verb regenerates `docs/configuration.md`; a staleness check runs in `scripts/preflight.py` (regenerate and require a no-op diff). Regenerated output lands in its own commit with the canonical message `Run generate-docs`.

Rationale: deterministic operations belong in scripts, not LLM-maintained prose (the org's meta constraint). The pydantic-settings classes already own type/default/floors and validate at boot, so their table is a projection of real behavior. The values sample is the only in-repo enumeration of the deployment surface; annotating it keeps single-home. The gate's limit is named: it checks membership, not semantics — values semantics are boatyard's to validate. Evidence: `readme-guidance.md` (generated-config-reference finding), `docs-guidance-mkdocs.md` §generated references.

### 6. Version-reference policy

**Decision:** Version numbers appear in exactly two places: the dynamic release badge and the migration page (anchored to version lines, e.g. "1.x → 2.0"). Everywhere else: maturity prose and compatibility *policy* prose. Release notes live in GitHub Releases — linked, never duplicated into docs. The OpenAPI `info.version` string (currently `0.1.0` at `images/api/src/main.py`) belongs to the release work, outside this effort.

Rationale: hardcoded version references rot on the first patch release; the release badge is self-updating; compatibility is expressed by pins and paired releases, so the policy sentence ("clients pin exact versions; phone/box ship as matched pairs") is permanently true. Evidence: `readme-guidance.md`, `docs-guidance-structure.md` §versioning.

### 7. README rewrite

**Decision:** Structure: title, positioning line, 2–4 sentence why with foundation link, badge row (3–6 badges: CI, release, Apache-2.0, npm, PyPI — each linked to its evidence), status/maturity line, quick start, 4–8 hero feature bullets, comprehensive capability table (`Area | What it gives you | Docs`), competitor comparison table, one honest breadth-vs-sovereignty prose line, Scalar pointer, client registry table, Unity package tables, capture-tool pointer, acknowledgements (retained), license. The mission-statement prose is deleted. The competitor table comes from `/workspace/competitor-comparison.md`: recommended columns Placeframe / Immersal / MultiSet / Niantic / Google / Apple (Snap cut, or Meta's Shared Spatial Anchors swapped in — operator trims at review); Azure Spatial Anchors is a footnote, not a column; every cell is a linked fact; cells marked unverified in the report are re-verified or removed before landing. No claim of being "the only open-source VPS" (OpenVPS exists). No image embeds until image assets exist (the strict build fails on missing files). No hardcoded current-version numbers.

Rationale: the README is the landing page, not the manual; the table is the argument and runs on categorical axes (deployment model, sovereignty, licensing) rather than feature-count. Evidence: `readme-guidance.md` throughout, `competitor-comparison.md` fact sheets and pre-publish checklist.

### 8. Scope fence

**Decision:** This effort touches the placeframe repo only. placeframe-capture-tool gets its purge (operator) and its docs pass in a later effort, reusing this machinery. The AGENTS-SHARED amendment that sanctions `docs/` org-wide is deferred until placeframe has proven the shape; in the interim, placeframe's root `AGENTS.md` carries repo-scoped docs-tier rules. The docs deploy workflow stays in-repo for now; extraction to a github-actions-toolkit reusable happens when capture-tool adopts.

### 9. Delivery protocol

**Decision:** Execution is staged, then landed. Part A drafts everything in a staging directory under the pulsar workspace root (`/workspace/placeframe-docs-staging`) — its own git repo whose history is scaffolding, never pushed, discarded at landing — running parallel to the AGENTS.md prune and never writing into the placeframe checkout. Part B lands after the prune has fully completed: the content moves into the repo as the real commit series, the repo-side machinery follows (toolchain pins, `generate-docs`, preflight gates, workflow validation), and the working branch (`docs-readme-2.0`, or the branch named in the kickoff prompt) carries the final series. The sandbox never pushes: the final yield hands the branch name and HEAD SHA to the operator. Operator checklist: push the branch, set the repo's Pages source to "GitHub Actions", merge, verify the site is live, expunge the ADR and plan from branch history before the merge lands, delete the staging directory once the landing is confirmed. Prose and code never share a commit. Regenerated artifacts use canonical codegen commit messages.

Rationale for the amendment: the original design serialized execution behind the prune's completion, but only repo writes actually gate on the prune. The pre-prune prose is immutable in git history, so content drafting could start immediately; the deferred cost is verification debt (repo-integrated gates cannot run from staging) and staleness risk (drafting against a repo that may still move), both retired mechanically at landing. A git worktree was considered and rejected: it would buy early repo-integrated verification, but the deferred gates are the cheapest phases to re-run, and staging keeps the two live sessions fully decoupled with no rebase mechanics.

### 10. Prune interplay

**Decision:** Content sourcing does not wait for the prune: the pre-prune files are immutable in git history, and the drafting phases read them immediately (read-only) while the prune runs. The pre-prune base is located by judgment — the commit preceding the contiguous series that mass-deletes AGENTS.md prose, identified by diff and blob-size inspection rather than commit subjects, which may be reworded or rebased — and confirmed mechanically by the diff itself. The prune diff is the primary content source for the Concepts and Operations pages and for the troubleshooting runbook. The reconciliation review runs at landing time against the *final* pruned files: every operator-audience fact that survives the prune and now has a docs home either moves to docs or is recorded as a deliberate exception; every deleted fact that no docs page picked up is rescued or recorded. Before any `AGENTS.md` file is edited, the prune session has fully landed (clean tree; no in-flight AGENTS.md modifications).

Rationale: the prune deletes rationale, architecture narrative, and recipes from the agent tier; docs/ is their new home. The commits preserve everything, so nothing is lost by sourcing from history.

## Deliberately deferred (not open)

- Screenshots and device captures (phone screens, point-cloud view, box photo) — operator tasks; docs pages ship without image embeds until assets exist.
- Logo/banner — net-new artifact, operator task.
- Custom domain for the docs site.
- mike versioned docs.
- The AGENTS-SHARED `docs/` amendment (after placeframe proves the shape).
- Everything in placeframe-capture-tool, including its docs site.
- Extraction of the docs workflow into a github-actions-toolkit reusable.
- Semantic validation of values beyond boatyard's own.
- 2.0 release mechanics: semver flips of the published packages, the OpenAPI `info.version` string, release notes.
- Shared `mkdocs.base.yml` via `INHERIT` across repos (adopted when capture-tool builds its site).

## Consequences

- Execution is writing-heavy; prose phases produce prose-only diffs, so plan-execution audits skip them by the scope rule, and mechanical gates (strict build, staleness, link check) carry the drift defense.
- The site depends on a toolchain with a known 2027 maintenance cliff; the Zensical rehearsal is scheduled, and the content is portable markdown regardless.
- The competitor table's unverified cells require a verification pass before the README lands.
- Staging carries two priced risks: verification debt (repo-integrated gates cannot run from the staging directory; the landing phases retire them) and staleness (content drafted against a pre-landing repo; a landing-time freshness check re-verifies every repo-facing claim).
- The operator retains: push, Pages enable, merge, expunge, screenshots, logo, custom domain, the capture-tool purge, and the AGENTS-SHARED amendment.
