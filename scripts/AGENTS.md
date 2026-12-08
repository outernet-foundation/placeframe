# scripts/

## What this is

`scripts/` is a Python workspace member that ships the repo's Python CLI surface as `uv run` commands registered in `pyproject.toml`'s `[project.scripts]`.

`scripts/preflight.py` is the CI preflight sidecar and must stay at the directory root: github-actions-toolkit's preflight reusable invokes it by that exact path (`uv run --locked scripts/preflight.py`).

## Constraints

**Deptry DEP002 ignores.** The codegen/CI cohort keeps its heavier declared deps (`sqlacodegen`, `sqlalchemy`, `psycopg`, `datamodel-code-generator`) in this package's `pyproject.toml`, with deptry DEP002 ignores for the non-imported ones (`psycopg` loads as the SQLAlchemy DSN driver, `datamodel-code-generator` is invoked as a CLI by `generate-datamodels`).

**Auto-detect `pipeline_version` from the live localizer.** The `localization_evaluations` cache key is keyed on `pipeline_version`. If the operator mistypes the SHA, evaluation rows pool silently across incompatible pipeline runs and the fit is contaminated without warning.

**openapi-generator `_auth_settings` gap.** The token is injected as a default header (in `api_auth.py`) rather than via `Configuration(access_token=...)` because the openapi-generator output emits empty `_auth_settings` on every method — the documented `access_token` kwarg has no effect end-to-end. This is a generator-config gap (every consumer of `placeframe_api_client` has the same blind spot), worked around locally because fixing the generator config is out of scope for this directory.

## See also

- [`boatyard`](https://github.com/outernet-foundation/boatyard) — the standalone package holding the Docker-stack lifecycle (`up`, `down`, `build`) and the tree-tag helpers, a pinned PyPI dependency of this package (CLI-only; `scripts/` invokes it as `uv run --locked boatyard <verb>` and imports nothing from it).
- [`unity-devkit`'s `AGENTS.md`](https://github.com/outernet-foundation/unity-devkit/blob/main/AGENTS.md) — the standalone Unity build toolkit, which also hosts the `install` command. `scripts/` imports nothing from it.
- `images/localizer/AGENTS.md` -- the LOCALIZER_SHA build-context derivation and the calibration-pipeline hazards.
- `images/reconstructor/AGENTS.md` — the reconstruction-quality metrics and their diagnostics-not-gates law.
- `packages/python/core/AGENTS.md` "Calibration" — schema of `CalibrationArtifact`, `Features`, `ToleranceModel`, `RawMapMetrics`, `RawLocalizationMetrics`.
