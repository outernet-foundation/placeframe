# images/localizer/

## What this is

The localizer is a Litestar ASGI service that answers `POST /localization`. Given a query image and one or more target reconstruction IDs, the localizer returns each camera's 6-DOF pose in the target reconstruction's coordinate frame. The localizer also returns a calibrated confidence pair and a 6x6 measurement covariance for the downstream Bayesian filter. The phone client calls the localizer only through `images/api/`. `images/api/` proxies the requests via the generated `placeframe_localizer_client`.

## Constraints

- **Determinism: seeds are fixed per request. Full determinism is deliberately off.** The localizer leaves `cudnn.deterministic` and `CUBLAS_WORKSPACE_CONFIG` off. The 10–30% latency cost of the two settings outweighs the residual non-determinism. The residual non-determinism is below the discrete inlier-set threshold that any cache-key consumer cares about. The seed contract exists so that `localization_evaluations` cache rows are reproducible against a given image.
- **Database descriptors are OPQ + PQ compressed. Query descriptors are not.** OPQ + PQ shrinks per-image descriptor storage by ~30x with a precision floor. LightGlue tolerates the precision floor well in the asymmetric q->db direction.
- **`sigma_meas = alpha * pnp_covariance + beta * I_6` rather than confidence-scaled covariance.** PnP's analytic inverse-Hessian covariance reports ~1e-6 variance (sub-mm). The reported variance is far tighter than the actual SE(3) error spread. The Bayesian filter's innovation gate rejected an earlier `sigma_meas = pnp_cov / tight^2` formula on nearly every measurement.
- **`torch_ops.py`'s per-rank @overload wrappers.** Per-rank @overload sets are required because PEP 646's `TypeVarTuple` doesn't allow per-element bounds.
- **Per-stage timing: each GPU-bound stage ends with `cuda.synchronize()`.** CUDA kernels are async, so the `cuda.synchronize()` call attributes a stage's true wall time rather than just kernel-launch.

## See also

- `images/AGENTS.md` — stack-level debugging gotchas.
- `packages/python/core/AGENTS.md` — the map/query artifact contract and the `"placeholder"` calibration sentinel.
- `scripts/src/scripts/fit_calibration.py` — produces `images/localizer/calibration/global.json`.
- [`stack-lifecycle`](https://github.com/outernet-foundation/stack-lifecycle)'s `context_sha.py` — `compute_service_shas` derives `LOCALIZER_SHA` from the localizer's build context.
- `images/api/src/routers/localization.py` — the only caller (`map_id -> reconstruction_id` indirection, world-pose composition).
