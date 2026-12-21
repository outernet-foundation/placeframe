# compaction.md — Placeframe 2.0 release-notes project

Session compaction for the 2.0 release-notes effort. A fresh session pointed at this file and
`release-2.0-evidence.md` gets the full project state. Written 2026-12-21 at dev tip
cfd88676a.

## The mission

Produce the release-page content for the Placeframe "2.0" release — the first full stable
since the 2026-05-13 CalVer (git `main` 61c2822e). Covers placeframe primarily;
placeframe-capture-tool gets its own page. The two release as a matched pair.

Operator rulings (locked, do not relitigate):

- Two separate release pages (placeframe + capture-tool), cross-linked. Duplication between
  the two documents (release page vs press brief) is fine and expected.
- Register (revised 2026-12-21, supersedes the original highlights-up-top ruling): the
  release page is three categorized lists — Fixes / Improvements / Additions — plus a short
  preamble covering where the code went and pointing at capture-tool. No narrative, no
  highlights section; "Known limitations" and "Try it" sections dropped.
- The press brief is a self-contained paragraph list only — no glossary, no quotable-facts
  or leave-out apparatus, no bullet lists. Everything she gets must be in the paragraphs.
- No migration tier. ~3 existing 1.x users, all insiders, scrap-and-start-over.
- Linear was abandoned long ago — never mine it.
- Residue-recall list and two open platform bugs (ML camera-permission hang; ML2 captures
  tagged ARFoundation) were ruled out of the notes on 2026-12-21. Do not re-surface them.
- Cut by ruling 2026-12-21: Kubernetes (entirely — below experiment grade), the three
  deployment shapes (demo-oriented, not user-facing), the documentation site (not done),
  and "every build is a real release" (dropped everywhere — process, not product).
- Scalar correction (verified 2026-12-21): Scalar was already wired at main 61c2822e
  (docker/api/src/main.py, auth-enabled branch); the in-window change is b6f182996 serving
  it when auth is disabled. It is an Improvement, not an Addition.

## State (2026-12-21)

DONE: orientation → evidence bases → two agent fan-outs → symptom-recovery heavy run →
synthesis → verification audit (verdict: safe to publish after five corrections, applied) →
operator curation (2026-12-21, two passes: cuts + register redesign). The curated
deliverables are FINAL-PENDING-OPERATOR-READ, in the pulsar workspace (not this repo):
`/workspace/placeframe-2.0-release-notes.md` (release page: code-went preamble +
Fixes/Improvements/Additions lists) and `/workspace/placeframe-2.0-press-brief.md`
(press-release source: ten self-contained plain-English paragraphs). The v2 draft file
(`/workspace/placeframe-2.0-release-notes-draft.md`) is a superseded archive.

NOT done:

1. Operator read of the two curated docs (paragraph-level tweaks expected).
2. Re-verify pinned version numbers against `boatyard.lock.yml` at the actual cut commit
   (the docs deliberately carry almost no version numbers; ADR §6-style version policy).
3. If dev moves materially before the cut: re-pin SHAs and re-run a light delta pass
   (mechanics below). The heavy run pinned at cfd88676a (PR #197, 2026-12-20).
4. capture-tool medium pass (one deep agent + draft 2 refresh; its dev moved one prose PR
   since the 2026-12-08 pass — minimal).
5. Tag mechanics decision: stable channels are CalVer; "2.0" branding rides the package
   semver line (2.0.0-dev.<count> prereleases, ~1479 builds, graduate to 2.0.0 at cut).
6. Handoff to the docs effort: stale docs found during mining (docs/Integration/unity.md
   says StartLocalizing refuses without maps — wrong since PR #193; same file lists Android XR
   as "Roadmap" — package shipped; docs/migration-2.0.md lists /server-info under "what stays
   put" — it is new vs 1.x; images/localizer/AGENTS.md carries the pre-v3 sigma formula;
   packages/python/core/AGENTS.md cites a deleted retrieval constant).

## Comparison basis

placeframe: main `61c2822e` → dev `cfd88676a`. 622 commits, 50 PR merges, 23 branch merges
(the squash era predates PR numbering; its content is real — boatyard born, air-gap, SeaweedFS,
extraction). capture-tool: main `7a7f9de` (= capture-tool-v1.0.1) → dev `4d15255` at the 2026-12-08
pass (dev has since moved to e02fcc0, one prose PR). Always read via git objects at pinned SHAs
— working trees are untrustworthy (live agents), and the checkouts sit on dev.

## Where everything lives

Pulsar workspace (`/workspace`), persistent across sessions, never committed to repos:

- `placeframe-2.0-release-notes-draft.md` — THE deliverable: placeframe draft (heavy, verified)
  + capture-tool draft + operator notes (corrections, exclusions, run log).
- `placeframe-2.0-heavy-run-evidence.md` — the heavy run's index: new-window commit map,
  symptom-source inventories (tests, law diff, .pulsar bugs, workspace diagnosis files).
- `placeframe-2.0-heavy-run-findings.md` — five heavy-run agent reports verbatim.
- `placeframe-2.0-release-research.md` + `placeframe-2.0-domain-findings.md` — the 2026-12-08
  run: PR tables, per-PR commit maps, tree movement, eight domain reports (pinned dev 29197cc8).

This repo: `release-2.0-evidence.md` (claim ↔ PR ↔ commit cross-reference) and this file.

## Method (what worked; re-run this way)

The core lesson: commit subjects encode MECHANISM, not SYMPTOM — release notes are made of
symptoms. Proven case: "Compute the ARFoundation orientation tag from the screen orientation"
(b7e98acc9) = landscape localization was completely dead (wrong tag rolls the pose 90°, the
innovation gate rejects everything). The subject never says it; the PR title ("Aura fixups 4")
misfiles it as device-specific. It was recoverable only from the AGENTS.md law (f2eefb817,
symptom stated in the law text) and the pinning test (ARFoundationCameraProviderTests).

Symptom sources, ranked by yield:

1. **New tests** — bug fingerprints; TestCase names are symptom statements. Highest yield.
2. **AGENTS.md law diffs** — laws are written after bugs; a violated-then-lawed constraint is
   a fixed bug with the symptom often stated inside the law. Caveat: the SPEC.md/CLAUDE.md
   corpus collapsed into AGENTS.md mid-window — birth-date laws via `git log --follow` and
   code checks at both SHAs, or you will misclassify migrations as new laws.
3. **Diagnosis docs** — deleted `.pulsar/bugs/` (28 files, recoverable from main's tree),
   workspace-root diagnosis files, expunged mid-window docs (`git log --diff-filter=D`).
   The operator's own words.
4. **Commit subjects** — only when the author wrote the symptom in ("…to avoid IL2CPP
   streaming stalls"). Otherwise mechanism-only; absorb or drop.
5. **PR bodies/reviews** — empty tier in this project; skip.

Pipeline: pin SHAs → mechanical inventories (full commit list, added tests, law diff,
diagnosis docs) → agent fan-out IN PAIRS (a 10-wide fan-out was rate-limited mid-run;
2–3 concurrent works) → claims ledger classified by symptom axis (never by landing PR) →
draft → one verification-audit agent checking every named endpoint/verb/flag/package against
the tip (it caught: tar export is API-only, 19 not 20 pages, floors are scatter-matched not
corpus-fitted, Loki tenant stamping is edge-side, bounded-stop-budget phrasing) → operator
residue recall (the fix-shaped commits that did NOT make the notes — the operator's memory is
the one source that always holds the symptom; ruled out this round, keep for future runs).

## Key facts a hydrated session needs

- The repo family: placeframe (server) + placeframe-capture-tool (phone app + ZED box,
  born 2026-09-23 from the extraction) + Make-it-Sing (demo) + tool repos (boatyard,
  unity-devkit, openapi-client-codegen, bashrun, python-devkit, github-actions-toolkit…)
  consumed as pinned deps. MapRegistrationTool was DELETED (obsolete), not extracted.
- Server tree at dev: `images/` (18 services: api, reconstructor, localizer, lease-server,
  gpu-orchestrator, seaweedfs, s3-initializer, …), `deploy/` (score tier + generated compose
  and k8s manifests), `database/`, `packages/` (python common/core, unity, generated clients),
  `scripts/` (boatyard/gpu-policy/migrate/fit-calibration/generate-docs verbs), `docs/`
  (the 19-page site), boatyard values/lock files.
- k8s tier: manifests are real (KEDA 0–8, always-on localizer, no orchestrator on k8s) but
  `boatyard.k8s-pins.yml` is operator-declared placeholder fakes until the first certified
  `boatyard bump`. Phrase notes as "renders from the same service declarations".
- Versions move — re-read `boatyard.lock.yml` at the cut; the draft intentionally names
  almost none.
- The placeframe checkout is on `dev`, synced to origin; pushes are operator-owned (the
  sandbox App token cannot push). Never push; hand off branch + SHAs.
- Docs deploy guard points at dev — a push to dev deploys the docs site (root-level md files
  don't affect the mkdocs build).

## History of this effort

- 2026-12-08: orientation + first fan-out (8 agents) + first drafts. Pinned dev 29197cc8.
- 2026-12-20/21: re-orientation (dev +65 commits: Aura port, docs site, ML pairing, Loki
  multi-tenancy…) → heavy symptom-recovery run (5 agents after rate-limit replanning) →
  verified v2 draft → this compaction. Pinned dev cfd88676a.
