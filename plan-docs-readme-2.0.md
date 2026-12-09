# Plan: Docs site, README rewrite, and generated config reference for Placeframe 2.0

Execution plan for the locked ADR `adr-docs-readme-2.0.md`, which moves to the placeframe repo root at Part B entry together with this file. The ADR is the design authority; this plan is the sequencing authority. Run per `agent-style-guides/processes/plan-execution.md`: the operator points one fresh session at this plan; that session is the orchestrator; phases run as spawned phase agents, one phase per session, in order. Delivery is staged-then-landed per ADR §9 (amended by operator ruling 2026-12-08): Part A runs now, parallel to the AGENTS.md prune; Part B lands after the prune completes.

## Inputs

- ADR: `adr-docs-readme-2.0.md` (cited per phase below as ADR §N; at the repo root from Part B entry).
- Research reports (pulsar workspace root, persistent, never committed):
  - `/workspace/readme-guidance.md`
  - `/workspace/docs-guidance-structure.md`
  - `/workspace/docs-guidance-mkdocs.md`
  - `/workspace/docs-guidance-exemplars.md`
  - `/workspace/competitor-comparison.md`
- Repo read path: `/workspace/placeframe` — strictly read-only throughout Part A (the prune session is live in that checkout).
- Staging directory: `/workspace/placeframe-docs-staging` — created by phase A1, discarded after landing.

## Execution shape

- **Part A (A1–A6)** runs immediately, parallel to the AGENTS.md prune. All work happens in the staging directory — its own git repo whose history is scaffolding, never pushed, discarded at landing. Part A never writes into `/workspace/placeframe`; it reads the repo and its git history freely (`git -C /workspace/placeframe ...`). Verification is the standalone strict build via `uvx` plus link and fact checks; repo-integrated gates do not exist yet.
- **Part B (B1–B3)** runs after the AGENTS.md prune has fully landed. The staged content moves into the repo as the real commit series, the repo-side machinery lands (toolchain pins, `generate-docs`, preflight gates, workflow validation), and the closing phase runs reconciliation, the freshness check, the full battery, and the handoff.

Part A commits are staging-repo scaffolding only. The real commit series is constructed in Part B per each phase's commit spec.

## Part A entry conditions

- The AGENTS.md prune may still be running; nothing in Part A waits for it.
- `/workspace/placeframe` is readable and treated as strictly read-only.
- Identify the pre-prune base commit by judgment, not by grepping commit subjects — the prune is still running and its commits may be reworded or rebased. Walk `git -C /workspace/placeframe log` and the per-commit diffs, locate the contiguous series that mass-deletes AGENTS.md prose, and take the parent of that series' first commit. Confirm the choice mechanically, without relying on subjects: `git -C /workspace/placeframe diff <base> HEAD -- '**/AGENTS.md'` shows the mass deletion across most AGENTS.md files, and the base commit's own diff is not part of the deletion. Locate the base by content (blob sizes, diff shapes) so the choice survives a rebase. Record the base commit in the A1 yield.

## Part B entry conditions

- The AGENTS.md prune has fully landed: `git status` in the repo shows no modified `AGENTS.md` files.
- The working branch is the one named in the kickoff prompt (default `docs-readme-2.0`), created from the branch the prune landed on. The tree is clean on that branch. The ADR and this plan sit at the repo root, committed as prose.
- `uv` is installed (per root `AGENTS.md` sandbox notes if missing).
- The staging directory from Part A is intact with its final content.

## Status

| Phase | Status | Completed | SHA |
|---|---|---|---|
| A1 — Staging scaffold | done | 2026-12-08 | 3f467e3114b3e41a8dee62d7925ea9e309cd6aeb |
| A2 — Deployment content | done | 2026-12-08 | b6f7b834f960e55a53a6bba55646d0ab47ff5183 |
| A3 — Integration content | done | 2026-12-08 | cca7edbe99cf28b20cceff34fd65ab12eac22d58 |
| A4a — Operations: observability and runbook | done | 2026-12-08 | f4baa580cd9b11ef13a0728a190532266d54f8f1 |
| A4b — Operations: state and security | done | 2026-12-08 | 50540189e177a419e27ac339e3fcee9db47c592c |
| A4c — Operations: limits and index | done | 2026-12-08 | 000fb470b3ccc5d3c1c27d95839b029aab0ea102 |
| A5a — Concepts: architecture and reconstruction | done | 2026-12-08 | d23ca95a9357b184c16ce30ec192dc6cd2f7a067 |
| A5b — Migration, router, Concepts index | done | 2026-12-08 | c45979ec1d0990c2e4e1ca16c181a1f9757ae039 |
| A6 — README draft | done | 2026-12-08 | 7b1ba43d736d552541e501e9eebdbef545ed0d64 |
| B1 — Landing: move-in | done | 2026-12-08 | 675923837a8491b81ff1386596d683595d2b445a |
| B2a — Config annotations and pins | done | 2026-12-08 | 08df489e3d78ff0fe18aa93e14f2d4c28a09377a |
| B2b — The generate-docs verb | done | 2026-12-08 | 6aba62c355f1dc93b33407e7b0bc6f7c1f21a5d3 |
| B2c — Gates, workflow lint, landing shape | done | 2026-12-08 | 08df489e3d78ff0fe18aa93e14f2d4c28a09377a |
| B3 — Landing: reconciliation, AGENTS.md, handoff | done | 2026-12-08 | e7c856d28971bcd7153075c5cdafe8bc8a21d75e |

No coherence brackets: Part A keeps the strict build green by landing the stub tree first (A1) and filling pages in place; Part B lands full content before any gate exists to fail on it, then wires the gates (B2).

---

## Phase A1 — Staging scaffold

**Goal:** The staging repo exists with the full page tree as stubs, `mkdocs.yml`, the deploy workflow draft, and the strict build green under `uvx`.

**ADR citations:** §2 (renderer), §3 (hosting), §4 (structure).

**Steps:**

1. Read `/workspace/docs-guidance-mkdocs.md` implementation-recipe and risk-register sections; read `/workspace/docs-guidance-structure.md` page-template section.
2. Create `/workspace/placeframe-docs-staging`, `git init` it, and commit a `.gitignore` ignoring `site/`.
3. Resolve the exact toolchain pins: `mkdocs==1.6.1`, the latest `mkdocs-material` `9.8.x`, and a compatible `markdown-callouts` pin (≥0.4.0,<1). Record the pins in the A1 yield — B2 reuses them verbatim. Validate: `uvx --with mkdocs==1.6.1 --with mkdocs-material==<pin> --with markdown-callouts==<pin> mkdocs --version`.
4. Write `mkdocs.yml` at the staging root: `site_name`, `site_url: https://outernet-foundation.github.io/placeframe/`, `repo_url`, `edit_uri`, `use_directory_urls: true`, `strict: true`, `validation: {omitted_files: warn, absolute_links: relative_to_docs, unrecognized_links: warn, anchors: warn}`, theme Material with `navigation.indexes`, `font: false`, the `github-callouts` markdown extension, and the nav carrying the full ADR §4 tree. Copy the configuration shape from the mkdocs report's recipe section.
5. Write `docs/stylesheets/extra.css` carrying the one CSS rule mapping `IMPORTANT` alert types.
6. Create the full `docs/` tree from ADR §4 with every page as a stub: H1 title plus one line stating the page's job. Stubs keep the strict build and the nav green.
7. Draft `.github/workflows/docs.yml` inside the staging tree at the repo-relative path, for verbatim move-in: build then `upload-pages-artifact` + `deploy-pages`, triggered on push to the release branch and `workflow_dispatch`; plus a scheduled weekly external-link-check job (lychee action). Pin every action by full SHA, following the pinning pattern read from `/workspace/placeframe/.github/workflows/` (read-only).
8. Build: the `uvx` invocation from step 3, `mkdocs build --strict`, from the staging root.

**Verification:** the strict build exits 0; every stub page appears in the nav; the workflow YAML parses (a Python `yaml.safe_load` check is sufficient here — full workflow linting runs at B2 against the repo toolchain).

**Commits (staging repo):** code: `Scaffold the docs staging site` — mkdocs.yml, workflow draft, extra.css, .gitignore; prose: `Stub the docs page tree` — stub pages.

---

## Phase A2 — Deployment content

**Goal:** The Deployment section pages are fully written at operator register.

**ADR citations:** §4 (structure), §6 (version policy), §10 (prune interplay).

**Steps:**

1. Read `/workspace/docs-guidance-structure.md` page-template section (how-to template: title as task, linked prerequisites, numbered steps, verification, troubleshooting pointer, one next link).
2. Write `docs/Deployment/getting-started.md` — the README quick start's continuation: filling `boatyard.values.yaml` from the sample, bundle selection, first `uv run boatyard up` and `down`, verification (browsing the OpenAPI UI at the public URL), the test-user seeding path. Source: the current README at `/workspace/placeframe/README.md` (read-only), `boatyard.values.sample.yml`, root `AGENTS.md`.
3. Write `docs/Deployment/deployment-shapes.md` — the three supported combinations (tunneled with OIDC, tunneled anonymous, air-gap LAN anonymous), the rejected fourth combination and why, the k8s tier. Open with a "which shape are you?" routing table. Source: the pre-prune `images/AGENTS.md` authentication section — read from git history at the base commit via `git -C /workspace/placeframe show <base>:images/AGENTS.md` — plus `deploy/AGENTS.md` and current code, all read-only.
4. Write the section index `docs/Deployment/index.md` (what the section covers, page links).
5. Keep every version-reference rule from ADR §6 (no current-version numbers; maturity prose; policy prose).

**Verification:** the `uvx` strict build is green; every internal link resolves; every how-to page ends in a verifiable result the reader can observe; command names and flags verified against the scripts' source under `/workspace/placeframe` (read-only — do not execute repo verbs during Part A).

**Commits (staging repo):** prose: `Write the Deployment docs section`.

---

## Phase A3 — Integration content

**Goal:** The Integration section pages are fully written at integrator register.

**ADR citations:** §4, §6.

**Steps:**

1. Write `docs/Integration/client-auth.md` — server-side auth shapes from the client's view: `GET /server-info` discovery, the OIDC resource-owner flow the Unity auth package uses, the anonymous handler, when each applies. Source: the pre-prune `images/AGENTS.md` auth section (git history at the base), the auth package under `/workspace/placeframe/packages/unity/Placeframe/`, `images/api/src/settings.py` — all read-only.
2. Write `docs/Integration/unity.md` — scoped registries, package table, `VisualPositioningSystem` lifecycle (Initialize, SetLocalizationMaps, StartLocalizing), GeoPose and coordinate conversion, platform support (Android Mobile, Magic Leap 2, Android XR as roadmap). Source: `packages/unity/Placeframe/` current and pre-prune docs, the npm package tables from the current README.
3. Write `docs/Integration/python-client.md`, `typescript-client.md`, `csharp-client.md` — one page per typed client: install from its registry, a minimal working example against a running backend, the Scalar pointer for full API exploration, limits (generated code, regenerate path). Each page carries exactly one tested first-success example. Source: `packages/generated/` package layouts and metadata, read-only.
4. Write the section index.

**Verification:** the `uvx` strict build is green; code examples match generated-client signatures (verify property and method names against the actual generated code, not memory); no version numbers per ADR §6.

**Commits (staging repo):** prose: `Write the Integration docs section`.

---

## Phase A4a — Operations: observability and runbook

**Goal:** The observability and runbook pages are fully written at operator register.

**ADR citations:** §4, §10.

**Steps:**

1. Reconstruct the pruned debugging material from git history, read-only: `git -C /workspace/placeframe show <base>:images/AGENTS.md`. The pruned `images/AGENTS.md` debugging and observability sections are the primary sources for this sub-phase. Capture comprehensively — the landing-time reconciliation (B3) decides what survives where; Part A rescues everything with an operator audience.
2. Write `docs/Operations/monitoring.md` — the observability stack (Loki/Alloy/Grafana), where each service logs, the phone and box log-drain paths, useful query shapes. Source: pre-prune `images/AGENTS.md`, current `images/loki/alloy/grafana` configs.
3. Write `docs/Operations/troubleshooting.md` — the runbook recipes: Postgres access (the `placeframe_owner` user), S3 bucket inspection, the reconstruction audit procedure, queue-a-rerun, reading gpu-orchestrator actuation logs. Source: the pruned debugging recipes; adapt commands to current container names read from `deploy/generated/compose/`.

**Verification:** the `uvx` strict build is green; every shell command in the runbook matches current container names and image refs (verify against `deploy/generated/compose/`, read-only).

**Commits (staging repo):** prose: `Write the Operations observability and runbook docs`.

---

## Phase A4b — Operations: state and security

**Goal:** The state-lifecycle and security pages are fully written at operator register.

**ADR citations:** §4, §10.

**Steps:**

1. Write `docs/Operations/backup-and-data-lifecycle.md` — what state lives where (Postgres, SeaweedFS buckets), what deletion cascades, what a backup must capture. Source: `database/`, the storage constraints in pre-pruned `images/AGENTS.md` (git history at the base), the bucket layout.
2. Write `docs/Operations/security.md` — the auth model at operator register (OIDC resource server, anonymous mode boundaries, the cleartext-OAuth refusal), network isolation of internal services, the docker-socket bind of the gpu-orchestrator. Source: pre-pruned auth section (git history at the base), `images/gpu-orchestrator/`.

**Verification:** the `uvx` strict build is green; every container name, volume name, and bucket name matches current sources (verify against `deploy/generated/compose/`, `database/`, and the storage configs, read-only).

**Commits (staging repo):** prose: `Write the Operations state and security docs`.

---

## Phase A4c — Operations: limits and index

**Goal:** The known-limitations page and the section index are fully written at operator register.

**ADR citations:** §4, §10.

**Steps:**

1. Write `docs/Operations/faq-known-limitations.md` — honest limitations in prose (scale envelope, single-GPU orchestration, filtering primitives in the capture app, k8s localizer routing). Source: the current README's note, pruned constraints (git history at the base), ADR §7's honesty line.
2. Write the section index `docs/Operations/index.md` (what the section covers, page links).

**Verification:** the `uvx` strict build is green; every limitation claim is sourced from the current README, the prune diff, or current code, not invented.

**Commits (staging repo):** prose: `Write the Operations limits and index docs`.

---

## Phase A5a — Concepts: architecture and reconstruction

**Goal:** The two Concepts pages are fully written at explanation register.

**ADR citations:** §4, §6, §10.

**Steps:**

1. Write `docs/Concepts/architecture.md` — the service inventory table, the data-flow diagram (ASCII), the lease/worker-pull model, the gpu-orchestrator demand-driven reconcile loop at explanation register, and the pruned design rationale (why lease-server has no auth, why SeaweedFS, why the GPU services split off the API). Source: pre-prune `images/AGENTS.md` and `images/gpu-orchestrator/AGENTS.md`, read from git history at the base.
2. Write `docs/Concepts/reconstruction.md` — the pipeline story: canonicalization through SfM, OPQ/PQ compression and why, priors-on/priors-off by rig, keyframe selection, gravity alignment, the lease lifecycle from pause/resume through spot preemption and the error budget. Source: pre-prune `images/reconstructor/AGENTS.md` and `images/lease-server/AGENTS.md` from git history.

**Verification:** the `uvx` strict build is green; the ASCII diagrams render (no mermaid, no images); every rationale claim is sourced from the prune diff or current code, not invented.

**Commits (staging repo):** prose: `Write the Concepts docs pages`.

---

## Phase A5b — Migration page, audience router, Concepts index

**Goal:** The migration page, the audience router, and the Concepts section index are fully written.

**ADR citations:** §4, §6.

**Steps:**

1. Write `docs/migration-2.0.md` — anchored to version lines per ADR §6: what changes for API consumers (re-pin packages), what changes for operators (values-file knobs, image retags), what does not. Keep it honest and short; grow only for real breaking changes. Source: the ADR, the release plan (`publish.yml`, `release.yml`), operator input at review.
2. Rewrite `docs/index.md` as the audience router: deployer, integrator, operator, curious — each with links — plus the blocked route (direct troubleshooting link) per ADR §4.
3. Write the section index `docs/Concepts/index.md` (what the section covers, page links), replacing the stub — every section carries a real index per ADR §4.

**Verification:** the `uvx` strict build is green; version numbers appear only in migration-2.0.md's version lines; the router links every audience to a real page.

**Commits (staging repo):** prose: `Write the migration, router, and Concepts index docs`.

---

## Phase A6 — README draft

**Goal:** The rewritten README matches ADR §7, drafted in the staging tree.

**ADR citations:** §7, §6.

**Steps:**

1. Read `/workspace/readme-guidance.md` structure and pitch sections and `/workspace/competitor-comparison.md` in full, including the pre-publish checklist.
2. Draft `README.md` at the staging root (the repo-relative path), to the ADR §7 structure: positioning line, why paragraph with foundation link, badge row (CI status for `integrate.yml`, release, Apache-2.0 license, npm package version, PyPI package version — each badge links to the page that proves its claim), maturity status line, quick start (carried from the current README, tightened), hero feature bullets (4–8), capability table (`Area | What it gives you | Docs`, every Docs cell linking to the drafted docs pages), competitor table, the honest breadth-vs-sovereignty prose line, Scalar pointer, client registry table, Unity package tables, capture-tool pointer, acknowledgements, license.
3. Competitor table: start from the report's draft table. Re-verify every cell the report marks unverified (websearch the vendor's current docs); resolve it or delete the cell. Drop Snap or swap in Meta's Shared Spatial Anchors per operator taste; Azure Spatial Anchors is a footnote. Every cell links its source. No "only open-source VPS" claim.
4. Check every link and badge target resolves (docs links point at the staged pages' eventual site paths or repo-relative paths; registry pages via the web).

**Verification:** every link and badge target resolves; no hardcoded current-version numbers; the structure matches ADR §7; markdown renders (headings, tables) correctly. Quick-start *execution* is deferred to B3 — Part A does not run repo verbs.

**Commits (staging repo):** prose: `Draft the 2.0 README`.

---

## Phase B1 — Landing: move-in

**Goal:** The staged tree lands in the placeframe repo as the real commit series.

**ADR citations:** §9, §4.

**Steps:**

1. Confirm the Part B entry conditions; create the working branch if the operator has not.
2. Copy from the staging tree into the repo: `docs/` (full tree), `mkdocs.yml`, `docs/stylesheets/extra.css`, `.github/workflows/docs.yml`, and `README.md` (replacing the old README).
3. Verify in place: run the strict build from the repo root via the same `uvx` invocation (repo deps are not pinned yet — B2 does that; `uvx` is repo-agnostic).
4. Run `uv run --locked scripts/preflight.py` — expected green; no docs gates exist yet.
5. Construct the commit series: prose commits first — one per docs section (`Write the Deployment docs section`, `Write the Integration docs section`, `Write the Operations docs section`, `Write the Concepts, migration, and router docs`, `Rewrite the README for 2.0`) — then the code commit (`Add the docs deploy workflow, mkdocs config, and stylesheet`). Follow the A-phase content; the staging history itself is scaffolding and is not reproduced commit-for-commit.

**Verification:** the `uvx` strict build is green from the repo root; preflight green; `git status` clean.

**Commits:** the constructed series above. Audits skip — the moved files were drafted and verified in the staging repo, and the only new repo-side artifacts are the commit boundaries; record the skip reason in the yield.

---

## Phase B2a — Config annotations and pins

**Goal:** The toolchain is pinned, the values sample is annotated, and every settings field carries a description.

**ADR citations:** §5, §2.

**Steps:**

1. Add to `scripts/pyproject.toml` dev group, pinned exactly to the pins recorded in the A1 yield: `mkdocs==1.6.1`, `mkdocs-material==9.8.2`, `markdown-callouts==0.4.0`. These are never imported by `src/` code; document the deptry exception in that `pyproject.toml` per the repo's existing per-rule exception convention.
2. Run `uv sync --all-packages` from the repo root, then `uv run lock-python` (lock files must reflect the new dev dependency).
3. Annotate `boatyard.values.sample.yml`: add one `# @docs: <required|optional> | <type> | <default or -> | <description>` line above each key, at every nesting depth, keeping existing freeform comments. `bundles` and other structural keys carry the annotation only when they steer configuration; a key intentionally outside the docs surface carries `# @docs: ignore`. The `values:` container itself is structural and carries no annotation.
4. Add `Field(description="...")` with literal strings to every field of every pydantic-settings class under `images/*/src`. Find the classes by searching for `BaseSettings` subclasses; at minimum this covers `images/api/src/settings.py` and `images/gpu-orchestrator/src/gpu_orchestrator/settings.py`. Description changes are pure metadata: no behavior, no defaults, no validation changes.

**Verification:** `uv run --locked scripts/preflight.py` green (no new gates exist yet); `uv run ruff check .`, `uv run ruff format --check .`, and `uv run basedpyright` green; deptry clean on `scripts/src`; lock checks green; every `BaseSettings` field carries a literal description (report the count).

**Commits:** code: `Annotate the deployment values and service settings` — pins + deptry exception, lock files, sample annotations, Field descriptions. Transient: B2c squashes it into the single config-generation commit.

---

## Phase B2b — The generate-docs verb

**Goal:** The verb exists, runs deterministically, and the generated page is committed.

**ADR citations:** §5.

**Steps:**

1. Implement the verb `generate-docs` in `scripts/src/scripts/` (typer app, `:app` entry point, wired into `pyproject.toml` following the existing script-alias pattern). It: (a) source-parses each settings module and extracts `Field(...)` literal keyword arguments — description, default, validation alias — refusing any field whose description is missing or non-literal; (b) line-parses the values sample for `# @docs:` annotations, tracking YAML indentation to build dotted key paths, with no YAML library dependency; (c) discovers every `${VAR}` interpolation in `deploy/score/*.yaml` and derives the values-key to env-var mapping from the score config files; (d) fails on any referenced var without an annotation and any annotated key without a reference or ignore marker; (e) emits the page in two sections — deployment values, per-service environment — as `Env var | Type | Default | Required | Description` tables grouped by concern, with a generated-page banner. The page is a committed artifact: never hand-edit it.
2. Output path: `docs/Deployment/configuration.md` (the ADR §4 tree and the stub live there; the ADR §5 prose's `docs/configuration.md` is an erratum — do not create that path).
3. Gate semantics for boatyard-minted slots: `PUBLIC_URL` and `*_SHA` are minted by boatyard at `up` and refused as hand-set keys, so the literal both-ways gate cannot hold for them. The verb classifies them and renders a "Minted values" group; the both-ways membership gate runs on the values surface only, with top-level annotated keys exempt from the "must be referenced" direction.
4. Run `uv run generate-docs`; commit the output.

**Verification:** the verb runs clean and is deterministic (two consecutive runs produce byte-identical output); the page contains every `${VAR}` referenced in `deploy/score/` (mechanical check); the strict mkdocs build stays green (the page is in the nav); `uv run ruff check .`, `uv run ruff format --check .`, and `uv run basedpyright` green on the new module.

**Commits:** code: `Add the generate-docs verb` (transient: B2c squashes it); codegen: `Run generate-docs` — the generated page, exactly this message, nothing else in the commit.

---

## Phase B2c — Gates, workflow lint, landing shape

**Goal:** The gates are wired and negative-tested, the workflow validates, and the branch carries the operator's merge shape.

**ADR citations:** §5, §2.

**Steps:**

1. Extend `scripts/preflight.py`: a docs check that runs the strict mkdocs build into a temporary site directory, and a staleness check that regenerates `docs/Deployment/configuration.md` and fails on any diff. Follow the file's existing in-process check patterns; shell out through the bashrun helpers.
2. Negative self-tests, then restore: remove one `# @docs:` line, confirm the verb fails naming the orphaned `${VAR}`; confirm the staleness gate fails when the committed page is edited by hand; restore both and re-run everything green.
3. Validate the landed workflow through the repo's workflow-lint path (actionlint via the existing toolchain if the repo provides it; otherwise the toolkit's `lint-workflows` equivalent locally). Known finding: the workflow's checkout steps lack `persist-credentials: false` (zizmor `artipacked`); fix by adding it to both checkout steps and fold the fix into the machinery commit via a scripted `--fixup` + `--autosquash` rebase — sanctioned by the Conventions merge-shape ruling, keeps the permanent-commit count at four.
4. Land the merge shape: squash the B2a and B2b code commits plus this sub-phase's gate commit into ONE commit `Add config annotations, the generate-docs verb, and the docs gates`, with the `Run generate-docs` codegen commit rebased on top. Scripted rebase only (fixed todo list, no interactive editor); unpushed pointer moves.

**Verification:** negative tests fail as specified then restored green; `uv run --locked scripts/preflight.py` fully green including the new gates; the workflow lints; `git log` shows exactly the operator's permanent commits plus the transient ADR/plan and plan-flip commits; `git status` clean; nothing pushed.

**Commits:** code: `Add the docs preflight gates` (transient, squashed in step 4); the squash rebase itself; plan status flip as prose.

---

## Phase B3 — Landing: reconciliation, AGENTS.md, handoff

**Goal:** The root `AGENTS.md` carries the docs-tier rules, the reconciliation and freshness checks pass, the full battery is green, and the handoff is complete.

**ADR citations:** §1, §8, §9, §10.

**Steps:**

1. Add a short docs-tier section to the root `AGENTS.md`, at the pruned register (facts an agent needs): `docs/` is user-facing product documentation organized by reader job; single-home-per-fact across README, docs, and AGENTS.md; `docs/Deployment/configuration.md` is generated (`uv run generate-docs`, staleness-gated, canonical commit message `Run generate-docs`); the site is a generated artifact deployed by `.github/workflows/docs.yml`; content changes go through normal PR review. Interim repo-scoped rule pending the AGENTS-SHARED amendment.
2. Reconciliation (ADR §10): diff the *final* pruned AGENTS.md files against the landed docs pages. Every operator-audience fact surviving in AGENTS.md that now has a docs home: move it to docs and trim AGENTS.md, or record it as a deliberate both-tiers exception for the operator. Every prune-deleted fact with no docs home: rescue it or record it as consciously dropped. Record the full ledger in the yield.
3. Freshness check: re-verify every docs page's repo-facing claims — file paths, command names, container names, env vars, service names — against the current repo. Part A drafted against a pre-landing repo; fix what moved.
4. Execute the README quick start against the sandbox's pre-configured `boatyard.values.yaml`: `uv run boatyard up --quiet-pull` (ten-minute Bash timeout per root `AGENTS.md`), confirm the OpenAPI UI answers at the public URL, `uv run boatyard down`. Record any failure in the yield with its resolution.
5. Run the full battery: `uv run --locked scripts/preflight.py`.
6. Flip the plan's status table for this phase, commit the plan update, and write the handoff: branch name, HEAD SHA, the per-phase ledger, every error encountered and its resolution, every out-of-scope audit finding, and the operator checklist from ADR §9 (push the branch; set the repo's Pages source to "GitHub Actions"; merge; verify the site is live; expunge the ADR and plan from branch history before the merge lands; delete the staging directory once the landing is confirmed).

**Verification:** preflight fully green; root `AGENTS.md` still loads and obeys the prune register; the reconciliation ledger is recorded; the quick start executed as written.

**Commits:** prose: `Record the docs-tier rules in root AGENTS.md` (plus any reconciliation prose moves); prose: plan status update.

---

## Out of scope

- Any write into `/workspace/placeframe` during Part A.
- Any change in placeframe-capture-tool or any other org repo.
- The AGENTS-SHARED `docs/` amendment.
- Release mechanics: package version flips, the OpenAPI `info.version` string, release notes.
- Screenshots, logo/banner, custom domain — no image embeds anywhere until assets exist.
- Any behavior change in services beyond `Field(description=...)` metadata.
- mike versioned docs and the shared `mkdocs.base.yml` INHERIT setup.
- Editing any `AGENTS.md` file other than the root file's new docs-tier section (and reconciliation trims, which are prose).

## Conventions

- Merge shape (operator ruling 2026-12-08, post-B1): the branch carries exactly four permanent commits — all authored markdown (docs tree + README) in one commit, the mkdocs machinery (mkdocs.yml, stylesheet, deploy workflow) in one commit, the config-generation code in one commit, and the generated configuration page alone under `Run generate-docs`. The five per-section commits B1 landed were squashed into the single markdown commit by a verified rebase; B2c squashes the B2a/B2b/B2c code commits into the single config-generation commit the same way. Transient commits (ADR/plan, plan-status flips) stay separate and are expunged from branch history before the merge lands.

- Part A commits land in the staging repo only — scaffolding, never pushed, discarded at landing. The real commit series is constructed in Part B.
- Never push. The final yield hands the branch and SHA to the operator.
- Prose and code never share a commit; regenerated artifacts stand alone under their canonical message.
- Prose follows `agent-style-guides/response-style-guide.md`; code follows the shared conventions (bashrun, no docstrings, no inline imports, comment rules).
- Audits: A1 and B2 run both audits in the fixed order (code-quality, then comments); prose-only phases skip per `plan-execution.md`'s scope rule; B1 and B3 skip (moved-and-already-audited content, and prose-only diffs) with the skip reason recorded in the yield.
- A phase that cannot be executed as written stops and surfaces the contradiction — it does not improvise design decisions.
