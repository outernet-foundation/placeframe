# images/localizer/

## What this is

The localizer is a Litestar ASGI service that answers `POST /localization`. Given a query image and one or more target reconstruction IDs, the localizer returns each camera's 6-DOF pose in the target reconstruction's coordinate frame. The localizer also returns a calibrated confidence pair. The 6x6 covariance tables appear on the reply only under opt-in diagnostics. A request carrying `vio_pose` takes the tracked path and round-trips an opaque state bundle. A request without the pose takes the single-frame path. The phone client calls the localizer only through `images/api/`. `images/api/` proxies the requests via the generated `placeframe_localizer_client`.

## Constraints

- **Determinism: seeds are fixed per request. Full determinism is deliberately off.** The localizer leaves `cudnn.deterministic` and `CUBLAS_WORKSPACE_CONFIG` off. The 10–30% latency cost of the two settings outweighs the residual non-determinism. The residual non-determinism is below the discrete inlier-set threshold that any cache-key consumer cares about. The seed contract exists so that `localization_evaluations` cache rows are reproducible against a given image.
- **Database descriptors are OPQ + PQ compressed. Query descriptors are not.** OPQ + PQ shrinks per-image descriptor storage by ~30x with a precision floor. LightGlue tolerates the precision floor well in the asymmetric q->db direction.
- **`sigma_meas = alpha * pnp_covariance + beta * I_6` rather than confidence-scaled covariance.** PnP's analytic inverse-Hessian covariance reports ~1e-6 variance (sub-mm). The reported variance is far tighter than the actual SE(3) error spread. The Bayesian filter's innovation gate rejected an earlier `sigma_meas = pnp_cov / tight^2` formula on nearly every measurement.
- **`torch_ops.py`'s per-rank @overload wrappers.** Per-rank @overload sets are required because PEP 646's `TypeVarTuple` doesn't allow per-element bounds.
- **Per-stage timing: each GPU-bound stage ends with `cuda.synchronize()`.** CUDA kernels are async, so the `cuda.synchronize()` call attributes a stage's true wall time rather than just kernel-launch.
- **Every requested reconstruction yields exactly one entry.** A gate refusal returns a null entry that keeps the metrics. A PnP failure returns a null entry without metrics. 422 means malformed request only.
- **Every reply entry carries a `state_bundle`, null entries included.**
- **The tracked path requires exactly one reconstruction id.** A request carrying `vio_pose` and an id count other than one fails with 422.
- **Optional JSON request parts are typed `Json[T | None]`, never `Json[T] | None`.** Pydantic drops the `Json` marker through a plain union, so the multipart `application/json` encoding hint is lost. Absent parts never invoke validators, so no absent-part guard exists.
- **The state bundle is untrusted input.** `decode_bundle` treats any malformed, over-cap, wrong-version, or wrong-map bundle as no history. A garbage bundle never becomes a 422 or a 500.
- **The bundle caps are coupled.** The 262144 decoded bytes must hold 8 hypotheses of tracker state plus 2000 correspondence pairs under the wire encoding. Retune one cap and check the other.
- **`localize_frame` in `localize.py` is the tracked path's entry point.** The degenerate interior runs the ungated one-shot stages, so the winner is the PnP pose whenever PnP succeeds. The updated bundle is a fresh seed and the estimate is None, because no fit exists.
- **`localize.py` holds the one-shot and tracked math with no HTTP, DB, or S3 inside.** `localize_image_against_reconstruction` and `localize_frame` run the same feature, retrieval, and matching stages, then diverge. `main.py` owns request parsing, map loading, and reply construction. The constraint keeps the math module liftable for the native port.
- **The echoed `calibration_estimate` is untrusted input.** A garbage echo becomes no estimate, never a 422. The validator clamps `sample_count` to [0, 10**9]. The reply estimate is the interior estimate when one exists, else the validated echo.
- **The `diagnostics` level strips every reply entry's metrics, on both paths.** `none` (the default) removes the two 6x6 tables and the hypothesis bookkeeping. `summary` removes only the tables. `full` keeps everything. `fit-calibration` requests `full` because the sigma_meas fit consumes `pnp_covariance`.

## See also

- `images/AGENTS.md` — stack-level debugging gotchas.
- `packages/python/core/AGENTS.md` — the map/query artifact contract and the `"placeholder"` calibration sentinel.
- `scripts/src/scripts/fit_calibration.py` — produces `images/localizer/calibration/global.json`.
- [`stack-lifecycle`](https://github.com/outernet-foundation/stack-lifecycle)'s `context_sha.py` — `compute_service_shas` derives `LOCALIZER_SHA` from the localizer's build context.
- `images/api/src/routers/localization.py` — the only caller (`map_id -> reconstruction_id` indirection, world-pose composition).
