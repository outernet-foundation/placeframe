# scripts/

## What this is

`scripts/` is a Python workspace member. The package holds the repo's Python CLI. `pyproject.toml`'s `[project.scripts]` registers the CLI commands. `uv run` invokes each command.

## Constraints

- **`scripts/preflight.py` is the CI preflight sidecar. The script must stay at the directory root.** github-actions-toolkit's preflight reusable workflow invokes the script by that exact path (`uv run --locked scripts/preflight.py`).
- **Deptry DEP002 ignores.** The codegen/CI cohort keeps heavier declared dependencies (`sqlacodegen`, `sqlalchemy`, `psycopg`, `datamodel-code-generator`) in this package's `pyproject.toml`. deptry DEP002 ignores apply to the non-imported dependencies: `psycopg` and `datamodel-code-generator`. `psycopg` loads as the SQLAlchemy DSN driver. `generate-datamodels` invokes `datamodel-code-generator` as a CLI.
- **The auth token is injected as a default header (`api_auth.py`), not via `Configuration(access_token=...)`.** The openapi-generator output emits empty `_auth_settings` on every method. The documented `access_token` kwarg therefore has no effect end-to-end.
- **Every consumer of `placeframe_api_client` has the same `_auth_settings` gap** — a generator-config gap. This package works around the gap locally because fixing the generator config is out of scope for this directory.

### fit-calibration

- **Auto-detect `pipeline_version` from the live localizer.** The `localization_evaluations` cache key includes `pipeline_version`. If the operator mistypes the SHA, evaluation rows pool silently across incompatible pipeline runs. The fit is then contaminated without warning.
- **The starter artifact's gate thresholds are hand-set.** The starter's tight model is degenerate (no positive class to fit on). `tight_min=0.0` therefore no-ops the tight gate. `loose_min=0.25` sits in the empirical gap between the starter fit's loose=0 and loose=0.5 clusters.
- **Reconstruction matching for the corpus uses the FULL `ReconstructionOptions` blob.** Calibrations are fit against one pipeline configuration only. Mixing reconstructions built with different options into one corpus contaminates the fit. Pydantic equality compares every field including `held_out_frame_timestamps`. Pydantic equality therefore treats a row built with a different held-out set as a different reconstruction.

### held-out selection

- **A `HeldOutFrameSelector` withholds a subset of capture-session frames from map building.** The localizer can then be evaluated on the withheld frames as ground truth.
- **A new selector strategy requires no changes to `fit_calibration.py`'s orchestration loop or the localization-evaluations contract:** implement `HeldOutFrameSelector`, register the selector in `_REGISTRY`, expose the selector via `get_selector(name)`.
- **`StrideHeldOutSelector` is deterministic:** same frames.csv + target_count → same selection.
- **The stride adapts to capture length.**
- **Roughly even spatial coverage on smooth capture paths:** even temporal stride ≈ even spatial stride, because the operator typically walks a continuous trajectory.
- **Stride selection risks connectivity loss.** A held-out frame may be a frame the SfM needed to connect two view clusters. Withholding that frame could fragment the reconstruction. No post-build filter is applied. The held-out set is therefore not validated against what the SfM ultimately registered.
- **Non-smooth captures (operators who pause, backtrack, or revisit areas) get uneven spatial coverage from temporal stride.**
- **`target_count` is fixed (default 100) regardless of capture length.** Short captures therefore lose proportionally more frames than long captures.

### generate-datamodels

- **Enum columns are emitted as strict Python `enum.Enum` subclasses, not sqlacodegen's inline `Enum('val1', 'val2', name='...')` with `Mapped[str]`** — Pydantic can then validate enum values in DTOs. The generated models are type-safe. `render_column_type()` / `render_column_python_type()` intercept enum columns to emit PascalCase enum classes (e.g. DeviceType, OrchestrationStatus) with a `values_callable`. `generate()` inserts the class definitions between the imports and the Base declaration.
- **`render_relationship()` injects `passive_deletes=True` on ONE_TO_MANY relationships whose FK has ON DELETE CASCADE.** sqlacodegen never emits `passive_deletes=True`. Without `passive_deletes=True`, SQLAlchemy issues SELECT+DELETE for every child row before the parent delete. The SELECT+DELETE races the DB cascade and causes 500 errors (e.g. deleting a LocalizationMap that has camera positions).
- **Array columns are rendered as `ARRAY[<python_type>](<inner>)`, not `ARRAY(<inner>)`.** Bare `mapped_column(ARRAY(<inner>))` triggers basedpyright `reportUnknownArgumentType`. `ARRAY[_T]`'s element type can't be inferred from a `_TypeEngineArgument[_T]` whose inner is itself generic-without-binding (e.g. `Double()` is `Double[Unknown]`). Binding ARRAY's type parameter explicitly lets basedpyright back-infer the inner type from ARRAY's _T.
- **JSONB columns are typed `dict[str, Any]` (Optional when nullable), not unmodified sqlacodegen's bare `Mapped[dict]`** — the bare form triggers basedpyright's `reportMissingTypeArgument`. The bound form gives consumers a concrete type for the opaque payload.
- **The read-only DTO field list is hardcoded, not inferred from column privileges:** pg-schema-diff tracks table privileges only. Column privileges therefore never appear in the schemas pg-schema-diff manages.

## See also

- [`boatyard`](https://github.com/outernet-foundation/boatyard) — the standalone package holding the Docker-stack lifecycle (`up`, `down`, `build`) and the tree-tag helpers. boatyard is a pinned PyPI dependency of this package (CLI-only). `scripts/` invokes boatyard as `uv run --locked boatyard <verb>`. `scripts/` imports nothing from boatyard.
- [`unity-devkit`'s `AGENTS.md`](https://github.com/outernet-foundation/unity-devkit/blob/main/AGENTS.md) — the standalone Unity build toolkit. The toolkit also provides the `install` command. `scripts/` imports nothing from unity-devkit.
- `images/localizer/AGENTS.md` — the LOCALIZER_SHA build-context derivation and the calibration-pipeline hazards.
- `images/reconstructor/AGENTS.md` — the reconstruction-quality metrics and their diagnostics-not-gates law.
- `packages/python/core/AGENTS.md` "Calibration" — schema of `CalibrationArtifact`, `Features`, `ToleranceModel`, `RawMapMetrics`, `RawLocalizationMetrics`.
