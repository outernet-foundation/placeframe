# packages/python/core/

## What this is

`placeframe_core` is the workspace Python package that holds the vocabulary shared between Placeframe's backend services. The distribution name is `placeframe-core` (published to PyPI under that name; tag ledger `placeframe-core-python-v*`). The capture repo (placeframe-capture-tool) consumes the package from PyPI. The package holds the cross-repo wire types (capture-tar contract).

## Map / query contract

- The localizer reads back every artifact the reconstructor produces, byte-for-byte.
- Descriptors are the largest intermediate. Matching quality is insensitive to the precision cut. Descriptors are therefore stored `float16` (`write_descriptors`) and read back to the pipeline's working `float32` (`read_descriptors`).
- Changing `LOCAL_FEATURE_RESIZE_SHORTER_SIDE`, `RETRIEVAL_TILE_OVERLAP_FRACTION`, an HDF5 dataset name, or an OPQ file name in core without rebuilding every existing map silently degrades retrieval quality without raising.

## Calibration

- The literal sentinel `"placeholder"` (`PLACEHOLDER_PIPELINE_VERSION`) bypasses the pipeline-version check in `load_global_calibration` with a logged warning. The sentinel is for placeholder calibrations whose values are pipeline-independent (zeroed weights, fixed sigma_meas constants).
- A real calibration fit against a real corpus must pin to the localizer image's CONTEXT_SHA. Any pipeline change therefore forces a paired refit.

## Constraints

- **Core imports `torch` and `lightglue`, but `pyproject.toml` does not declare the dependencies.** A `DEP003` deptry exemption documents the asymmetry. `neural-networks` holds the canonical PyTorch dependency with conflicting `cpu` / `cuda` / `rocm` extras. Declaring bare `torch` in core would therefore conflict.
- **`TT` (tensor_types.py) is generic only for the type checker.** PEP 695 generic-class syntax is type-checker-only. At runtime `TT[Shape...]` must still evaluate (e.g. inside `cast()` and module-level `tuple[...]` aliases). The runtime class therefore collapses subscription to plain `torch.Tensor`.

## See also

- `images/AGENTS.md` — the running stack.
- `scripts/src/scripts/fit_calibration.py` — the producer of `images/localizer/calibration/global.json`.
- `packages/generated/` — the OpenAPI client packages generated from API routes that respond with `placeframe_core` schemas. A schema change in this package requires running `generate-clients`.
