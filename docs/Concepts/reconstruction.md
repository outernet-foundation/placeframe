# Reconstruction

A reconstruction turns a capture into a sparse 3D map the localizer can serve. The capture is a tar of camera images plus per-frame poses from the capture device's visual-inertial odometry. The reconstructor is a single-job GPU worker that claims the work from the queue, runs the pipeline below, uploads artifacts as it goes, and reports the result. This page follows one job end to end and explains why each stage is shaped the way it is.

## The pipeline

```
  canonicalize the images
          |
          v
  extract local and global features
          |
          v
  generate candidate pairs
          |
          v
  train the OPQ rotation and the product quantizer
          |
          v
  match the pairs
          |
          v
  verify two-view geometry
          |
          v
  structure from motion
          |
          v
  align the map frame and upload the artifacts
```

What each stage does:

- **Canonicalization** decodes the capture's images and normalizes them, applying each camera's recorded rotation, so every later stage sees a common image basis.
- **Feature extraction** runs a neural keypoint detector over every image. Each image gets local descriptors for matching and one global descriptor for retrieval.
- **Pair generation** decides which image pairs are worth matching before any matching happens. Three sources feed it: stereo pairs between the cameras of one frame, sequential pairs between frames near each other along the trajectory, and retrieval pairs between images whose global descriptors are similar. Retrieval is how loop closures get proposed, because descriptor similarity is the only signal that still works where trajectory distance has drifted past a revisit.
- **Compression training** learns the OPQ rotation and the product quantizer from the extracted descriptors, then encodes every descriptor into short codes.
- **Matching** runs the descriptor matcher over the candidate pairs and keeps the keypoint correspondences.
- **Geometric verification** runs RANSAC on each matched pair and keeps only pairs whose correspondences fit a coherent two-view geometry. The survivors and their matches land in the structure-from-motion database.
- **Structure from motion** registers the frames incrementally through the SfM engine, triangulates the point cloud, and refines the whole geometry through bundle adjustment.
- **Map-frame alignment** rotates and shifts the finished reconstruction into the map frame, the step a later section covers.

Every checkpointed stage writes its output as shards, and each shard carries a marker once its uploads have all landed. The marker is the commit point: a half-written shard has no marker, so a re-run ignores and overwrites it. A job that dies mid-run and requeues resumes from the markers instead of starting over, which is what makes preemption and crash recovery cheap. The [troubleshooting page](../Operations/troubleshooting.md) covers reading a job's artifacts to see how far a run actually got.

## Why the stored descriptors are compressed

The matcher needs descriptors for every image in the map, and descriptors are the largest thing a map stores. The pipeline ships them compressed: an OPQ rotation reorients the descriptor space, and a product quantizer then encodes each rotated descriptor as a short byte code. Plain product quantization splits each descriptor vector into fixed chunks and quantizes every chunk independently, so its error is dominated by whatever the chunks leave unbalanced. The learned rotation spreads the information evenly across the chunks first, which lets the same short code carry far more of the original descriptor.

Quantization shrinks the per-image descriptor storage by roughly 30 times, with a precision floor. The design accepts the floor because the matcher tolerates it in this direction: query descriptors are extracted fresh and never quantized, so only the database side pays the compression. The localizer reads the rotation and the quantizer as part of the map artifacts, decodes the codes back into descriptors when it loads the map, and matches full-precision queries against them.

The [backup and data lifecycle page](../Operations/backup-and-data-lifecycle.md) lists what a finished map's artifact prefix holds.

## Priors on or off, decided by the rig

The capture's per-frame poses can enter the pipeline in two places, with very different sensitivity to drift in those poses. Pair generation consumes them as a signal for choosing candidates, where a few meters of bidirectional drift costs only a handful of cheaply rejected pair tests. Bundle adjustment consumes them as a quadratic position loss, where meters of drift in the priors inject the same meters of error into the global geometry.

The pipeline therefore follows the rig, not a policy. A capture whose rig carries more than one camera runs bundle adjustment without position priors, because the stereo baseline between the cameras anchors metric scale, and drifted priors could pull a loop-closed map away from the geometry the images themselves support. A monocular capture runs with priors, because they are its only source of metric scale and absolute pose. Pair generation consumes the trajectory translations on both paths. The reconstructor computes the split from the rig at load time, and the [FAQ](../Operations/faq-known-limitations.md) states the operator-side consequence.

## Keyframes picked by motion

Feature extraction and everything downstream see only keyframes, chosen by a pre-pass over the recorded per-frame translations. The first frame of each rig is always kept. Each later frame is kept only when it has moved far enough from the last kept keyframe, and the frames in between are dropped.

Distance is read from the device's own translation estimate rather than measured from the images. An earlier selector measured apparent motion in the images, optical flow integrated over the frame, and it failed in three distinct ways. Apparent motion is baseline-blind, so pure rotation in place produced clusters of zero-baseline keyframes, pure forward motion produced too few keyframes, and textureless walls forced the selector to keep every frame through its failure fallback. Reading the device's recorded translation measures the actual camera baseline directly and sidesteps all three.

## The map frame: gravity down, first frame at the origin

Structure from motion produces a reconstruction in an arbitrary coordinate frame. One final similarity transform puts it into the map frame the localizer and the clients expect, and the transform is chosen from two facts.

The rotation is chosen so the map's down axis agrees with gravity. Every frame's recorded orientation implies a down direction in that frame's local coordinates, and the median of those samples, projected into the reconstruction, is the map's gravity estimate. The median is deliberate: per-frame gravity estimates carry sensor noise, motion-blur outliers, and the capture device's cold-start drift, and the median absorbs all three where a mean would tilt with them.

The translation is chosen so the first registered frame's camera center sits at the origin. That anchor fixes the map frame to the capture: a pose reported in the map frame is directly comparable with the capture's recorded poses for the same device, which is what map validation against the capture relies on.

The gravity axis matters because augmented-reality content hangs on the map's vertical axis. Any tilt between the map's down axis and true down becomes vertical overlay error, and the error grows linearly with horizontal distance from the origin: a half-degree of tilt costs centimeters of vertical error at room scale. The alignment runs the same way with priors on or off, because it derives from the recorded orientations, not from the position priors. The [FAQ](../Operations/faq-known-limitations.md) homes the accuracy envelope this alignment is tuned for.

## The lease lifecycle

A reconstruction row moves through five states: queued, paused, working, succeeded, failed. The status column carries the lifecycle. The phase column carries display state, the worker's report of which stage is running and how far. Every non-terminal transition preserves display state, and terminal reports clear it. The split is why a resumed job reads as a continuation, with its stage label and progress intact, instead of replaying from the start.

**Claim.** The worker polls the queue. The grant goes to the oldest queued row under a lock that skips rows another worker is claiming, so replicas can poll the same queue safely. The grant increments the lease attempt and hands the worker the row's remembered display state, so the first progress write re-affirms the remembered position rather than zeroing it.

**Pause and resume.** Pause is an operator transition the queue owns, and the API submits it as a client. The worker learns of it through its next progress write, refused with a pause reason, and stops computing within about one item. Its uploaded work stays in place. The paused row exerts no batch demand, so the GPU orchestrator reclaims the worker's slot, and eviction is the expected response to a pause. Resume moves the row back to queued with its display state intact and its error budget reset, and the next claim picks up from the shard markers.

**Preemption.** A scale-down or a spot eviction stops the worker's container with SIGTERM and a stop budget. The worker stops claiming new jobs, unwinds the pipeline, drains its pending uploads within the budget, and returns its lease to the queue. Preempted work goes back to queued and never counts as a failure. A hard kill, with no signal at all, leaves the lease stale until the heartbeat lapses and the row is recovered on the next poll.

**The error budget.** Only error reports and recovered leases count, toward a cap of five. At the cap the row flips to failed instead of requeueing, so a job that dies repeatedly eventually stops instead of looping forever. A completed-but-unsuccessful run reports failure, which is a content verdict and never counts. Preemption is a scheduling decision and never counts.

The [architecture page](architecture.md) covers the queue's design, the fencing behind every one of these writes, and the GPU scheduling that decides when the worker runs at all.

## When this matters to you

- If you operate a deployment: pausing mid-run is safe, and resume continues the job. Scale-down and spot eviction are routine, not incidents. A row that fails repeatedly stops at the cap rather than looping, and the [troubleshooting page](../Operations/troubleshooting.md) holds the audit and rerun recipes.
- If you integrate against the API: the phase label on a row is display state, not lifecycle, and a succeeded row means the pipeline finished, not that the map is good. The [FAQ](../Operations/faq-known-limitations.md) homes that warning.

## See also

- [Architecture](architecture.md): the queue, the fencing, and the GPU scheduling this pipeline rides on.
- [FAQ and known limitations](../Operations/faq-known-limitations.md): the scale envelope, the quality-gate warning, and the reproducibility story.
- [Troubleshooting](../Operations/troubleshooting.md): the reconstruction audit recipe and the rerun recipe.
- [Backup and data lifecycle](../Operations/backup-and-data-lifecycle.md): what a finished map's artifact prefix holds.
