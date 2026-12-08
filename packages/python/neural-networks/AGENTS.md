# packages/python/neural-networks/

## What this is

The workspace package holding the DIR / ALIKED / LightGlue model loaders the localizer and reconstructor share, with the per-accelerator torch builds behind conflicting extras.

## Constraints

**Plain `uv sync --all-packages` installs none of torch.** torch/torchvision sit behind three mutually-exclusive `cpu`/`cuda`/`rocm` extras (one per accelerator), and uv's conflicts block makes it install none rather than all — the matching extra must be passed (`--extra cuda` on GPU hosts). pycolmap is unaffected: it is a direct dependency of both consumer services and installs regardless.

**Removing `lightglue` from one of the per-accelerator extras silently pulls `torch` from PyPI.** uv's `[tool.uv.sources]` index redirection only applies when an extra is exercised, and lightglue dangles torch transitively — it must sit in each extra so the redirection covers the transitive resolution. Any new dependency that pulls torch transitively needs the same treatment.

**The literal `"cuda"` device string is correct on ROCm.** Both consumer services set `DEVICE = "cuda" if torch.cuda.is_available() else "cpu"`; ROCm reports through PyTorch's CUDA-API shim, so the string must not be rewritten to `"rocm"` on a ROCm host.

## See also

- The comment on `load_lightglue` in `src/neural_networks/models.py` — the benchmark log and source of truth for the matcher settings; re-read before changing `width_confidence`, `depth_confidence`, or `mp`.
- The block comments in `src/neural_networks/models.py` — the `sys.modules["sklearn.decomposition.pca"]` alias and the `weights_only=False` monkey-patch in `load_DIR` — the source of truth for the two DIR checkpoint-loading hacks.
- `packages/python/core/src/placeframe_core/model_wrappers.py` and `lightglue.py` — the typed seam over the three model callables.
- `images/neural-networks-base/Dockerfile` — `TORCH_HOME` and the `preload` import that bakes model weights into an image layer.
