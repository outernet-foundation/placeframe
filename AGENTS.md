# Placeframe

**Placeframe** is a self-hosted XR spatial localization system. The capture tier is in the [placeframe-capture-tool](https://github.com/outernet-foundation/placeframe-capture-tool) repo. The two repos connect via registry pins (PyPI `placeframe-common`/`placeframe-core`, npm/nuget clients).

## Agent-doc content law

Prose in any `AGENTS.md` in this repo is the home only of facts that are **expensive to re-derive**. Expensive means one of:

- **Wall-clock** — re-deriving requires running something: measurements, breakage observations, bring-up-and-observe. A guess-wrong gotcha ("don't do X, it breaks Y" — discovery means causing the break) counts.
- **External search** — the answer lives outside the repo: tool/library behavior, version-specific upstream facts, cross-repo facts. Written conditionally ("as of Keycloak 26.8.1", "pycolmap 4.0.4").

Everything else dies. Reading this repo — `ls`, grep, `--help`, a test run, git log, the code itself — is free, and effort-of-attention is not cost. That includes design rationale: "we chose X because Y" where Y is thinkable reasoning is free to re-derive, and rot-resistance is not retention-justification. Before documenting a procedure, check whether a surface already serves it — an API endpoint, a CLI verb, a console, a code comment — prose that mirrors a surface is an unvalidated cache that rots and then hallucinates the better path it displaced. If knowledge is valuable and no surface holds it, the design owes you an organ (a verb, a gate, a test, an endpoint), not a paragraph.

**Form**: atomic bullets — one load-bearing fact per bullet, with its conditional and its breakage consequence. The test is fact-count, not bytes: a long bullet holding one rule with its mechanism is fine; a bullet fusing several facts splits. Transition sentences, procedural step-ordering prose, and restated consequences are connective tissue — they die.

**Phrasing**: simplified technical English. Give each sentence one fact and at most 25 words. Use the active voice and name the actor. Replace every ambiguous pronoun with the noun it means. Use one term for each concept, and use that term everywhere. Use literal verbs, not idioms or metaphors. Use the present tense for present law. Keep identifiers, paths, error strings, measurements, and quoted material verbatim.

**Subsystem law lives in the doc, not in code block comments.** A comment is a single-line note explaining its specific site; a multi-paragraph comment holding subsystem law (how it must behave, what breaks if changed) belongs in the co-located `AGENTS.md`, and no doc points at a code comment as its source of truth — that is a two-hop cache outside the doc corpus's review discipline.

This law mirrors `/pulsar/AGENTS-SHARED.md`'s canonical statement (this repo's copy exists because non-sandbox agents don't load that file) — amend all copies in one sitting.

## Subsystem docs

- `images/AGENTS.md` — the server-side stack: subsystem constraints and debugging gotchas
- `deploy/AGENTS.md` — the score tier
- `scripts/AGENTS.md` — the CLI package: tool-behavior constraints
- `packages/python/` — shared Python packages
- [boatyard's `AGENTS.md`](https://github.com/outernet-foundation/boatyard/blob/main/AGENTS.md) — stack-lifecycle command catalog
- [unity-devkit's `AGENTS.md`](https://github.com/outernet-foundation/unity-devkit/blob/main/AGENTS.md) — Unity command catalog

Run `uv run --locked scripts/preflight.py` before claiming a change is CI-clean. Running individual checks will not catch failures in the other checks.

Never edit `ruff.base.toml` in this repo. `ruff.base.toml` is synced verbatim from [python-devkit](https://github.com/outernet-foundation/python-devkit) (`uvx --from python-devkit sync-ruff`).

## Generation pipeline

`packages/generated/` is codegen output. Regenerate the output, never edit the output directly:

- `uv run generate-datamodels` — after any `database/*.sql` change; needs live postgres (`uv run boatyard up` first).
- `uv run lock-python` — must precede `generate-clients`; re-run after `uv sync --all-packages` (that command overwrites the per-service locks).
- `uv run generate-clients` — after any API route change. Dumping the localizer spec needs PyTorch in the workspace venv. Sync the workspace venv with `--extra cuda` first. Pass `--project images/api` to skip the localizer.

When changing both schema and API routes, run in this order: `generate-datamodels` → `uv sync --all-packages` + `lock-python` → `generate-clients`.

**Codegen commit hygiene**: always commit regenerated artifacts under `packages/generated/` and `deploy/generated/` in their own dedicated commit with the message exactly `Run generate-clients`, `Run generate-datamodels`, `Run generate-clients and generate-datamodels`, or `Run generate-score` — no body. The commit's contents must reflect the cumulative source state at the commit's position (regeneration against that tree is a no-op diff).

## Docs tier

- `docs/` is user-facing product documentation for operators and integrators, organized by reader job, never by code topology. `docs/*.md` files never auto-inject into agent context.
- `docs/Deployment/configuration.md` is generated output of `uv run generate-docs`. Never hand-edit it; the preflight staleness gate fails on drift. Regenerated output lands in its own commit with the message exactly `Run generate-docs`.
- The rendered site is a generated artifact. `.github/workflows/docs.yml` builds and deploys it on push to the release branch.
- Content changes in `docs/` and the README go through normal PR review.
- **The README's home fact is the runnable demonstration:** depth defers, demonstration never defers.
- **Docs examples are executable or generated, never hand-typed.**
- **The placement law is binding across repos:** the docs repo owns system-level content — the funnel (deploy, test-drive, capture, validate, integrate), concepts, platform reference including the capture-tar wire contract, the version compatibility matrix, the ecosystem catalog, and operations; each client repo keeps a router README and documents itself beyond that; client content that outgrows its funnel section graduates to its own repo and leaves a catalog link.

## Sandbox notes

The COI-sandbox environment facts (repo mounts, GPU passthrough, token capability boundary, push-handoff protocol, uv/Unity invocation guards) are stated in `/pulsar/AGENTS-SHARED.md`. Placeframe-specific residue:

- `boatyard.values.yaml` is pre-mounted with real credentials — do not overwrite the file.
- Never run bare `docker compose`. boatyard assembles the env file. Direct invocation of `docker compose` fails with missing variable errors.
- The `database-migrator` container runs migrations automatically on `uv run boatyard up` — no local `pg-schema-diff` needed.
