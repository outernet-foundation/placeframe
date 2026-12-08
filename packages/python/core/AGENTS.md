# packages/python/core/

## What this is

`placeframe_core` is the workspace Python package that holds the vocabulary shared between Placeframe's backend services. The distribution name is `placeframe-core` (published to PyPI under that name; tag ledger `placeframe-core-python-v*`), and the capture repo (placeframe-capture-tool) consumes it from PyPI — it is the cross-repo wire-type home (capture-tar contract).

## Map / query contract

The reason this package is the hub of the stack: every artifact the reconstructor produces is read back by the localizer, byte-for-byte.

Descriptors are the largest intermediate and matching quality is insensitive to the precision cut, so they are stored `float16` (`write_descriptors`) and read back to the pipeline's working `float32` (`read_descriptors`).

Flipping `LOCAL_FEATURE_RESIZE_SHORTER_SIDE`, `RETRIEVAL_TILE_OVERLAP_FRACTION`, an HDF5 dataset name, or an OPQ file name in core without rebuilding every existing map silently degrades retrieval quality without raising.

## Calibration

The literal sentinel `"placeholder"` (`PLACEHOLDER_PIPELINE_VERSION`) bypasses the pipeline-version check with a logged warning — for placeholder calibrations whose values are pipeline-independent.

## Constraints

**The torch / lightglue dependency lives in core but is not declared in `pyproject.toml`.** A `DEP003` deptry exemption documents the asymmetry. The canonical PyTorch dep lives in `neural-networks` behind conflicting `cpu` / `cuda` / `rocm` extras, so declaring bare `torch` here would conflict.

## See also

- `images/AGENTS.md` -- the running stack.
- `scripts/src/scripts/fit_calibration.py` -- the producer of `images/localizer/calibration/global.json`.
- `packages/generated/` -- the OpenAPI client packages generated from API routes that respond with `placeframe_core` schemas. A schema change here requires running `generate-clients`.
