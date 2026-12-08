# images/localizer/

## What this is

A Litestar ASGI service that answers `POST /localization`: given a query image plus one or more target reconstruction IDs, it returns each camera's 6-DOF pose in that reconstruction's coordinate frame, with a calibrated confidence pair and a 6x6 measurement covariance for the downstream Bayesian filter; the phone client reaches it only through `images/api/`, which proxies via the generated `placeframe_localizer_client`.

## Constraints

**Determinism: seeds are fixed per request, full determinism is deliberately off.** The seed contract exists so `localization_evaluations` cache rows are reproducible against a given image.

**Database descriptors are OPQ + PQ compressed, query descriptors are not.** OPQ + PQ shrinks per-image descriptor storage by ~30x with a precision floor that LightGlue tolerates well in the asymmetric q->db direction.

**`sigma_meas = alpha * pnp_covariance + beta * I_6` rather than confidence-scaled covariance.** PnP's analytic inverse-Hessian covariance reports ~1e-6 variance (sub-mm) — wildly tighter than the actual SE(3) error spread. An earlier `sigma_meas = pnp_cov / tight^2` formula was rejected by the Bayesian filter's innovation gate on nearly every measurement.

**`torch_ops.py`'s per-rank @overload wrappers.** Per-rank @overload sets are required because PEP 646's `TypeVarTuple` doesn't admit per-element bounds.

## See also

- `images/AGENTS.md` — stack-level debugging gotchas.
- `packages/python/core/AGENTS.md` — the map/query artifact contract and the `"placeholder"` calibration sentinel.
- `scripts/src/scripts/fit_calibration.py` — produces `images/localizer/calibration/global.json`.
- [`stack-lifecycle`](https://github.com/outernet-foundation/stack-lifecycle)'s `context_sha.py` — `compute_service_shas` derives `LOCALIZER_SHA` from the localizer's build context.
- `images/api/src/routers/localization.py` — the only caller (`map_id -> reconstruction_id` indirection, world-pose composition).
