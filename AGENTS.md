# Placeframe

**Placeframe** is a self-hosted XR spatial localization system; the capture tier lives in the [placeframe-capture-tool](https://github.com/outernet-foundation/placeframe-capture-tool) repo. The two repos join via registry pins (PyPI `placeframe-common`/`placeframe-core`, npm/nuget clients).

## Agent-doc content law

Prose in any `AGENTS.md` in this repo is the home only of facts that are **expensive to re-derive**. Expensive means one of:

- **Wall-clock** — re-deriving requires running something: measurements, breakage observations, bring-up-and-observe. A guess-wrong gotcha ("don't do X, it breaks Y" — discovery means causing the break) counts.
- **External search** — the answer lives outside the repo: tool/library behavior, version-specific upstream facts, cross-repo facts. Written conditionally ("as of Keycloak 26.8.1", "pycolmap 4.0.4").

Everything else dies. Reading this repo — `ls`, grep, `--help`, a test run, git log, the code itself — is free, and effort-of-attention is not cost. That includes design rationale: "we chose X because Y" where Y is thinkable reasoning is free to re-derive, and rot-resistance is not retention-justification. Before documenting a procedure, check whether a surface already serves it — an API endpoint, a CLI verb, a console, a code comment — prose that mirrors a surface is an unvalidated cache that rots and then hallucinates the better path it displaced. If knowledge is valuable and no surface holds it, the design owes you an organ (a verb, a gate, a test, an endpoint), not a paragraph.

## Subsystem docs

- `images/AGENTS.md` — the running stack: subsystem constraints and debugging gotchas
- `deploy/AGENTS.md` — the score tier
- `scripts/AGENTS.md` — the CLI package: tool-behavior constraints
- `packages/python/` — shared Python packages
- [boatyard's `AGENTS.md`](https://github.com/outernet-foundation/boatyard/blob/main/AGENTS.md) — stack-lifecycle command catalog
- [unity-devkit's `AGENTS.md`](https://github.com/outernet-foundation/unity-devkit/blob/main/AGENTS.md) — Unity command catalog

Run `uv run --locked scripts/preflight.py` before claiming a change is CI-clean — running individual checks won't catch failures in the others.

Never edit `ruff.base.toml` here; it is synced verbatim from [python-devkit](https://github.com/outernet-foundation/python-devkit) (`uvx --from python-devkit sync-ruff`).

## Generation pipeline

`packages/generated/` is codegen output — regenerate it, never edit it directly:

- `uv run generate-datamodels` — after any `database/*.sql` change; needs live postgres (`uv run boatyard up` first).
- `uv run lock-python` — must precede `generate-clients`; re-run after `uv sync --all-packages` (that overwrites the per-service locks).
- `uv run generate-clients` — after any API route change. Dumping the localizer spec needs PyTorch in the workspace venv — sync with `--extra cuda` first. Pass `--project images/api` to skip the localizer.

When changing both schema and API routes, run in this order: `generate-datamodels` → `uv sync --all-packages` + `lock-python` → `generate-clients`.

**Codegen commit hygiene**: regenerated artifacts under `packages/generated/` and `deploy/generated/` always live in their own dedicated commit with the message exactly `Run generate-clients`, `Run generate-datamodels`, `Run generate-clients and generate-datamodels`, or `Run generate-score` — no body. The commit's contents must reflect the cumulative source state at its position (regeneration against that tree is a no-op diff).

## Sandbox notes

The COI-sandbox environment facts (repo mounts, GPU passthrough, token capability boundary, push-handoff protocol, uv/Unity invocation guards) live in `/pulsar/AGENTS-SHARED.md`. Placeframe-specific residue:

- `boatyard.values.yaml` is pre-mounted with real credentials — do not overwrite it.
- Never run bare `docker compose` — boatyard assembles the env file; direct invocation fails with missing variable errors.
- Migrations run automatically via the `database-migrator` container on `uv run boatyard up` — no local `pg-schema-diff` needed.
