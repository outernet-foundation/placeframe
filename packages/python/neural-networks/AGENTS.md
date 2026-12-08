# packages/python/neural-networks/

## What this is

This workspace package holds the DIR / ALIKED / LightGlue model loaders. Both the localizer and the reconstructor share the loaders. The per-accelerator torch builds install through mutually-exclusive extras.

## Constraints

**Plain `uv sync --all-packages` installs none of torch.** torch/torchvision install through three mutually-exclusive `cpu`/`cuda`/`rocm` extras (one per accelerator). uv's conflicts block makes uv install none rather than all. The operator must pass the matching extra (`--extra cuda` on GPU hosts).

**pycolmap is unaffected: pycolmap is a direct dependency of both the localizer and the reconstructor. pycolmap installs regardless.**

**Removing `lightglue` from one of the per-accelerator extras silently pulls `torch` from PyPI.** uv's `[tool.uv.sources]` index redirection applies only when an extra is exercised. torch resolves transitively through lightglue. lightglue must appear in each extra, so the index redirection applies to the transitive resolution.

**Any new dependency that pulls torch transitively must appear in each per-accelerator extra.**

**The literal `"cuda"` device string is correct on ROCm.** Both the localizer and the reconstructor set `DEVICE = "cuda" if torch.cuda.is_available() else "cpu"`. ROCm reports through PyTorch's CUDA-API shim, so do not rewrite the `"cuda"` string to `"rocm"` on a ROCm host.

### Matcher settings (`load_lightglue`)

**`width_confidence=-1` disables point pruning. Point pruning must stay off in `load_lightglue`.** cvg/LightGlue's prune mask is per-batch-element, but cvg/LightGlue applies the mask via `keep = torch.where(mask)[1]; desc.index_select(1, keep)`. `keep` is a flat column index list. cvg/LightGlue applies `keep` uniformly across the batch dim. With B>1, per-element prune decisions collapse. Matches corrupt silently. Both the localizer and the reconstructor batch through `pad_sequence`, so point pruning must stay off.

**cvg/LightGlue itself disables point pruning under compile** (`do_point_pruning = width_confidence > 0 and not do_compile`) — for the same reason.

**`depth_confidence=0.95` enables early stopping. Early stopping is batch-compatible:** the stop signal reduces all batch elements + all keypoints to a single scalar ratio, so the layer loop breaks uniformly.

**`mp=True` enables mixed-precision autocast.**

**`depth_confidence` and `mp` together reduce matching latency by ~40% versus the all-off baseline on Ampere+ GPUs. The match count does not drift.**

**The "un-batch + width pruning" alternative (call LightGlue per pair with `batch_size=1` and `width_confidence=0.99`) was measured and rejected:**

- **Reconstructor (3,304 pairs, B=16→1): ~20% slower.** Per-pair savings cannot compensate for the 16× CUDA-launch overhead at large N.
- **Localizer (12 pairs, B=12→1): a single-query benchmark suggested 5% faster, but a 30-frame sweep over the same map reversed the result: mean +8 ms slower** (V3 won 10/29 frames, lost 18/29).
- **V3 wins on hard queries (V2 matching > ~170 ms — the hardest pair in the batch holds back depth-stop and bottlenecks V2). V3 loses on easy queries (V2 matching < ~130 ms — V2's depth-stop fires fast, and the call overhead dominates the savings).** Most queries are in the easy regime, so V3 loses on average. The single-query test happened to use a query in the V3-wins regime.
- **Adopting V3 only on the localizer would also require a per-service config split (`load_lightglue` and the matcher's `batch_size`). Adopting V3 only on the localizer would also require a runtime invariant check pairing `width_confidence > 0` with `batch_size == 1` to prevent silent corruption.**
- **If the localizer's query distribution shifts toward harder regimes (sparse features, motion blur, large viewpoint deltas), V3 may become net-positive. Re-sweep before adopting.**

### DIR checkpoint loading (`load_DIR`)

**DIR's checkpoint is a pickled dict holding a live sklearn PCA object, not a pure state-dict.**

**Unpickling resolves each class by its stored `module.qualname`.** DIR's PCA object was pickled against the module path `sklearn.decomposition.pca`. sklearn 0.24 made that module private by renaming it to `sklearn.decomposition._pca`. On modern sklearn, the load raises ModuleNotFoundError on the old path unless the old path still resolves to something.

**The `sys.modules["sklearn.decomposition.pca"] = _pca` alias in `models.py` must run before any `load_DIR` call**. Aliasing the private module back under the old name lets the pickle find the PCA class. The pattern is copied from Hierarchical-Localization.

**PyTorch 2.6 changed `torch.load`'s default to `weights_only=True`**. `weights_only=True` only unpickles tensors and plain containers and rejects arbitrary classes (https://dev-discuss.pytorch.org/t/bc-breaking-change-torch-load-is-being-flipped-to-use-weights-only-true-by-default-in-the-nightlies-after-137602/2573).

**DIR's checkpoint loads only with `weights_only=False`.**

**dirtorch's `load_model` calls `torch.load` with no `weights_only` argument** (vendored/dirtorch/utils/common.py:121). The only way to get legacy behavior from `load_model` is to monkey-patch `torch.load` for the duration of the load and restore `torch.load` after.

### Parameter freezing (`_freeze`)

**`_freeze` marks every parameter as not requiring grad, so forward passes produce tensors with `requires_grad=False` regardless of the ambient grad-mode flag.** `torch.set_grad_enabled` / `no_grad` / `inference_mode` are all thread-local. These models are invoked from asyncio executor threads. The main-thread flag does not apply in those threads.

## See also

- `packages/python/core/src/placeframe_core/model_wrappers.py` and `lightglue.py` — the typed seam over the three model callables.
- `images/neural-networks-base/Dockerfile` — `TORCH_HOME` and the `preload` import that embeds model weights into an image layer.
