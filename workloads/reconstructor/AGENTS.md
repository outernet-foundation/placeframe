# workloads/reconstructor/

## What this is

The reconstructor is a single-process GPU worker that turns capture sessions into sparse 3D maps. It pulls jobs over a Postgres-backed lease API (the lease-server; the full lifecycle law is in `workloads/lease-server/AGENTS.md`), downloads a tar of images and VIO truth poses from S3, runs the pipeline (extract features, generate pairs, train OPQ/PQ, encode, match, verify two-view geometry, run COLMAP incremental SfM), and writes artifacts to S3 under `reconstructions/<reconstruction_id>/` as it goes — every checkpointable stage uploads shards to their final layout with a completion marker, so a resume skips finished shards. It is built for preemptible (spot) compute: a SIGTERM eviction drains the upload queue, preempts the lease back to `QUEUED`, and exits; the next grant resumes from markers. Stack-level data flow is in `workloads/AGENTS.md`.

## Shape

### Layout

```
workloads/reconstructor/
|-- Dockerfile             FROM neural-networks-base; PYTORCH_ALLOC_CONF=expandable_segments:True
|-- entrypoint.sh          uv run reconstructor (debugpy when DEBUG=true)
|-- pyproject.toml         core, common, placeframe-lease-server-client, pycolmap, scipy
|-- src/reconstructor/
|   |-- main.py            _run_worker (client + SIGTERM setup), worker_loop (lease poll, dispatch,
|   |                      result routing, heartbeat task, shard GC); boot-time per-stage model load
|   |-- run_reconstruction.py   orchestrator only: JobContext assembly, phase flips, stage
|   |                      sequencing, deterministic seed, drain, metrics finalization
|   |-- job_context.py     frozen JobContext: job identity, options + hash, pipeline version,
|   |                      S3 client + buckets, work dir, publisher, uploader
|   |-- prepare.py         tar download/extract, manifest parse, rig build, keyframe pre-pass,
|   |                      OptionsBuilder, image list -> PreparedCapture
|   |-- feature_extraction.py  ALIKED/DIR models (load_extraction_models), feature-shard
|   |                      rehydration + shard loop, canonical image write, consolidated
|   |                      global_descriptors.h5 -> Features
|   |-- pair_generation.py stage entry over pure pairs.py; uploads pairs.txt + pairs_with_source.csv
|   |-- opq_training.py    descriptor vstack, OPQ load-or-train + stage marker -> Compression
|   |-- pq_training.py     PQ load-or-train + stage marker, encode, features.h5 upload
|   |-- matching.py        LightGlue model (load_matching_models), rehydrate-or-compute with
|   |                      full-skip reader (read_match_shard), match-shard packing/upload,
|   |                      empty_cache
|   |-- verification.py    COLMAP DB build, verification-shard rehydration + shard loop, parity
|   |                      rewrite, VIO EM check, verified metrics -> VerifiedGeometry
|   |-- sfm.py             incremental mapping + progress callbacks, best-model pick, gravity/
|   |                      first-frame alignment, Umeyama diagnostic, npz writers, sfm artifact
|   |                      emission (database.db last)
|   |-- uploader.py        ArtifactUploader: bounded queue, marker-last shard commit,
|   |                      retrying PUTs; free delete_shard_prefix for success-time GC
|   |-- shards.py          shard constants, marker parsing/validation, resume index math
|   |-- keyframes.py       Distance-based keyframe pre-pass per rig (VIO translation deltas)
|   |-- rig.py             Parses frames.csv (gravity-only, position+gravity, or legacy
|   |                      position+rotation), applies axis conventions, builds ColmapRigConfig
|   |-- pairs.py           Sequential + retrieval pair generation, plus intra-frame
|   |                      stereo pairs
|   |-- options_builder.py ReconstructionOptions -> pycolmap option structs
|   |-- metrics_builder.py Verified-match buckets + reconstruction-quality metrics
|   |-- progress_publisher.py ~2 Hz throttled progress writes, set_phase/set_total split,
|   |                      heartbeat re-dispatch, refusal -> LeaseLostError translation
|   |-- lease_client_types.py  typed status/body accessors for the generated client's ApiException
|   `-- settings.py        pydantic-settings: lease-server URL + heartbeat cadence, S3 creds,
|                          bucket names
`-- tests/
    |-- test_rig.py              Held-out-timestamp filter
    |-- test_uploader.py         backpressure, marker-last, drain, marker schema
    |-- test_shards.py           marker validation, resume-skip, float16 round-trip
    |-- test_matching.py         match-shard reader round-trip, empty pair included
    `-- test_verification_shards.py   frame-pair partition, sqlite choreography
```

### Lease loop

`main._run_worker` (`src/reconstructor/main.py`) opens one `placeframe_lease_server_client.ApiClient` against `settings.lease_server_url` (no auth token — the lease server is an internal service reachable only inside the stack network), builds a `WorkerState` to hold the in-flight lease id/attempt, uploader, and eviction task, registers the SIGTERM handler, and awaits `worker_loop(api, loop, state)`, which loops:

- `await api.request_lease()`. A null `lease` field (no queued jobs) -> sleep 5 s and re-poll. A transport `ApiException` -> log, sleep 5 s, re-poll. There is no exponential backoff.
- On a grant: validate `lease.options` into a `placeframe_core.ReconstructionOptions`, construct the `ArtifactUploader` (keyed by the options hash and `RECONSTRUCTOR_SHA` so markers can be validated on resume) and a `ReconstructionPublisher` carrying the granted `lease_attempt`, start the heartbeat task, and dispatch `run_reconstruction(capture_id, options, publisher, uploader)` onto `loop.run_in_executor(None, ...)`. The pipeline is fully sync; the default executor runs it on a worker thread while the event loop stays live for progress writes and heartbeats.
- **Result routing**: a raised exception -> the `error` route with `str(e)` (counts toward the cap, row goes back to `QUEUED` or `FAILED` at exhaustion); a completed-but-unsuccessful run -> `fail` with the full metrics envelope -- the unsuccessful report differs from the successful one only in `successful` (terminal, never counts); success -> `succeed`. After an accepted `succeed` only, the worker deletes the `shards/` prefix under the job (the module-level `delete_shard_prefix` in `uploader.py`, called with its own S3 client) — a refused `succeed` means the job is no longer this worker's, and a `FAILED` job keeps every shard for a future resume.
- A `LeaseLostError` escaping the pipeline or raised before result reporting is caught here: log it and continue the poll loop with **no route call** — the job is no longer this worker's, and a lost lease must never trigger `fail`/`error`.

The heartbeat task re-dispatches the publisher's last progress update every `settings.lease_heartbeat_cadence_s` (default 60 s) on the event loop, created when the lease starts and cancelled when it ends. It exists because whole phases (bundle adjustment, OPQ/PQ training, each verification-kernel call) emit no per-item progress; the floor cadence keeps the lease-server's `lease_heartbeat_at` fresh through them.

Concurrency: the worker holds at most one in-flight job. Horizontal scale is N replicas; `request_lease` uses `SELECT ... FOR UPDATE SKIP LOCKED` on the lease-server side so replicas can poll the queue safely. The lease-server's `lease_timeout_s` setting (deployment-configurable) is the only ceiling on a job; the worker enforces no wall-clock limit of its own.

SIGTERM (spot-eviction notice, `docker stop` with a 60 s budget) is handled via `loop.add_signal_handler(SIGTERM, _on_sigterm, ...)` — an async response, not a raw `signal` handler. `_on_sigterm` schedules `_preempt_and_exit`, which drains the uploader first (55 s budget), calls `preempt_lease` with the echoed attempt (transport failure or a 409 refusal is logged, never retried past the budget), then `os._exit(0)`, abandoning the still-running executor thread. A drain timeout proceeds to exit anyway — the unwritten marker is the crash detector. A SIGTERM while idle just exits.

### Pipeline phases

`run_reconstruction(capture_id, options, publisher, uploader)` (`src/reconstructor/run_reconstruction.py`) is the orchestrator only: `JobContext` assembly, the phase flips, stage sequencing, the deterministic seed, the final drain, and metrics finalization. Every stage lives in its own module, takes `(context, upstream results)`, and returns a small frozen dataclass (`PreparedCapture`, `Features`, `Compression`, `VerifiedGeometry`); the two torch-touching stages (`extract_features`, `match_features`) are individually `@inference_mode()`. Phases are published via `ReconstructionPublisher.set_phase`, which corresponds to the `ReconstructionStatus` enum that the row's `status` column tracks.

**Phase ownership**: the orchestrator flips all six labels via `set_phase(status)`; each stage sets its own progress denominator at entry via `set_total(total)` — extraction counts its input images, matching its input pairs, verification its frame-pair shards (a partition of the pairs, not a `len()` on any upstream result), SfM the candidate image count from verification's result; the training stages set none, and pair generation runs under extraction's completed denominator. Between a flip and the stage's `set_total`, the row briefly carries a label with no denominator — a shape the grant path already produces.

**The orchestrator's import boundary**: `run_reconstruction.py` imports only stdlib, the seed pair (`numpy.random`, `pycolmap._core.set_random_seed`), `create_s3_client` from `placeframe_common`, the options and metrics types from `placeframe_core`, `ReconstructionStatus`, the eight stage entry functions, `JobContext`, `MetricsBuilder`, `ReconstructionPublisher`, `get_settings`, `ArtifactUploader`, and `compute_options_hash` — no `shards.py` read machinery, no torch, no model wrappers, no h5: stages own their rehydration and their models. The boundary is deliberately unenforced — no import-surface test, no import-linter; it holds by review. Order:

1. **(pre-work, status=`EXTRACTING_FEATURES`)** Set by the lease-server's grant path when the lease is granted. The reconstructor's first acts under this status are `s3_client.get_object(captures_bucket, "<capture_id>.tar")["Body"].read()` (whole tar into RAM), `tarfile.extractall` into `/tmp/reconstruction/capture_session`, `manifest.json` parse into `CaptureSessionManifest`, and rig build (`rig.py`): each rig must have exactly one ref-sensor camera with identity pose; multi-camera rigs are restricted to the OpenCV axis convention; held-out frame timestamps drop matching rows from `frame_poses` here. Each rig then runs an offline distance-based keyframe pre-pass (`keyframes.select_keyframes_by_distance`) over per-frame VIO translations and `frame_poses` is filtered down to the kept set. No per-step progress.
2. **`EXTRACTING_FEATURES` (with progress)** -- a shard loop over the image list in batches of `FEATURE_SHARD_SIZE` (64): per image, orientation-canonicalize, write back over the on-disk JPG (so COLMAP samples the processed image for point-cloud colorization), then run ALIKED locally and DIR per-tile globally. Each completed shard uploads via `uploader.put_shard` (keypoints, float16 descriptors, global descriptors, sizes; see the shard layout below). ALIKED's `dkd.n_limit` was mutated on the module-global model instance at `extract_features`' entry to honor `max_keypoints_per_image` (default 2500). The consolidated `global_descriptors.h5` uploads once at the end of the phase. `extract_features` sets the stage's denominator at entry (`set_total(len(image_list))`), replacing the lease-time no-progress placeholder. After all features are extracted (still under `EXTRACTING_FEATURES`, no phase change), `pairs.generate_image_pairs` (`src/reconstructor/pairs.py`) runs once over two frame-pair sources plus an intra-frame source: sequential (within each rig, each frame paired with the subsequent frames whose cumulative along-trajectory translation distance from it stays within `sequential_window_m`), and retrieval (top `retrieval_neighbors` per image by global-descriptor cosine similarity, self-pairs excluded and candidates scoring below `retrieval_min_score` dropped). Frame-pair tuples expand into image pairs by crossing all cameras of rig A against all cameras of rig B; the intra-frame source pairs every camera of a frame against every other camera of the same frame. Pairs are canonicalized as `(min, max)`, deduped across sources by `SOURCE_PRECEDENCE`, sorted, and `pairs.txt`/`pairs_with_source.csv` upload. Pairs always recompute in memory on resume (cheap, deterministic).
3. **`TRAINING_OPQ_MATRIX`** -- all per-image descriptors are `vstack`-ed into one contiguous array; FAISS trains the OPQ matrix; `opq_matrix.tf` uploads behind the stage marker `shards/training/opq.marker.json`. No per-step progress (single FAISS call).
4. **`TRAINING_PRODUCT_QUANTIZER`** -- FAISS trains the PQ over OPQ-rotated descriptors; `pq_quantizer.pq` uploads behind `shards/training/pq.marker.json`. `encode_descriptors` produces per-image uint8 PQ codes; `features.h5` uploads (containing keypoints + PQ codes). Both training stages skip when their stage marker matches the lease (checksum-verified download instead of a re-train).
5. **`MATCHING_FEATURES`** -- rehydrate-or-compute like every checkpointed stage: when every match shard's marker is valid, the matcher never runs -- the shards download, `read_match_shard` rebuilds the match indices, and progress emits complete; otherwise LightGlue matches each pair with the per-job `lightglue_batch_size` (the matcher itself runs whole, one descriptor transfer into GPU memory) and its outputs are then packed into match shards of `MATCH_SHARD_SIZE` (512) pairs that upload as each shard is assembled. Progress callback fires per pair from inside the matcher. `cuda.empty_cache()` releases LightGlue's working memory before pycolmap allocates.
6. **`VERIFYING_GEOMETRY`** -- the stock kernel, driven per shard (see "Verification shard choreography"). Progress is counted in shards for the whole stage. `MetricsBuilder.build_verified_matches_metrics` runs after the loop; it bucketizes per pair-type (stereo / same-sensor / cross-sensor) by string-parsing `<rig>/<camera>/<frame>.jpg` image names.
7. **`RECONSTRUCTING`** -- `pycolmap._core.incremental_mapping` is called with two callbacks: `initial_image_pair_callback` and `next_image_callback`. `_IncrementalMappingProgress` (`sfm.py`) tracks per-attempt registered count and bumps `_attempt` when a new model attempt starts after a previous attempt registered anything. COLMAP returns a list of models when it cannot fit everything into one; the reconstructor picks the model with the most registered images. The phase total `len(colmap_image_ids)` is an upper bound -- COLMAP may drop or filter-out images.
8. **(post-SfM, in `RECONSTRUCTING`)** A single `Sim3d` aligns the chosen reconstruction to the map frame in two parts. Rotation: for each registered frame with a `gravity_in_rig_local` sample, project it through the recon's own rig rotation to get a gravity sample in recon-world; aggregate by per-component median + renormalize; solve the rotation taking that vector to map-down via `Rotation.align_vectors`. Translation: shift so the first registered frame (sorted by integer `frame_id` across rigs) lands at the origin. When no frame carries a gravity sample, the rotation falls back to identity and `gravity_aligned_in_map_frame=False` lands in metrics. The rigid Umeyama best-fit of map centers to position priors is computed only for monocular captures (where translations exist) and recorded as the prior-drift residual; the transform itself is never applied. `points3D.npz`, `frame_poses.npz`, and the COLMAP plaintext model submit to the uploader under `sfm_model/`, followed by `database.db` last -- its presence implies SfM ran to completion. No phase change; status stays at `RECONSTRUCTING` through the upload.

The publisher (`src/reconstructor/progress_publisher.py`) uses `asyncio.run_coroutine_threadsafe` to dispatch `update_progress` calls from the executor thread back to the main event loop. `on_progress` is throttled to ~2 Hz; `set_phase` always flushes. **Transport failures stay log-only** (a reconstruction that cannot write progress is still a reconstruction), but a 409/404 refusal sets a lost-flag on the publisher with the reason recorded, and `raise_if_lease_lost()` then raises `LeaseLostError` at the next checkpoint: `set_phase`, each shard-loop iteration, immediately after `reconstruct` returns, and before result reporting in `main.py`. That is the abandon path -- the worker never calls `fail`/`error` for a lease it no longer holds.

### Verification shard choreography

`verify_geometry` (`src/reconstructor/verification.py`) builds the COLMAP database (cameras, images, keypoints, per-ref-sensor `PosePrior`s -- the prior write is skipped on captures whose `frames.csv` carries no position columns -- and `apply_rig_config` tying images to rig constraints), then drives stock `geometric_verification(rig_verification=True)` once per shard:

1. `partition_verification_shards` groups the sorted pair list by order-normalized frame-pair key (`(rig_id, frame_id)` of each side) and packs groups into shards of at most `VERIFY_SHARD_MAX_PAIRS` (4096) pairs, **never splitting a frame-pair group** -- the kernel's rig pass aggregates every camera pair of a frame pair inside one invocation, so an arbitrary split silently breaks rig verification.
2. Per shard: write the shard's match rows, close the handle, run the stock kernel, harvest the resulting two-view geometries into `shards/verification/<index>/` (`two_view_geometries.npz` per pair: config, `cam2_from_cam1` qvec/tvec, E/F/H matrices, inlier indices; `pairs.json` alongside) via the uploader with marker-last, then plain-`sqlite3` DELETE the shard's match rows -- the matches table is scratch that hands one shard at a time to the kernel; the match shards are the record.
3. After the last shard: a final parity rewrite writes all matches back (from the match shards' in-RAM state, re-downloading nothing) so the uploaded `database.db` keeps raw matches beside the two-view geometries, then `_apply_vio_em_check`, then metrics, then SfM as today.
4. On resume, completed verification shards replay into the rebuilt database as direct `write_two_view_geometry` calls (insert, not update -- the pinned pycolmap's `update_two_view_geometry` is a silent no-op on a missing row, and resume always rebuilds the DB, so rows never pre-exist), and the loop starts at the first unmarked shard.

The stock verifier never skips a pair that already has a two-view geometry, so there is no free fast-forward and the driving machinery is unavoidable; what is avoided is reimplementing the kernel. Rig verification (`EstimateRigTwoViewGeometries`) is nontrivial rig-constrained estimation reachable only through the stock entry point. Each kernel call runs the pair pass and the rig pass back to back, so no shard boundary falls between the passes and one status (`VERIFYING_GEOMETRY`) covers the whole stage.

### Artifact layout in S3

Per reconstruction id under `reconstructions/<id>/`. Final artifacts (what a finished job's prefix holds):

| Key | Phase that produced it | Notes |
|---|---|---|
| `pairs.txt` | pair generation | Each line `image_a image_b`. |
| `pairs_with_source.csv` | pair generation | Header `image_a,image_b,source`. `source` ∈ {`intra_frame_stereo`, `sequential`, `retrieval`}, assigned by `SOURCE_PRECEDENCE` in `pairs.py`. Companion to `pairs.txt`; lets post-hoc diagnostics classify each candidate pair without reconstructing the source from the option grid. |
| `global_descriptors.h5` | EXTRACTING_FEATURES | Per-image (per-tile) DIR retrieval vectors. |
| `opq_matrix.tf` | TRAINING_OPQ_MATRIX | FAISS-serialized OPQ rotation. |
| `pq_quantizer.pq` | TRAINING_PRODUCT_QUANTIZER | FAISS-serialized PQ. |
| `features.h5` | TRAINING_PRODUCT_QUANTIZER | Keypoints + PQ codes. |
| `sfm_model/` | RECONSTRUCTING (post-SfM) | COLMAP text dump (cameras.txt, images.txt, points3D.txt, frames.txt) + `points3D.npz` + `frame_poses.npz`. |
| `database.db` | RECONSTRUCTING (post-SfM) | SQLite COLMAP database in its final post-incremental-mapping state. Carries cameras, images, keypoints, raw matches (restored by the verification parity rewrite), and two-view geometries; the verified-pair subset is recoverable from the `two_view_geometries` table. Uploaded last so its presence implies SfM ran to completion. |

Beside them, while the job runs, the resume record under `shards/` (constants in `src/reconstructor/shards.py`):

```
shards/features/<index:05d>/   keypoints.h5  descriptors.h5  global_descriptors.h5  sizes.json  marker.json
shards/matches/<index:05d>/    pairs.json  matches.npz  marker.json
shards/verification/<index:05d>/  pairs.json  two_view_geometries.npz  marker.json
shards/training/               opq.marker.json  pq.marker.json
```

`matches.npz` carries `pair_first`/`pair_second` (int64, row -> pair image indexes) plus concatenated `match_a`/`match_b` (uint32) with `match_offsets` boundaries; `pairs.json` lists the `[image_a, image_b]` names in the same order. Descriptors are stored at float16 (the largest intermediate; matching quality is insensitive) and cast back to the working float32 precision on load.

Every marker is `marker.json` holding `{options_hash, pipeline_version, files: {name: sha256}, shard_index, shard_count}` (`options_hash` = sha256 of the canonical JSON dump of the `ReconstructionOptions`; `pipeline_version` = `RECONSTRUCTOR_SHA`). **The marker is the commit point**: `ArtifactUploader.put_shard` enqueues the data objects then the marker, and the uploader thread writes the marker only after that shard's PUTs have all succeeded -- a half-written prefix has no marker, which is the crash detector. Marker absence or mismatch (different options or pipeline version) means ignore-and-overwrite: a re-run with different options must not reuse stale stage outputs.

`ArtifactUploader` (`src/reconstructor/uploader.py`) is a bounded queue (maxsize 64) drained by one background thread; a full queue blocks compute -- backpressure, never drop -- and PUTs retry in place with exponential backoff 1 s -> 60 s, unbounded (the blip-absorption layer). `drain(timeout)` waits for queue-empty and is called before `succeed` (no timeout) and on SIGTERM (55 s).

**Shards are deleted at success and only at success**: after an accepted `succeed`, the worker deletes the whole `shards/` prefix. A `FAILED` job keeps everything (resume may need any shard); storage returns when the job is deleted. A worker dying between the accepted `succeed` and the deletion leaves that job's shards behind -- rare, and small.

### Checkpoint and resume

Nothing resumes inside the database: the local COLMAP database is disposable scratch, rebuilt on every run, and the artifact prefix is the only durable truth. Rehydration is stage-local -- each stage materializes its own inputs from its own markers, and the orchestrator imports no shard-read machinery:

- The capture tar always downloads and extracts, and every image is always re-canonicalized to disk (SfM needs the processed files). These are not checkpointed.
- Each stage validates the markers it reads against the lease (`options_hash` + `pipeline_version`): extraction rebuilds in-RAM state from valid feature shards (keypoints, descriptors cast to working precision, global descriptors, sizes), matching full-skips off valid match shards, completed verification shards download for replay into the rebuilt database, and the training stages skip on a checksum-verified stage-marker hit. Pairs recompute in memory (cheap, deterministic).
- Each shard loop starts at the first unmarked shard. SfM always re-runs whole -- pycolmap exposes no mid-run state serialization, and its outputs are the final artifacts they already are.

This is sound because every checkpointed stage is a deterministic function of its inputs. Resume is what makes retries cheap: an `error`-routed attempt or a preemption costs the stages after the last marker, not the whole build.

### Map-frame alignment

The map frame is the COLMAP reconstruction's world after a single post-SfM `Sim3d` that puts the first registered frame at the origin and rotates so that the capture's gravity direction lies along the map-frame down axis (OPENCV `+Y`).

1. **Rotation: median per-frame gravity.** Every registered frame whose `frames.csv` row carries a `(gx, gy, gz)` triple contributes one sample. The sample is in the frame's local rig coordinates; the recon's own rig rotation projects it into recon-world. Aggregation is per-component median across all samples, then renormalization. `scipy.spatial.transform.Rotation.align_vectors` solves the rotation taking the aggregate to `[0, 1, 0]` (OPENCV down). Median (vs. mean) absorbs per-frame IMU noise and motion-blur outliers; aggregating across the trajectory absorbs VIO tilt drift in either direction. When no frame carries a gravity sample, rotation falls back to identity and `gravity_aligned_in_map_frame=False` records that the map's up axis is whatever COLMAP picked.
2. **Translation: first-frame origin.** After the rotation is known, the translation component of the `Sim3d` is chosen to place the first registered frame's camera center (sorted by integer `frame_id` so multi-rig captures interleave by timestamp) at the origin. This preserves the load-bearing downstream contract "first registered frame == map origin in capture-side coordinates," which lets the localizer's `camera_from_map` double as `camera_from_world` for queries from the same capture.

Separately, on captures that supply position priors (single-camera path; see "frames.csv schema variants" below), the reconstructor solves a rigid Umeyama best-fit of map centers to priors and records the residual as `prior_drift_residual_rms_m` / `_max_m`. **The fit is never applied** — the residual is a per-capture diagnostic for the calibration-corpus filter and for ad-hoc inspection. It is not a quality gate: a correct loop-closed reconstruction must disagree with drifted VIO by several meters, so thresholding on RMS-against-priors false-positives on exactly the reconstructions the pipeline is meant to produce. On the multi-camera priors-off path the residual is `None`.

`frames.csv` is recorded live (each row appended at frame-capture time, not regenerated post-hoc) — verified at the capture actors (`zed/zed.py` in the placeframe-capture-tool repo, `update_pose` + immediate `csv_writer.writerow`; `packages/unity/Placeframe/Assets/Package/Core/Runtime/CaptureManager.cs` here, `AutoFlush=true`). The live append matters because gravity is sampled per-frame: late frames carry the SDK's converged gravity estimate, early frames carry the cold-start estimate, and the post-SfM median absorbs the spread.

### Map gravity accuracy

Per-frame gravity feeds the median across all registered frames, so the map's down axis tracks the SDK's gravity estimate aggregated over the whole capture. Per-frame angular error from the SDK at typical capture conditions:

| Source                                                                                | Typical per-frame gravity error                   |
|---|---|
| ARFoundation (ARCore / ARKit)                                                         | 0.5--1° after warm-up, worse for first few seconds |
| ZED X with `enable_imu_fusion=True` (zed actor in placeframe-capture-tool)        | <0.5°                                              |

Leverage table -- visible vertical overlay error at horizontal distance D from map origin for a given tilt:

| Distance | 1°     | 0.5°   | 0.3°   |
|---|---|---|---|
| 1 m      | 1.7 cm | 0.9 cm | 0.5 cm |
| 5 m      | 8.7 cm | 4.4 cm | 2.6 cm |
| 20 m     | 35 cm  | 17 cm  | 10 cm  |
| 50 m     | 87 cm  | 44 cm  | 26 cm  |

For room and building scales (up to ~20 m) the pose-prior anchor delivers single-digit-cm typical and ~17 cm worst-case multi-room overlay error -- acceptable for the AR use cases Placeframe targets.

To measure attitude error for real (no published benchmark exists for ARCore/ARKit/ZED X), the cheapest proxy is to capture the same scene twice and fit floor planes in both reconstructions: the angle between them is a lower bound on between-session random+systematic error. More rigorous: capture against a precision inclinometer or a known plumb-line reference.

### OS-fused gravity sensor (considered and rejected)

Sampling `Sensor.TYPE_GRAVITY` (Android) / `CMMotionManager.deviceMotion.gravity` (iOS) / `SensorsData.get_imu_data()` (ZED) as the per-frame gravity source instead of projecting the SDK's world-down into rig-local coords was considered. Rejected because: at rest, OS gravity and the AR SDK's world-Y agree (both ultimately derive from the same accelerometer reading); during motion they can differ transiently, but that difference vanishes the moment the device is stationary. AR SDKs already run continuous gravity refinement internally, so a warmed-up SDK's reported `world_from_rig` rotation at a stable frame is at least as good as a separately-sampled OS sensor would be. Reopen only if measurements show median-of-per-frame gravity is materially insufficient at our target scales.

### Held-out frames protocol

`ReconstructionOptions.held_out_frame_timestamps: list[int] | None` (Unix milliseconds, matching the first column of each rig's `frames.csv`). Round-trips through S3 via `manifest.options`; no SQL column exists for it. `Rig.__init__` drops matching frame rows from `frame_poses`, and the image-list construction in `run_reconstruction.py` drops the corresponding images naturally because their poses are no longer present. The calibration pipeline uses this to build a map with specific frames excluded so those frames can later be localized as held-out queries.

### Lease lifecycle cross-reference

The full lifecycle law lives in `workloads/lease-server/AGENTS.md`; the state machine is `workloads/lease-server/src/routers/leases.py`. Worth knowing here:

- A row's `status` column itself encodes the lease ("claimed" = any WORKING-family status). There is no separate lease table. The granted `lease_attempt` is monotonic identity, echoed on every write; the publisher carries it in every `ProgressUpdate`.
- The five worker writes (`progress`, `succeed`, `fail`, `error`, `preempt`) are fenced: a 409 refusal body carries `reason` (`superseded` for stale/terminal/queued, `paused` for an operator pause); a 404 means the row was deleted. The worker's one response to any refusal is abandon: set the lost-flag, raise `LeaseLostError` at the next checkpoint, call no route, leave all artifacts untouched.
- Liveness is the heartbeat: the publisher re-dispatches its last update every `lease_heartbeat_cadence_s` (floor cadence; the lease-server requires `lease_timeout_s >= 3 * cadence_s` at boot), and the lease-server persists a heartbeat even on a no-op progress write. A hard kill (no SIGTERM) is recovered by the lease-server's reaper, which applies the `error` rule in bulk -- below the cap the row re-`QUEUED`s with `error_count + 1`, at the cap it flips `FAILED`.
- Deletion mid-flight cascades the artifact prefix; a still-running worker learns of it as a 404 on its next write and stops. A zombie may upload shard objects for up to one heartbeat cadence after the sweep -- orphaned objects under a random UUID prefix, storage noise rather than corruption, accepted without mitigation.

## Constraints

**Priors-on in pair gen, priors-off in BA for multi-camera rigs.** Position priors travel two paths through the reconstructor with very different sensitivity to VIO drift. **Pair generation** uses priors to *choose candidate pairs* (the sequential source measures the along-trajectory distance between frames from `frame_poses[*].translation`); two-view geometric verification then filters those candidates, so bidirectional drift of a few meters costs only a handful of cheaply-rejected pair tests. **Bundle adjustment** uses priors as a quadratic `PosePrior` loss, so N-meter drift in the priors injects N-meter errors into global geometry — this is the failure mode that motivated priors-off for multi-camera captures (`17af01a0`). The split: multi-camera captures (any rig with more than one camera) run **priors-off in BA** — the stereo baseline anchors metric scale, `PosePrior` rows are not written, and rig refinement stays off so `sensor_from_rig` keeps its rig-config values and the 7-DOF gauge can't dissolve baseline-supplied scale — but **priors-on in pair gen**: `frame_poses[*].translation` is populated from `frames.csv` and consumed by the sequential pair source. Monocular captures run priors-on in both paths: position priors are the only metric-scale and absolute-pose source for BA, and the sequential source consumes the same translations. The BA gate lives in `verification.py`'s `write_pose_prior` site (explicitly conditioned on `options.is_multi_camera_capture`, not on `translation is None`). The structural decision is computed by the reconstructor from `Rig.is_multi_camera` — there is no API-side default and no `ReconstructionOptions` toggle. Monocular captures reject 3-column gravity-only `frames.csv` at rig construction.

**`frames.csv` schema is column-count-dispatched.** Three value-column layouts share one parser (`rig._parse_frame_pose`): 3 values `gx,gy,gz` (gravity only; legacy gravity-only experimental schema), 6 values `tx,ty,tz,gx,gy,gz` (position + gravity — what ZED captures write now and the canonical shape for multi-camera capture devices), and 7 values `tx,ty,tz,qx,qy,qz,qw` (legacy position + quaternion; rotation read and discarded — what ARFoundation captures write). The `(gx, gy, gz)` triple is the unit down vector expressed in that frame's local rig coordinates, derived capture-side from the SDK's `world_from_rig` rotation and the SDK world's down axis. Multi-camera rigs accept any of the three layouts; a monocular capture carrying no position columns (the 3-value gravity-only layout) fails downstream at the keyframe pre-pass and the sequential pair source, both of which require `frame_poses[*].translation`. Translations are kept regardless of rig structure — pair generation consumes them on every path.

**Keyframe selection by VIO translation distance.** Each rig runs an offline pre-pass over its `frame_poses[*].translation` series. The first frame of the rig is always kept; each subsequent frame is kept iff its translation from the last-kept keyframe is at least `keyframe_min_distance_m` (default 0.3 m). Output filters `frame_poses` down to the kept set and the rest of the pipeline sees only keyframes. The previous Lucas-Kanade-parallax selector was removed: median optical flow integrates apparent motion regardless of baseline, so pure rotation in place produced clusters of zero-baseline keyframes, pure forward motion produced too few, and textureless walls forced every frame to be kept via the LK-failure fall-through. Distance-based selection on device priors sidesteps all three failure modes by reading the camera's own VIO translation directly. Requires translations to be present — captures whose `frames.csv` lacks position columns fail loudly at the keyframe step rather than silently degrading to LK behaviour.

**Worker-loop-over-Postgres lease, not a message queue.** Reconstruction is long, restart-survivable, and at-most-once-execution semantics matter (running twice wastes GPU minutes and re-uploads identical artifacts). A Postgres row with `FOR UPDATE SKIP LOCKED` selection gives all three properties without standing up a separate queue. The row also doubles as the user-facing status, which removes a sync.

**Eviction preempts; it does not fail.** A spot node reclaims its worker with a ~2-minute SIGTERM; a hard node loss gives no signal at all. On SIGTERM the worker drains the uploader (55 s budget inside the orchestrator's 60 s stop budget), preempts its in-flight lease back to `QUEUED` (never counted, never failed), and `os._exit(0)`s — it deliberately does not route through `fail_lease`, which is reserved for genuine pipeline errors that should stay `FAILED`. A hard kill leaves the lease stale until the lease-server's reaper recovers it, counting one error. Only `error` calls and reaps count toward the cap of 5; a job whose preempt-or-error cycles always stall eventually fails by exhaustion instead of looping forever. Deliberately omitted: the reaper does not check S3 for a completed `sfm_model/` before recovering — re-running a finished-but-unreported job once is cheaper than coupling the lease service to object storage, and resume makes the rerun cheap.

**Single-process, single-job worker.** GPU memory ownership is exclusive in practice (LightGlue + ALIKED + DIR + pycolmap allocations would fight for VRAM under concurrency). Letting the worker hold at most one job and scaling horizontally by replicas keeps the GPU-allocation model simple. The cost is that mutable globals (`_aliked_model.dkd.n_limit`, `DEVICE`) are safe -- a constraint that would break under in-process concurrency.

**Sync pipeline on a thread, not async coroutines.** pycolmap is C++ with the GIL released; numpy and FAISS likewise. Async-rewriting the pipeline would buy nothing because there is no IO interleaving to exploit during compute phases. The thread-plus-publisher shim is the minimum machinery needed to keep the event loop alive for progress writes.

**Progress writes are fire-and-forget; refusals are not failures.** A reconstruction that fails to write progress for a stretch is *still* a reconstruction; transport failures during progress writes are logged and swallowed, and the heartbeat task keeps trying. A 409/404 refusal is different in kind: it is the only channel the worker has for learning the world changed (preempted-and-regranted, paused, or deleted), so it sets the lost-flag and the pipeline raises `LeaseLostError` at the next checkpoint. The trade-off that remains: a long lease-server outage during a job means the UI loses visibility until the outage exceeds the lease timeout and the reaper recovers the row.

**Manifest as single source of truth for `ReconstructionOptions`.** Options are written into `manifest.options` at create-time by the API and read at run-time by the reconstructor. No SQL columns mirror them. Reasoning: options are a per-job request envelope, not an indexable property of the row. The same logic extends to `held_out_frame_timestamps`, `is_indoor`, and (post-run) `ReconstructionMetrics`.

**One bundle of artifacts per reconstruction id, S3 prefix-keyed.** All outputs — final artifacts and the shard resume record — live under `<id>/`, so DELETE cascades and shard GC operate on a single prefix without a manifest of keys. Final completion is inferred from the presence of `sfm_model/` (and `database.db`, uploaded last); the shard markers inside `shards/` are stage-completion sentinels, deleted at success.

**The incremental-pipeline controller drops Ceres linear-solver knobs.** `IncrementalPipelineOptions::GlobalBundleAdjustment()` (`colmap/controllers/incremental_pipeline.cc:159-233`, verified at COLMAP SHA `dec2ec4b4daa53f51cbe0d25edb28bcd2c164718`) returns a fresh `BundleAdjustmentOptions` populated from `IncrementalPipelineOptions` fields. The set of fields it copies includes the refine_* booleans, the per-call iter caps, the function tolerances, and `ba_use_gpu`. It does **not** copy `linear_solver_type`, `preconditioner_type`, or `auto_select_solver_type` -- those defaults stay as constructed (`auto_select_solver_type = true`, which at our scale resolves to `SUITE_SPARSE`). There is no Python-side path through `pycolmap.incremental_mapping()` to override the linear-solver choice for global BA. The `OptionManager` indirection that the COLMAP CLI uses to inject these is not exposed in the pybind11 surface for `incremental_mapping`.

**cuDSS / GPU BA is equivalent to SuiteSparse at our problem size.** A custom pycolmap wheel built against Ceres+cuDSS was measured on capture `68cd9dfd` (n=318 cameras, RTX 4080) and produced no measurable wall-clock improvement vs. SuiteSparse. The custom-wheel infrastructure has been removed; not worth re-pursuing unless problem size grows by an order of magnitude.

**GLOMAP cannot replace incremental SfM for our use case.** `pycolmap.global_mapping()` (the GLOMAP entry point) does not apply pose-prior position residuals during its bundle-adjustment stage. Priors are only fed into rotation averaging (`colmap/sfm/global_mapper.cc:113-122`); the BA stage calls plain `RunBundleAdjustment` without prior residuals (`global_mapper.cc:324-325, 360-361` contain TODOs explicitly noting this is unimplemented). For ARFoundation mono captures, priors are the only thing pinning scale and absolute pose, so a GLOMAP run would float the entire reconstruction during BA. Incremental SfM is the only viable path while GLOMAP lacks priors-in-BA support.

**Rig refinement is disabled throughout.** `pycolmap.incremental_mapping` runs with rig refinement disabled (`ba_refine_sensor_from_rig=False`, `constant_rigs` populated with the rig ids), so `sensor_from_rig` keeps the values `apply_rig_config` wrote. A final standalone `bundle_adjustment` with rig refinement re-enabled against the converged geometry is deliberately not run: on large captures it ran over 30 minutes with no progress callback and exceeded the lease timeout.

**`mapper.ba_global_ignore_redundant_points3D = True`.** Two-stage solve: BA without redundant 3D points first, then refine pruned points with everything else fixed. Same final geometry, smaller main problem. Activates only when the reconstruction has at least 10 registered frames (COLMAP-side gate).

**`bundle_adjustment_global_max_refinements` is hardcoded at 3.** Below COLMAP's default of `5` but above the dev-time minimum of `1`. Each refinement is one full BA solve plus `CompleteAndMergeTracks` plus outlier filter; three refinements buy the outlier-discovery a multi-refinement schedule provides per global-BA event at a known ~20% wall-time cost that we accept on every run. Not a `ReconstructionOptions` knob — `BUNDLE_ADJUSTMENT_GLOBAL_MAX_REFINEMENTS` in `options_builder.py`.

**Pair generation is sequential + retrieval; pair acceptance is not gated by priors.** Two frame-pair sources cover complementary failure modes. **Sequential** (within each rig, each frame paired with the subsequent frames until their cumulative along-trajectory translation from it exceeds `sequential_window_m`) builds the temporal backbone and catches rapid intra-frame rotation and near-stationary moments — where little baseline accumulates, so the window reaches many frames ahead. **Retrieval** (top `retrieval_neighbors` per image by global-descriptor cosine similarity, self-pairs excluded and candidates scoring below `retrieval_min_score` dropped) covers cross-trajectory loop closures where VIO drift is large enough that along-trajectory distance no longer identifies revisits — descriptor similarity is the only available signal at that range. The two sources union with the intra-frame stereo source and dedup at the end (`SOURCE_PRECEDENCE` breaks ties); two-view RANSAC is trusted as-is — no prior-rotation gate between `estimate_two_view_geometry` and the database write. Priors-as-pair-gen-signal is structurally separate from priors-as-BA-constraint: a drifted prior at pair-gen time costs a verification miss, not a poisoned global geometry.

**Per-frame pose uncertainty (Mahalanobis pair gating) is deliberately not pursued.** A whitened residual gate was prototyped and removed. The ZED SDK only computes `Pose.pose_covariance()` when `PositionalTrackingParameters.enable_area_memory = False`; the capture tool's zed actor (placeframe-capture-tool repo) inherits the SDK default `True` so the field reads zero. Disabling area memory imposes unbounded VIO drift — Jinyu et al. (Sensors 2022, indoor ZED 2 benchmark with loop closure disabled) measured 1.0% translational drift over a 145 m corridor, 5.5% over an 84 m hallway, and 40% over a 514 m outdoor walk, with rotational error dominating the failure mode. That rotational drift is exactly the signal a Mahalanobis gate would consume, so degrading the prior to feed the gate is perverse. ARFoundation exposes no covariance at any layer (no ARKit, no ARCore numeric uncertainty), so a Mahalanobis branch would only ever be a partial cover, with a flat-angle fallback needed anyway. No published end-to-end pipeline feeds per-frame VIO covariance into COLMAP BA or a pre-BA pair gate; the dominant pattern is a single static sigma, which is what `pose_prior_position_sigma_m` already is. If revisited, the integration point is COLMAP's existing `PosePrior.position_covariance` (per-image 3×3, ingested by `pose_prior_mapper`), not a hand-rolled pair-time gate.

**Captures arrive as a single continuous trajectory in one coordinate frame.** Each capture's `frames.csv` reports every pose in one frame: no `segment_id` column, no per-segment Sim3 grouping. The reconstructor reads one continuous prior trajectory per rig. Considered and rejected: exposing capture-side discontinuities (VIO loop-closure jumps, multi-anchor handovers) to the reconstructor as segmented priors. `pycolmap.PosePrior` exposes only `position` + `position_covariance` + `coordinate_system` — no trajectory-rig primitive; the existing `Rig` class is a *sensor* rig with fixed relative poses (e.g. ZED stereo baseline), not a trajectory grouping. The only ways to implement "rigid within segment, Sim3 between segments" are (a) submap reconstruction + `estimate_sim3d` merge — a custom SfM pipeline — or (b) outer BA → per-segment Procrustes → rewrite-priors loop — a research project. Neither is right-sized. The contract pushes discontinuity management capture-side (ARFoundation `CameraProvider.AnchorChain` for mobile, ZED area memory for box captures).

**Two pair-graph follow-ons explicitly deferred.** (1) *Registration-gap chord constraint* for content-impoverished spans where N consecutive frames fail to register (blank file-cabinet panels, striped wallpaper, ceiling tiles) and the survivors on either side have no shared observations to tie them together. `pycolmap` exposes no relative-pose residual API, so the constraint can't be wired through the existing surface — real options are a feature-extractor upgrade for low-content scenes, a register-on-prior fallback (risks injecting weakly-constrained frames into BA), or a post-hoc rejection (doesn't recover the map, just refuses to ship a wrong one). None is small. (2) *Frame-level post-BA position guard* — a finer-grained reject against the priors has the same architectural defect as a map-level RMS gate (priors-as-truth false-positives on correct loop closures), and no recovery path exists for the cases it would flag.

**`deterministic_seed` is the single reproducibility knob.** `ReconstructionOptions.deterministic_seed: int | None` is the only way to request a reproducible reconstruction. When set, the value pins the PRNG seed for the pipeline / triangulation / RANSAC AND forces single-threaded BA (`num_threads = 1` on both `IncrementalPipelineOptions` and the inner `mapper`). When `None`, the reconstruction is non-deterministic. The two older fields this replaces (`random_seed` and `single_threaded`) were footguns. `random_seed` alone was a lie: BA thread scheduling still varied between runs, so reruns drifted despite a pinned seed. `single_threaded` alone was a lie: each run drew a fresh PRNG seed, so reruns drifted despite pinned threading. Every "interesting" state of the original pair was the paired state; collapsing eliminates the broken-but-plausible combinations.

### Manifest in S3 as the round-trip for `ReconstructionOptions`

**Context:** `ReconstructionOptions` is a per-job request envelope with ~20 nullable fields. It needs to travel from the API (request-time) to the reconstructor (run-time) and survive in storage for later inspection. The two candidates were: mirror as SQL columns, or write into S3 alongside the artifacts.

**Constraint:** Store the full options structure in the row's `manifest` JSONB column under `Manifest.options`. The reconstructor reads it from the lease response; the API writes it at create-time. `held_out_frame_timestamps`, `is_indoor`, and post-run `ReconstructionMetrics` follow the same pattern.

**Consequences:** No schema migration for new option fields. The manifest is the single source of truth for "what was requested." Trade-off: options cannot be indexed in SQL; queries like "find reconstructions with random_seed=42" require a JSONB scan. Acceptable because options are inspected per-row, not filtered at scale.

### Map-frame alignment via per-frame gravity + first-frame origin

**Context:** The map's down axis and origin are downstream contracts: Cesium georegistration and AR vertical overlay expect a gravity-aligned map, and the localizer's `camera_from_map`-as-`camera_from_world` shortcut expects the first registered frame to sit at the origin. Multi-camera captures get metric scale from the rig baseline and loop closure from content retrieval, so position priors are not needed for either — and on captures where VIO area memory fails to close a revisit, position priors actively poison BA. The map-frame alignment mechanism therefore must work identically with priors on or off.

**Constraint:** Capture writes per-frame gravity (unit down in rig-local coords) into `frames.csv`. Post-SfM, the reconstructor builds one `Sim3d` whose rotation is the solution of `Rotation.align_vectors([0, 1, 0], median_per_component(gravity_samples_in_recon_world))` and whose translation places the first registered frame's center at the origin after rotation. Multi-camera captures (priors off) and single-camera captures (priors on) use the same mechanism; the only difference is whether `PosePrior` position rows were written during the BA phase. When no frame carries a gravity sample, rotation falls back to identity and `gravity_aligned_in_map_frame=False` lands in metrics.

**Consequences:** Median across the trajectory absorbs per-frame IMU noise and SDK cold-start drift; outlier frames (motion blur, brief tracking glitches) don't tilt the whole map. The "first registered frame == map origin" contract still holds. On the priors-on path, `pose_prior_position_sigma_m` remains a tunable: too tight forces VIO drift into the map, too loose lets the reconstruction float. The Umeyama best-fit of map centers to position priors is computed (priors-on path only) and surfaced as `prior_drift_residual_rms_m` / `_max_m` — a per-capture diagnostic for the calibration-corpus filter, never applied.

### The reconstruction-quality metrics are diagnostics, not gates

**Context:** `metrics_builder.py` emits a `ReconstructionMetrics` bundle — verified-match rates and per-pair inlier statistics, registration count and rate, reprojection-error percentiles, and the prior-drift Umeyama residual. The tempting expectation is that one of these grades whether a reconstruction is good enough to ship to a localizer client. None does. Each was tried as a gate and each grades something other than global geometric correctness.

**Constraint:** Treat every emitted metric as a per-reconstruction diagnostic, never as a ship/no-ship gate.

- **Prior-drift residual** (`prior_drift_residual_*_m`) and **Umeyama-fit scale** grade recon-vs-VIO-prior disagreement. On any capture whose VIO drifted, a correct loop-closed reconstruction *must* disagree with the priors by meters at the revisit — so these false-positive on exactly the reconstructions the pipeline exists to produce.
- **Reprojection error** grades whether BA converged cleanly, not whether it converged to the right global geometry: a meter-scale mid-trajectory teleport still has sub-pixel reprojection at both of its endpoints.
- **Registration count / rate** grades nothing about correctness — COLMAP registers 100% of images into a geometrically wrong map just as readily as into a right one.
- **Verified-match rate** and per-pair inlier statistics grade pair-input quality (how often `estimate_two_view_geometry` accepts a pair), not the assembled map.
- **Track-extent metrics** (long-range-track count, track-extent percentiles) are structurally blind to the dominant small-capture failure: an aliased pair registers its frame through COLMAP's structure-less PnP fallback and contributes ~0 tracks, so any track-based diagnostic is dominated by healthy frames and cannot see the teleport. A convex-hull-volume metric had the sharper version of this defect — a single teleport inflates the hull — and was removed (`fcee131c`).

**Consequences:** The one physical-world signal available without invoking the localizer is a *necessary* condition, not a sufficient one: a consecutive-keyframe center-to-center distance implying a sustained speed above the ~2.5 m/s indoor-handheld ceiling is a BA local-minimum teleport (healthy captures peak near 1.5 m/s; degenerate ones spike to 5–17 m/s). It catches gross teleports; it cannot catch a globally rotated-or-scaled map, a point cloud full of phantom 3D points the localizer can't match against, or any failure that doesn't surface as a per-pair velocity spike. The sufficient check — pose error of held-out frames localized against the finished map, truth being their capture-side priors — is what the `held_out_frame_timestamps` protocol (above) is the hook for.

### Retrieval is the verification-resistant pair source

**Context:** Pair generation draws from sources with qualitatively different *error* modes, and per-pair two-view geometric verification (RANSAC on the essential/fundamental matrix) is the one filter every candidate passes through. Whether that filter suffices depends on the source. The tempting move — tighten per-pair inlier thresholds until bad pairs fall out — works for some sources and fails for the one that produces the dominant failure mode on small dense indoor captures.

**Constraint:** A wrong **sequential** pair is wrong because the two frames look at unrelated scene (temporal/trajectory adjacency broke down); unrelated scene does not fit a coherent two-view geometry, so RANSAC rejects it cheaply. These sources' errors are self-rejecting. A wrong **retrieval** pair is wrong because of *visual aliasing*: two different places that look alike — repeated office decor, or a dark exposure-collapsed frame whose global descriptor degenerates to gross layout and matches a bright hallway elsewhere. Aliased pairs carry high inlier counts and fit coherent two-view geometries; they are geometrically self-consistent and survive every per-pair threshold that does not also kill genuine wide-baseline loop closures. Retrieval's errors are verification-resistant.

**Consequences:** Per-pair geometric verification is necessary but not sufficient for retrieval pairs — the aliased pair is a needle that is itself made of hay, so no inlier-count threshold isolates it. Distinguishing a true loop closure from an alias requires a second signal independent of the pair's own two-view geometry — some evidence that the two frames are plausibly at the same physical place — because descriptor similarity alone cannot tell them apart. This is the structural reason the reconstructor cannot lean on a single global inlier threshold the way pure-SfM tools do on curated input.

## See also

- `workloads/AGENTS.md` -- stack-level data flow, S3 bucket layout, and the multi-service relationships this reconstructor sits inside.
- `workloads/AGENTS.md` (Debugging) -- operator runbook including the "`sfm_model/` presence means SfM completed regardless of DB status" recovery hazard.
- `workloads/lease-server/AGENTS.md` -- the lifecycle law (fencing, refusal channel, heartbeat/timeout, error budget, reaper). The state machine itself is `workloads/lease-server/src/routers/leases.py`.
- `packages/python/core/src/placeframe_core/reconstruction_options.py` and `reconstruction_metrics.py` -- the shared option / metric schema. The reconstructor reads options, writes metrics; both flow through the row's `manifest` column.
