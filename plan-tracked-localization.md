# Plan: Tracked localization on the stateless localize endpoint — the architectural shell

Sequences the architectural phase of `adr-tracked-localization.md` (locked): the wire contract, the state container, the module boundary with a degenerate interior, the courier client, and the client filter's death. The implementation phase — the tracker, candidate generation, and the calibration fit — is a second party's work inside the boundary, driven by the ADR, outside this plan's mechanics (see Hand-off). The ADR is the design authority; this plan is the sequencing authority. A phase that finds a code-versus-ADR contradiction or an unexecutable step stops and surfaces it; design fixes land in an ADR session first.

The degenerate intermediate is ADR-sanctioned, not a deviation: the module boundary (settled design 2) exists so the interior can be replaced; the tracked path's gate refuses nothing (settled design 5); presence branching (settled design 9) routes pose-carrying requests to the tracked path; the no-history fallback (settled design 3) runs every request; the placeholder regime produces fixes (settled design 17).

## Status

| Phase | Status | Completed | SHA |
|---|---|---|---|
| 1 | done | 2026-12-16 | 3d1c54bc4d0694404a4be5de131d18c34110bb1a |
| 2 | done | 2026-12-16 | 11f761aac52e7ad85dfee769f2909eca41421320 |
| 3 | done | 2026-12-16 | 374d645bb5e0511a92b48341b9254b49a5b81fab |
| 4 | done | 2026-12-16 | cf2c181a07aa287ba576195194cf3ccb4aa15571 |
| 5a | done | 2026-12-16 | b27589c54e9147f7aaa2a298596efe9c7b8fb86c |
| 5b | done | 2026-12-16 | 1f4ae848948c61537ab2eeaa9e9bcb24679b63ab |
| 5c | done | 2026-12-16 | a825cb623b76c346eb415aacdd5269f475f0dd2e |
| 6 | done | 2026-12-16 | 32593ca875e5eca901e6005a8699a8cd58c390bb |
| 7 | done | 2026-12-16 | 6e195ebd56453e7a172ddc473aed214feb42fbbd |
| 8 | done | 2026-12-16 | 9d6060dfca5d04f4f827988b6fe25f667b5a8a3b |
| 9 | done | 2026-12-17 | 10a4bf5f8684927515df94289d4f39bbcb3018fc |
| 10 | done | 2026-12-17 | b461ea0208d9dd37e96f18b7956ce4a42008e4de |
| 11 | done | 2026-12-17 | bae87ce550d2aa39a3e0925873bffeb367037df1 |
| 12 | done | 2026-12-17 | 79e4b15973bccef44ac846177e7761fde1fbfd09 |
| 13 | done | 2026-12-17 | 01c95983729531bdd9aefca4ace5bfc1ffdd3d33 |

## Session mechanics

- Entry: the tree is clean on branch `aura-port-2` at the repo root `/workspace/placeframe`. A dirty tree stops the session.
- Execute exactly one phase as written. Never run two phases in one session, never reorder, never re-run a done phase.
- Partial phases: stop at a clean commit boundary, mark the phase `in progress` with a one-line resume note in the status table, commit the plan update, yield. The next session resumes from that step.
- Commits: one logical step per commit. Prose and code never share a commit. Regenerated client artifacts stand alone in their own commit with the message exactly `Run generate-clients`. Subjects under 72 characters, no body, no trailers. Never push; the operator pushes.
- Yield: run the phase's verification block, set the phase `done` with the date and `git rev-parse HEAD` in the status table, commit the plan update, then yield with a summary listing every error encountered and how it was resolved.
- Scoped check inside the C# coherence bracket: `uv run --locked preflight-python` from the repo root (ruff, basedpyright, pytest, deptry; syncs the workspace with the cpu extra). C# files: `dotnet csharpier format` on every touched file before committing.
- Full battery: `uv run --locked scripts/preflight.py` from the repo root. Running individual checks does not catch failures in the other checks. Docker and postgres are required; `boatyard.values.yaml` is pre-mounted with real credentials and must not be overwritten; never run bare `docker compose`.
- Codegen sequence: `uv run lock-python` precedes `generate-clients`; run `uv run generate-clients --config openapi-client-codegen.yaml` from the repo root after any route or schema change. If the localizer spec dump fails on a missing torch import, sync with `uv sync --all-packages --extra cuda` from the repo root first, then re-run `lock-python` and `generate-clients`.
- Never edit `ruff.base.toml`.

## Coherence brackets

- Python: no bracket. The python battery is green at every phase boundary.
- C#: phases 1 through 12 are inside one coherence bracket. The generated C# client (`packages/generated/csharp/api-client/src/PlaceframeApiClient`, consumed by the Unity harness via the `org.outernet.placeframe.apiclient` file dependency) changes ahead of the Unity package, so `packages/unity/Placeframe/Assets/Package/` does not compile inside the bracket. Scoped checks inside: `preflight-python` plus `dotnet csharpier format` on touched C# files. The authoritative Unity compile gate is CI's `compile-check-unity`, which runs when the operator pushes; a phase session never pushes. The bracket closes at phase 13.
- The Unity editor binary is never invoked directly; Unity tests and compile run only through CI or unity-devkit verbs, neither of which a phase session runs.

## Phase 1 — `CameraConfig` rename and distortion fields

**Goal:** the single flat camera vocabulary on the wire, per the ADR's settled design 15.

**ADR citations:** `adr-tracked-localization.md` settled design 15; `adr-system-architecture.md` law 5.

**Steps:**

1. Rename `PinholeCameraConfig` to `CameraConfig` in `packages/python/core/src/placeframe_core/camera_config.py`. Keep the module name.
2. Add fields `k1: float = 0.0`, `k2: float = 0.0`, `p1: float = 0.0`, `p2: float = 0.0` after `cy`.
3. `canonicalize_intrinsics` in `packages/python/core/src/placeframe_core/image_preprocess.py` returns `width, height, fx, fy, cx, cy, k1, k2, p1, p2`, passing the distortion values through unchanged (COLMAP's normalized distortion is resolution-invariant).
4. Update every importer of the old name: `image_preprocess.py`, `capture_session_manifest.py`, `images/localizer/src/main.py`, `images/localizer/src/localize.py`, `images/api/src/routers/localization.py`, `images/reconstructor/src/reconstructor/stages/prepare_capture.py`, `scripts/src/scripts/fit_calibration.py`, and the reconstructor tests.
5. Where a COLMAP camera is constructed from the intrinsics (`localize.py` PnP, `prepare_capture.py` mapper), select `model="PINHOLE"` with `fx, fy, cx, cy` when all four distortion values are zero, else `model="OPENCV"` with all eight params.
6. Add `packages/python/core/tests/test_camera_config.py`: a payload without distortion keys validates with zeros; a payload with distortion round-trips; `canonicalize_intrinsics` scales intrinsics and passes distortion through.
7. Run the codegen sequence (see Session mechanics), then update `images/api/src/routers/localization.py` imports to the regenerated client model name (`CameraConfig` in `placeframe_localizer_client`).

**Verification:** `uv run --locked preflight-python` green; `git status --porcelain -- packages/generated` clean after the regen commit.

**Commits:** the core rename and importers as one code commit; the regen as `Run generate-clients`.

## Phase 2 — estimate, diagnostics level, and optional metrics tables

**Goal:** the wire types the envelope consumes: the typed calibration estimate, the diagnostics request vocabulary, and metrics whose 6x6 tables are opt-in.

**ADR citations:** settled designs 11 and 12; `adr-system-architecture.md` law 2.

**Steps:**

1. New `packages/python/core/src/placeframe_core/calibration_estimate.py`: `CalibrationEstimate(BaseModel)` with `camera_config: CameraConfig`, `head_from_camera_pose: Transform` (from `placeframe_core.transform`), `held_out_residual: float | None = None`, `sample_count: int = 0`.
2. New `packages/python/core/src/placeframe_core/diagnostics.py`: `DiagnosticLevel(str, Enum)` with `NONE = "none"`, `SUMMARY = "summary"`, `FULL = "full"`.
3. `LocalizationMetrics` in `packages/python/core/src/placeframe_core/localization_metrics.py`: `measurement_covariance` and `pnp_covariance` become `list[list[float]] | None = None`; add `hypothesis_count: int | None = None` and `hypothesis_probability: float | None = None` (null on every reply until the implementation phase populates them).
4. Fix in-repo typing fallout (battery reports it); `build_localization_metrics` keeps setting both tables and the scalar metrics unconditionally.
5. Run the codegen sequence (both services' specs change through `LocalizationMetrics`).

**Verification:** `preflight-python` green; generated output committed.

**Commits:** the core type changes as one code commit; the regen as `Run generate-clients`.

## Phase 3 — blob envelope and the state hand-off contract

**Goal:** the round-tripped state bundle's outer law — encoding, caps, fallback — and `state.py` as the schema the implementation phase inherits.

**ADR citations:** settled designs 3, 6, and 16; `adr-system-architecture.md` laws 1 and 2.

**Steps:**

1. New package `images/localizer/src/tracked/` with `state.py`. The package imports no torch, no HTTP, no DB, no S3 (settled design 2's module boundary).
2. `state.py` defines `TrackedState(BaseModel)`: `schema_version: int = 1`, `reconstruction_id: UUID`, `last_request_epoch_seconds: float`, `tracker: TrackerState`, `history: CorrespondenceHistory`. `TrackerState`: `hypotheses: list[HypothesisState]`, `unknown: float`, `last_reported_pose_translation: list[float] | None`, `last_reported_pose_rotation_rotvec: list[float] | None`, `gap_end_epoch_seconds: float | None`, counters `agreed`, `disagreed`, `jumps`, `switches`, `held` (ints). `HypothesisState`: `alignment_translation: list[float]` (3), `alignment_rotation_rotvec: list[float]` (3), `variance: float`, `probability: float`, `fixes: int`, `streak: int`, `strongest: float`, `last_fix_epoch_seconds: float | None`, `reanchoring: bool`. `CorrespondenceHistory`: `frames: list[HistoryFrame]`, `pairs: list[list[float]]` (each `[u, v, x, y, z]`), `last_fit_pair_count: int = 0`. `HistoryFrame`: `head_pose_translation: list[float]`, `head_pose_rotation_rotvec: list[float]`, `width: int`, `height: int`, `pair_count: int`. This schema is the hand-off contract: its content categories and caps are ADR-lawed; interior evolution is the implementer's and costs zero wire surgery, because the client never sees inside.
3. `Settings` in `images/localizer/src/settings.py` gains `state_bundle_max_bytes: int = 262144`, `max_hypotheses: int = 8`, `max_correspondence_pairs: int = 2000`.
4. `state.py` functions: `decode_bundle(raw: str | None, reconstruction_id: UUID, settings) -> TrackedState | None` — base64-decode, length-cap the decoded bytes at `state_bundle_max_bytes`, pydantic-parse, check invariants (`schema_version == 1`, `reconstruction_id` matches else treat as no history, list lengths within `max_hypotheses` and `max_correspondence_pairs`, floats finite); any failure logs at Info and returns `None`, never raises. `encode_seed(reconstruction_id: UUID, settings) -> str` — a fresh `TrackedState` with empty tracker and history, serialized and base64-encoded; assert the result is within the byte cap. Decode-side validation is untrusted-input law and stays architectural; encode-side pruning of live state is the implementation phase's (the seed never needs it).
5. `images/localizer/tests/test_state.py`: round-trip of a seed; garbage bytes, wrong version, wrong map id, oversized lists, non-finite floats each yield `None`; the seed encodes well under the byte cap.

**Verification:** `preflight-python` green. No codegen (nothing on the wire yet).

**Commits:** the blob module and tests as one code commit.

## Phase 4 — module boundary and the degenerate interior

**Goal:** the pure-function boundary with the end-state contract, implemented degenerately: one-shot localization, ungated, seed blob in and out.

**ADR citations:** settled designs 2, 5, 9, and 17.

**Steps:**

1. Refactor `localize_image_against_reconstruction` in `images/localizer/src/localize.py` to return `(transform | None, metrics | None)` instead of raising `LocalizationError`: PnP success returns the pose and metrics; "no matching keypoints" and "pose estimation failed" return `(None, None)`. Move the confidence-gate comparison out of the pipeline into the endpoint layer (the metrics carry the confidences; the calibration artifact holds the mins).
2. New `images/localizer/src/tracked/__init__.py` exposing the boundary function `localize_frame(...)`: inputs `map`, `camera_config`, `axis_convention`, `image_bytes`, `vio_pose: Transform | None`, `bundle: TrackedState | None`; outputs `winner: Transform | None`, `metrics: LocalizationMetrics | None`, `updated_bundle: TrackedState`, `estimate: CalibrationEstimate | None`. Pure functions, explicit data in and out, no HTTP, no DB, no S3 inside. This signature is the implementation phase's contract; it does not change again.
3. The degenerate interior of `localize_frame`: run the one-shot pipeline against the map, ungated — whenever PnP succeeds the winner is that pose, the gate's verdict rides the metrics (confidences), nothing is refused (settled design 5); the `vio_pose` input is accepted and unconsumed (the contract carries it; no tracker exists to read it yet); `updated_bundle` is a fresh seed `TrackedState` for the map (the degenerate tracker's state is always no-history); `estimate` is the validated echo passed through (no fit exists, so a fresh request yields `None`).
4. `images/localizer/tests/test_degenerate_interior.py`: the boundary contract holds (seed bundle out, echo passthrough); a gate-refusing PnP result still returns the winner pose with its metrics; a PnP failure returns `(None, None)` with a seed bundle.

**Verification:** `preflight-python` green. No codegen.

**Commits:** the pipeline refactor and the boundary module as one code commit.

## Phase 5a — request fields, grown entry, single-frame arm

**Goal:** the grown request/response envelope shapes and the pose-absent arm of the presence-branched `/localization` endpoint.

**ADR citations:** settled designs 3, 9, 10, and 13.

**Steps:**

1. `LocalizationRequest` in `images/localizer/src/main.py` gains `vio_pose: Annotated[Json[Transform | None], BeforeValidator(multipart_json)]`, `state_bundle: str | None = None`, `calibration_estimate: Annotated[Json[CalibrationEstimate | None], BeforeValidator(multipart_json)]`, `diagnostics: DiagnosticLevel | None = None`. Type optional JSON parts as `Json[T | None]`, never `Json[T] | None` — pydantic drops the Json marker through a plain union and the multipart `application/json` encoding hint is lost. No absent-part guard is needed: absent parts never invoke validators. The VIO pose is the head pose in the client's Unity world at the image's capture instant, in the request's `axis_convention`; in this phase it is validated and forwarded only — the degenerate interior ignores it.
2. `Localization` in `images/localizer/src/schemas.py` becomes the grown entry: `id: UUID`, `transform: Transform | None = None`, `metrics: LocalizationMetrics | None = None`, `state_bundle: str`, `calibration_estimate: CalibrationEstimate | None = None`. The bundle always returns, including on null entries; the single-frame arm returns a fresh seed bundle per entry (uniform shape).
3. The single-frame arm (pose absent): the confidence gate applies here — a gate refusal becomes a null entry carrying the metrics; every other failure becomes a null entry; 422 means malformed request only (litestar's own validation). Every requested reconstruction yields exactly one entry. The old 422-on-no-localizations behavior is deleted.
4. Repair the api fallout the regen forces: `images/api/src/routers/localization.py` composes only non-null client entries (a minimal guard; phase 6 reworks the surface).
5. `images/localizer/tests/test_endpoint_surface.py` (with a `conftest.py` CODEGEN import guard if needed): branch selection by pose absence; null-entry metrics present when PnP ran; the bundle always present.
6. Run the codegen sequence (the localizer spec changes; python client only).

**Verification:** `preflight-python` green; the localizer suite (`pytest images/localizer/tests`) green; regen committed.

**Commits:** the surface change and tests as one code commit; the api guard as its own code commit; the regen as `Run generate-clients`.

## Phase 5b — the tracked arm

**Goal:** the pose-present arm: bundle decode with the fallback law, the single-map cap, ignored pipeline parameters, the returned bundle.

**ADR citations:** settled designs 3, 7, and 13.

**Steps:**

1. `state.py` gains `encode_state(state: TrackedState, settings) -> str` — serialize and base64-encode any `TrackedState`; `encode_seed` delegates to it.
2. The tracked arm (pose present): `state_bundle` decodes via `decode_bundle` — garbage, wrong map, wrong version, or a missing blob all fall back to no history, never a 422 and never a 500 (settled design 3). An id count other than exactly one on the tracked arm is a malformed request (422, settled design 7 — zero ids fails the same 422 as two). `retrieval_top_k` and `ransac_threshold` are ignored on the tracked arm, never forwarded (settled design 13).
3. The tracked arm calls `tracked/localize_frame.py::localize_frame` and returns its winner and metrics in the grown entry, with the updated bundle serialized via `encode_state`.
4. Extend `images/localizer/tests/test_endpoint_surface.py`: garbage bundle falls back without a 500; the single-map cap 422s on both zero and two ids; the tracked arm's pipeline parameters are not forwarded.

**Verification:** `preflight-python` green; the localizer suite green. No codegen (no wire change beyond 5a's).

**Commits:** the tracked arm and tests as one code commit.

## Phase 5c — estimate echo, diagnostics levels, AGENTS fold

**Goal:** the estimate echo validation, the diagnostics stripping levels, and the localizer AGENTS.md fold.

**ADR citations:** settled designs 11 and 12.

**Steps:**

1. Estimate echo validation: parse the echoed estimate leniently at the field level — a typed field would 422 garbage echoes, violating settled design 12's garbage-becomes-no-estimate law — and clamp `sample_count` to `[0, 10**9]` (settled design 12). The response estimate is the tracked arm's interior estimate when one exists, else the validated echo passed through; nothing populates it until the implementation phase's fit exists.
2. Diagnostics: `none` (default) strips `measurement_covariance`, `pnp_covariance`, and the hypothesis bookkeeping from the entry metrics; `summary` strips only the two tables; `full` keeps everything. Strip with `model_copy(update={field: None})` — pydantic 2.14.0 has no `model_copy(exclude=...)` — never by mutating.
3. Extend `images/localizer/tests/test_endpoint_surface.py`: the diagnostics levels; estimate passthrough and the garbage-echo fallback.
4. Fold into `images/localizer/AGENTS.md`: the blob validation law and caps, the null convention (422 = malformed only), the single-map cap, and the module boundary's status — `tracked/localize_frame` is the implementation phase's contract, its degenerate interior is the starting point to replace.

**Verification:** `preflight-python` green; the localizer suite green.

**Commits:** the echo and diagnostics changes with tests as one code commit; the AGENTS.md fold as its own prose commit.

## Phase 6 — api edge forwarding

**Goal:** the api's grown envelope: optional tracked fields forwarded, binary per-map outcomes, opaque bundle courier.

**ADR citations:** settled designs 9, 10, and 12; `adr-system-architecture.md` law 2.

**Steps:**

1. `LocalizationRequest` in `images/api/src/routers/localization.py` gains the same four optional fields as the localizer's (`vio_pose`, `state_bundle`, `calibration_estimate`, `diagnostics`).
2. The handler forwards all four to the localizer through `placeframe_localizer_client`, opaquely for the bundle. Add the edge cap: a `state_bundle` longer than 349526 base64 characters is a malformed request (422).
3. `MapLocalization` becomes the grown entry: `camera_from_map_transform: Transform | None = None`, `map_transform: Transform | None = None` (both null together when the localizer's entry transform is null), `metrics: LocalizationMetrics | None = None`, `state_bundle: str`, `calibration_estimate: CalibrationEstimate | None = None`. Every requested map id yields exactly one entry.
4. The localizer's 422 still maps to the api's 422 (malformed only); the 503 path is unchanged.
5. Fix in-repo fallout: `scripts/src/scripts/fit_calibration.py` reads nullable `metrics` fields and no longer receives 422 on gate refusals — update its failure recording to null entries.
6. Extend `images/api/tests/test_localization_router.py`: null-entry composition, the bundle cap, estimate passthrough.
7. Run the codegen sequence (python, csharp, and typescript-fetch clients).

**Verification:** `preflight-python` green; regen committed.

**Commits:** the api change, fallout fixes, and tests as one code commit; the regen as `Run generate-clients`.

## Phase 7 — Unity adopts `CameraConfig`

**Goal:** the Unity package compiles against the regenerated client.

**ADR citations:** settled design 15.

**Steps:**

1. Update every `PinholeCameraConfig` reference in `packages/unity/Placeframe/Assets/Package/` to the regenerated `CameraConfig` (ICameraProvider, the three providers and their components, CaptureManager, LocalCapture, VisualPositioningSystem, MathUtil, the editor tests). The four distortion fields are optional properties; no constructor call changes.
2. `dotnet csharpier format` on every touched file.
3. The Unity compile gate is CI-side (the bracket declaration); this phase's in-sandbox check is csharpier plus the phase agent's read-through of every touched file for API drift beyond the rename.

**Verification:** csharpier clean; `preflight-python` green (untouched but confirms the tree).

**Commits:** the rename adoption as one code commit.

## Phase 8 — `CameraFrame` head pose and ARFoundation pairing

**Goal:** capture-instant pairing on ARFoundation and the head pose on the wire's carrier struct.

**ADR citations:** settled design 14; problem statement item 2.

**Steps:**

1. `CameraFrame` in `ICameraProvider.cs` gains `HeadTranslationUnityWorld` and `HeadRotationUnityWorld`: the head pose in Unity world at the image's capture instant.
2. `AndroidXRCameraProvider` fills the head fields with the interpolated buffer pose (pre-composition); the camera fields are unchanged.
3. `ARFoundationCameraProvider`: add a timestamped head-pose ring buffer mirroring `AndroidXRCameraProvider`'s `HeadPoseBuffer` (512 capacity, implausible-jump invalidation). On Android, stamp samples with `SystemClock.elapsedRealtimeNanos` and pair at `ARCameraFrameEventArgs.timestampNs` (the same clock domain); drop frames the buffer does not bracket. Outside Android (editor), pair at event-receipt time and log the degraded pairing once per session. The pose source is the AR Camera transform (head and camera coincide on phone-class ARCore devices; the ADR's calibration target is AndroidXR, which pairs exactly).
4. Extend `ARFoundationCameraProviderTests` and `AndroidXRCameraProviderTests` for the new fields and the buffer behavior.

**Verification:** csharpier clean on touched files; `preflight-python` green.

**Commits:** the struct change and ARFoundation pairing as one code commit; tests with it.

## Phase 9 — MagicLeap pairing

**Goal:** the pose read at the frame event, not after the JPEG encode.

**ADR citations:** settled design 14.

**Steps:**

1. `MagicLeapCameraProvider`: capture `Camera.main`'s pose inside the `onFrameReceived` handler (before the threadpool JPEG encode) and emit it as the head fields; keep the native frame timestamp with the frame through the C# boundary and log it beside the pairing for diagnostics.
2. The code is `#if OUTERNET_MAGIC_LEAP`-gated; the in-sandbox check is csharpier plus read-through; the compile gate is CI-side.

**Verification:** csharpier clean; `preflight-python` green.

**Commits:** the MagicLeap pairing as one code commit.

## Phase 10 — the facade becomes the bundle courier

**Goal:** request-side courier, response-side blind application, and VIO dead-reckoning between replies.

**ADR citations:** settled designs 3, 10, and 11; `adr-system-architecture.md` laws 1, 2, and 6.

**Steps:**

1. `VisualPositioningSystem.Localize` sends, beside today's fields: `vio_pose` (the frame's head pose as a `Transform`), `state_bundle` (the held bytes), `calibration_estimate` (the held estimate), `diagnostics` (the level from a new static `DiagnosticsLevel` toggle). The client's whole bundle relationship is hold, echo, discard on restart (settled design 3): drop the held bundle in `Initialize` and `StopLocalizing`.
2. Response handling: store the returned `state_bundle`; take the first entry (single-map client; the `TODO: Handle multiple results` comment dies with this).
3. Winner application, blind: copy `RelocalizationFilter.ComputeAlignmentFromResult` (`RelocalizationFilter.cs:312`) into the facade as a private method and apply it directly — no Kalman update, no innovation gate, no covariance. The composition is camera-anchored: `R_unityFromMap = R_unityCamera(frame) @ R_cameraFromMap(response)`; `t_unityFromMap = t_unityCamera(frame) - R_unityFromMap @ t_mapFromCamera`, so the published alignment places the camera at its VIO-reported Unity-world position. The capture-instant pairing (phase 8) is what makes the frame pose exact for the response pose.
4. Anchor: copy `RelocalizationFilter.MapTransformUnityBasis` (`RelocalizationFilter.cs:117`) into the facade; track the per-map anchor exactly as the facade does today.
5. Publish `EcefToUnityWorldTransform = alignmentCurrent @ anchorMapFromEcef`, and hold it constant between replies: the alignment maps the camera's map pose to its Unity pose at the accepted instant, and it stays correct while VIO carries the camera — this held-alignment behavior is the VIO dead-reckoning. Do not recompose per frame with the live camera pose: composing live VIO against the stale map pose would drag the world with the camera.
6. A null entry sets the lost state while the held alignment and slew continue: lost when localizing and (seconds since the last accepted reply > 5, or more than 5 consecutive null replies) — both named constants replacing the rejection-count lockup.
7. Slew as presentation: on an accepted reply, snap when it is the first accept or the alignment shift exceeds a named constant (1 meter or 10 degrees), else slew from the current to the new alignment over `SlewDurationSeconds` with the existing smooth-step interpolation (copy `TickSlew`'s interpolation; drop its covariance inputs). A per-update tick advances only the slew.
8. Metrics: `LastReceivedMetrics` from the applied entry (or the null entry's metrics); `OnMetricsReceived` unchanged.
9. Update `LocalizeExceptionClassificationTests` (422 now means malformed only; gate refusals arrive as null entries).

**Verification:** csharpier clean; `preflight-python` green.

**Commits:** the courier rework as one code commit; test updates with it.

## Phase 11 — the client filter dies

**Goal:** the client-side Kalman fusion deleted; presentation smoothing survives as presentation.

**ADR citations:** settled design 11.

**Steps:**

1. Delete `RelocalizationFilter.cs` and `RelocalizationFilterTests.cs` (phase 10 already copied the two methods that survive).
2. Slim `FilterHealth`: keep `LocalizationLost`, `LocalizerUnavailable`, `RetryAfterSeconds`, `MostRecentMetrics`. Delete `ConsecutiveRejections`, `LastRejectionReason`, `LastInnovationMahalanobisSquared`, `CurrentUncertainty`, `BypassInnovationGate`, `BypassKalman`.
3. Remove the now-dead MathNet.Numerics dependency: the `Placeframe.Core.asmdef` reference, `Assets/packages.config` entry, `Assets/Packages/MathNet.Numerics.*`, and the `org.nuget.mathnet.numerics` manifest entry — after `rg MathNet` over the package confirms no other user.
4. `dotnet csharpier format` on every touched file.

**Verification:** csharpier clean; `preflight-python` green.

**Commits:** the filter deletion and health slimming as one code commit; the dependency removal as its own code commit.

## Phase 12 — estimate adoption and the diagnostics toggle

**Goal:** the client persists, echoes, and applies the calibration estimate; diagnostics is runtime-toggleable. Dormant but wired: the server produces no estimate until the implementation phase's fit exists.

**ADR citations:** settled design 12; `adr-system-architecture.md` law 6.

**Steps:**

1. The facade holds the estimate: persist adopted estimates to `PlayerPrefs` under `placeframe.calibration-estimate` (JSON of `CalibrationEstimate`); load on `Initialize`; echo the held copy on every request.
2. Adoption gate (named constants, client policy per settled design 12): adopt when `sample_count >= 500` and `held_out_residual is not None and <= 1.5` pixels; expose `OnCalibrationEstimateReceived` and a getter so the app can recompose its provider's out-of-band head-from-camera pose.
3. Application: when an estimate is held, the per-query config sends the estimate's `fx, fy, cx, cy, k1, k2` merged into the provider's live `CameraConfig` (the provider keeps authority over `width`, `height`, `orientation`, which vary at runtime).
4. Expose the `DiagnosticsLevel` static the facade reads (phase 10) so the debug dialog can toggle it at runtime.
5. Editor tests: persistence round-trip, the adoption gate, the config merge.

**Verification:** csharpier clean; `preflight-python` green.

**Commits:** the estimate adoption and toggle as one code commit; tests with it.

## Phase 13 — bracket close and hand-off

**Goal:** the full battery green, the docs carrying the shell's hardened truth, and the hand-off to the implementation phase recorded.

**ADR citations:** Consequences section of `adr-tracked-localization.md`.

**Steps:**

1. Run `uv run --locked scripts/preflight.py` from the repo root and fix every failure it reports.
2. Verify every subsystem doc touched by the plan carries the hardened law and nothing stale: `images/localizer/AGENTS.md`, `packages/python/core/AGENTS.md`, `packages/unity/Placeframe/AGENTS.md` (the envelope facts, the null convention, the module boundary, the pairing invariant, the estimate policy).
3. Report in the yield: the Unity compile gate (`compile-check-unity`) has not run in-sandbox — the operator pushes the branch to run it; the calibration artifact `images/localizer/calibration/global.json` already carries the `placeholder` sentinel, so the LOCALIZER_SHA change needs no artifact action; the implementation phase inherits per the Hand-off section below; the ADR and this plan are expunged from branch history before the final merge (operator landing step, after the implementation phase lands); consumers repin and the server deploys last.

**Verification:** `scripts/preflight.py` exits clean.

**Commits:** fallout fixes as code commits; doc folds as prose commits; the plan's final status update as its own prose commit.

## Hand-off

The implementation phase — the multi-hypothesis tracker, the candidate generation, and the calibration fit — is a second party's work. It inherits:

- The branch as phase 13 leaves it.
- `images/localizer/src/tracked/` and the module boundary (settled design 2): `localize_frame(map, camera_config, axis_convention, image_bytes, vio_pose, bundle in; winner, metrics, updated_bundle, estimate out)`, pure functions, no HTTP, no DB, no S3 inside. The degenerate interior (one-shot, ungated, seed bundle) is the starting point to replace; the signature does not change again.
- `state.py` as the blob schema contract: content categories and caps are ADR-lawed; the interior is the implementer's to evolve, at zero wire cost, because the client holds the blob opaquely. Decode-side validation (untrusted input) stays; encode-side pruning and sizing are the implementer's.
- `adr-tracked-localization.md` as the design authority: the 17 settled designs, the delegated list naming the implementer's own decisions (extrinsics formulation, pruning policy, VIO reset handling, adoption cadence), and the fork reference — https://github.com/jcl5m1/placeframe, branch `app-573`, `docker/localizer/src/tracker.py`, `tracked.py`, `landmarks.py` — ported by reference, never cherry-picked (clone with `git clone --depth 1 --branch app-573 https://github.com/jcl5m1/placeframe /tmp/placeframe-fork`).
- The placeholder calibration sentinel already standing, so LOCALIZER_SHA churn during iteration is covered.
- The VIO pose on the wire: the head pose at the image's capture instant, per the provider pairing — the input the tracker's VIO-delta math consumes.
- The shell's degenerate behavior as the baseline to beat: ungated best-PnP one-shot, blindly applied. Aliased one-shots will visibly teleport the client; disambiguating them is the tracker's job.
- The implementer's landing obligations: fold hardened truth into `images/localizer/AGENTS.md` (the tracker laws, the fit laws — the k1/k2 restraint, the fixed-structure degeneracy closure, the intrinsics back-mapping, the first-fit threshold and refit increment) and into the blob's `state.py` documentation as it evolves; the ADR and this plan expunge from branch history at the final landing, so the co-located `AGENTS.md` files are the only durable home for that law.
- The client is finished at hand-off: courier, blind application, held-alignment dead-reckoning, slew, estimate adoption, and pairing all land in this plan. The implementation phase touches the localizer's interior only.

This plan's scope ends at phase 13. The ADR waits on the branch as the implementation phase's design authority and opens only by operator ruling. Both expunge at the final landing.

## Out of scope

- The tracker, the candidate generation, and the calibration fit: the implementation phase, per Hand-off.
- Consumer repinning and deploy sequencing (make-it-sing, placeframe-capture-tool, scripts as a repinning consumer): client-first deploys, server last — other repos and the operator.
- The real calibration refit against a ground-truthed corpus: the `placeholder` sentinel already stands; the refit is an operator action gated on a corpus.
- Replay harness and tracker-constant tuning (deferred per the ADR until a recording harness exists on this stack).
- Cross-map hypothesis competition, device-model intrinsics priors, global map selection, fisheye query devices, the native-module port, the client-side localization endgame (deferred buckets per the system ADR).
- The MapCache port and localizer memory tiering (system ADR bucket E).
- Database schema changes: none.
- The camera freeze fix and EXIF orientation resolution (make-it-sing `aura-freeze.md` standing prerequisites, lived outside this ADR).
- Live device testing against the office map `e455d585`: the operator's physical-presence gate.
