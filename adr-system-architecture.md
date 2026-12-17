---
updated: 2026-12-14
---

# ADR: Placeframe system architecture

## Status and session protocol

This ADR is the cross-cutting design authority for the complete system: the laws every subsystem inherits, and the inventory of subsystems ("buckets") the mission requires. It never designs a subsystem's internals. Each bucket receives its own ADR when its trigger fires, and that ADR is the design authority for the bucket. Rulings arrive in conversation and fold into this file as their own prose commits. `adr-tracked-localization.md` is the design authority for the serving path and the camera-calibration method, and is the only bucket in active work. The map composition laws (settled design 7 through 12 below) hold here until composition execution fires its own ADR, which then takes the detail. When a bucket's truth lands in code, that truth folds into the co-located `AGENTS.md` files, the bucket's ADR is expunged, and this file's entry for the bucket dies.

## Problem

The end state is a planetary collection of localization maps stewarded by the foundation. Volunteers source the maps. Query devices are heterogeneous and never under our control, and include headsets whose cameras report no intrinsics. No ground truth exists at collection scale. The stack is self-hosted FOSS.

That end state stresses the design differently from single-device bring-up: millions of places; replicas that autoscale across regions; adjacent maps built by different volunteers that must agree in a shared geodetic frame; captures and queries inside private spaces with consent obligations; maps that improve from traffic. Every settled decision in the serving-path ADR was re-derived against this end state. All survive; several strengthen.

## Settled design

1. **Decision: the serving path holds no per-session state. State lives in exactly two organs.** The two sanctioned stateful organs are warm map caches (map-artifact state, keyed by map version, loadable by any replica) and an opt-in recording corpus (batch, out-of-band, consent-governed). Rationale: sticky routing and session TTLs are a lifecycle that gets worse with scale; multi-region failover and rolling deploys work without session drainage; a serving path that forgets by default is the correct privacy posture for a steward of volunteer data.

2. **Decision: the wire envelope is the coupling surface between buckets, so it is designed once.** The envelope is versioned and carries two kinds of fields. Transparent fields are client-consumed: the image, the camera config, the current VIO pose on request; the posterior, the hypothesis summary, the metrics, and the fitted camera config and head-from-camera pose on response. The state bundle is an opaque, api-owned, versioned blob: the client holds it, echoes it, and never interprets it; anything a future client feature needs goes into the transparent summary, never into the blob. Opaque means non-contractual, not unreadable: the client may inspect its own blob, and no client logic may depend on its internals, because dependence is what turns schema evolution into breaking changes. Operator ruling confirms the opaque position; the earlier proposal to publish the bundle as a typed client-visible object is superseded. The blob is untrusted bytes: the api length-caps it, parses it with pydantic, checks invariants, and treats parse failure as the no-history fallback, never a 500. All internal keying is by map id, so map selection and cross-map competition extend without wire surgery. The camera config carries model and distortion fields from the start (law 5's vocabulary), so the calibration method forces no client regeneration.

3. **Decision: tuning constants are named parameters, not literals.** Clutter volume (derived from map extent), gates, caps, and thresholds enter as per-map or deployment parameters. Later buckets tune by parameter change, not code surgery, and the client is never involved.

4. **Decision: map evolution flows through versioned artifacts and the paired-refit discipline.** The `LOCALIZER_SHA` / calibration pairing law generalizes: a pipeline change forces a paired calibration refit; a map artifact change is a version bump that replicas and clients resolve (`packages/python/core/AGENTS.md`). Map version here means artifact immutability per build for cache correctness, not a client-facing versioning schema.

5. **Decision: one camera-model vocabulary, COLMAP's, covers the reconstructor, the query path, and the calibration fit.** Feature extraction and matching run on the image as captured. Pose estimation receives the model and distortion natively. No rectification as the canonical representation, no hand-written projection in the core, no synthetic camera as a declared lens. Extreme lenses enter only through boundary adaptations, legal exactly where three things hold: the lens is known precisely and stable, no self-calibration mission rides the data, and the consumer is the learned stack needing in-distribution images. Two instances are sanctioned. At the mapper boundary, an extreme-lens capture device decomposes into a rig of constructed pinhole cameras. At the query boundary, an extreme-lens query rectifies toward the map's lens class (the fisheye bucket's tool). The wire declares what is known and the solvers choose how to estimate: the declaration vocabulary is the flat default-zero camera shape (`adr-tracked-localization.md` settled design 15), and COLMAP's full estimation menu stays inside the solvers.

6. **Decision: the camera config is client-authoritative.** The client persists its learned intrinsics and sends them per query. Server-side device profiles, if they ever exist, seed priors for new devices and never override a client's own fit. Operator ruling confirms laws 5 and 6 as written; the earlier camera-profiles-plus-rectification proposal is superseded.

## Map composition

Cross-cutting law for how captures become maps and how maps compose. Execution detail — exact tables, job internals, cache keying — waits for the composition ADR at its trigger.

7. **Decision: a reconstruction is a recipe over captures.** A build consumes a list of inputs, each a capture, a frame selection (timestamps or a spatial box, null means all frames), and the capture's alignment into the target frame. Adding material, repairing a region by excluding its old images and including a new capture, sharding for serving, rebuilding after a fix, and deletion are the same operation: run a new recipe over a chosen image set. Rationale: the capture-to-reconstruction relationship stays arbitrary — any subset of any captures — without any object owning a "collection," and every evolution of a venue is a recomputation whose cost is bounded by the cache (law 10).

8. **Decision: frames are the shared coordinate systems.** One geodetic frame per tenant (ECEF), local frames as islands that attach by registration when needed, declared convenience frames beneath them. A map attaches to exactly one frame and carries its placement into it as a measurement: method, error bound, reference. Frames never cross tenants, and the foundation's collection is one large tenant. Rationale: composition happens between maps in a frame, never inside builds; a venue that never registers to earth still serves; one registration composes a whole lineage, because tiles and merges share a frame by construction.

9. **Decision: capture registration happens before builds.** A no-GPU job localizes sampled raw frames of a new capture against the frame's existing maps and fits the alignment, rigid or piecewise, with diagnostics. The build worker never calls the localizer. Four bootstrap doors cover every arrival: a trail with existing maps pre-registers; a trail with no maps anchors the frame at identity; no trail with existing maps builds standalone, then the built map registers; no trail and no maps is classic incremental SfM anchoring a new frame. Rationale: registration quality and the worker's purity are both preserved by keeping the localizer out of the build.

10. **Decision: the build cache is keyed by image name.** Per-image features, per-pair matches, and each image's last-known frame pose, keyed by capture-qualified image name plus a feature-relevant options sub-key. Any build reuses any prior build's work for shared images, so a recipe's cost is proportional to its genuinely new material. Retention: active maps keep the cache, retired maps lose it after a grace window.

11. **Decision: maps live a held, active, retired lifecycle.** Activation is atomic: held to active and the replaced map to retired in one transaction. Rollback is retired back to active. A supersede edge records replacement preference where coverage overlaps, and progressive availability is per-map activation as builds finish. Rationale: swap, rollback, and progressive activation are two row updates, not a versioning subsystem.

12. **Decision: deletion is re-running the recipe without the capture.** Provenance is the input rows, so "which maps contain this capture's frames" is one query, and the foreign-key chain — capture deletion blocked while inputs reference it, reconstruction deletion blocked while maps serve it — forces the safe order: rebuild without, retire, collect garbage, then delete. Rationale: privacy removal must be expressible without a cascade through fused geometry, because no map outside the recipe contains the deleted capture's frames.

## Open rulings

Law-level questions awaiting operator ruling; each folds into this file as its own prose commit.

- **Who resolves candidate maps.** Near term the client names one map (the tracked ADR's single-map assumption). When composition lands, the favored ruling: the request carries a frame id and an optional pose guess, the api resolves candidates by coverage and recency, and explicit map naming survives only for evaluation and gate tooling. Consequence: the envelope's map_ids semantics evolve (law 2).
- **The capture contract's motion-trail promise.** Required, assumed with a degraded retrieval-only fallback, or retrieval-only builds as a first-class mode. Favored: required, with the four doors (law 9) as the honest statement for trail-less sources and out-of-band trail computation (ARCore, ARKit, the ZED SDK, OpenVIO) as the standing answer. Consequence: the capture-contract line of the composition laws.

## Bucket inventory

Each bucket carries scope, trigger, and couplings. Each receives its own ADR at trigger.

**A. Tracked serving and camera calibration on the stateless endpoint.** Active. Design authority: `adr-tracked-localization.md`. Multi-hypothesis localization with VIO fusion, intrinsics and head-from-camera pose estimation against a known-good map, the client bundle courier, landing on the Aura. Single-map by assumption.

**B. Device-model intrinsics priors.** Trigger: many clients share enrolled devices. Aggregate fits per device model seed new devices and never override a client's own fit (the fork's `camera_profiles` table, reconsidered then). The fit method, its evidence, and its dissolved alternatives moved into the tracked ADR's scope. Couplings into A: the reserved fitted-estimate response field.

**C. Global map selection.** Trigger: map counts beyond what guess-based selection over a frame's coverage handles — indoors at collection scale, urban canyons, no-guess cold starts. Scope: image-based place recognition, ANN retrieval over the maps' global descriptors (faiss is already a dependency via OPQ/PQ), coarse place to map candidates, resolved in the api. Guess-and-coverage selection is the composition laws' near-term form once they land (law 8); this bucket is its scale-up. Coupling into A: the envelope's map_ids semantics, settled by the open ruling above.

**D. Stewardship and fleet learning.** Trigger: multiple mappers and a real collection. Scope: the opt-in query corpus with consent and retention law; map QA gates from held-out localizability (the `scripts/src/scripts/fit_calibration.py` machinery generalizes); per-point statistics accumulated from traffic and folded into map artifacts on rebuild; deciding when volunteers' double-mapped regions get compacted into fused recipes; the replay harness, which is the tuning organ for tracker constants, map QA, and calibration refits; the confidence-calibration refit population under multi-hypothesis. Consent and geofencing organs live at the deployment tier behind the deployment's gateway, never in the stack, including for the foundation's own deployment. Couplings: laws 3 and 4; the blob's correspondence history is the per-client seed of the per-point statistics.

**E. Scale-conditional features.** Fisheye query devices (law 5's vocabulary makes them additive); per-map clutter volume (law 3); localizer memory tiering — the fork's MapCache, warm lists, load slots, and memory guards, whose absence OOM'd the fork before it gained them, while `images/localizer/src/main.py` here holds an unbounded map dict. The MapCache port is cheap insurance once more than one map is live. Sharding for large single spaces is no longer scale-conditional: it is a composition recipe (law 7).

**F. Volunteer capture program.** Capture protocol with viewpoint diversity, audio-guided UX for non-visual operators, and quality feedback from localizability statistics. Mapper devices are phones with ARCore or ARKit, which report intrinsics and VIO, so the mapping side is intrinsics-safe; an Insta360-class 360 camera enters as a rig of constructed pinhole cameras (law 5's mapper-boundary adaptation), its lens calibrated offline by the capture tool, if that capture program fires; the learned-intrinsics loop (bucket B) serves the query side. Feeds bucket D.

## Deliberately deferred (not open)

- Bucket internals: each bucket's own ADR designs them; this file holds law and inventory only.
- Merging or directly reusing fork code: 394 commits of divergence (docker layout, Flutter client, devices, consent, geofencing). Fork modules port by reference, not by cherry-pick.
- Operational concerns beyond the stack: hosting economics, program management.

## Consequences

- Bucket ADRs cite this file's laws and never restate them; one fact, one home.
- This file changes only by operator ruling, as its own prose commits.
- When a bucket's truth lands in code, the entry here and the bucket's ADR die together, and the co-located `AGENTS.md` files become the authority.
