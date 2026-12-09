# FAQ and known limitations

The honest limits of Placeframe as it ships: the scale it is built for, the one-machine GPU model, the decisions the capture app deliberately does not expose, and the parts that are placeholder or non-deterministic today. Read it before you put real capture work or real users on a deployment. Every limit here is shipped behavior, and the fix path is named where one exists.

## The scale envelope

Placeframe is built and tested for room and building scale. Captures in the tens of meters, walked with a phone or the ZED box, are what the pipeline and its accuracy expectations are tuned to. Up to about 20 m, typical vertical overlay error stays in single-digit centimeters, with a worst case around 17 cm on multi-room maps. That error tracks how well the capture device's gravity estimate holds over the walk. Larger environments are not a tested shape.

Deployment scale has its own envelope, and the localizer is where it shows. The tested deployments hold a small number of maps, and the localizer assumes exactly that:

- The first query against a map pays a download. The localizer pulls the map's artifacts from the object store on first use, and every later query hits the cache. The [backup and data lifecycle page](backup-and-data-lifecycle.md) lists what a map's artifact prefix holds.
- The map cache is unbounded. Nothing ever evicts a map, there is no size cap and no idle timeout, so every map a replica has served stays in its memory and under `/tmp/reconstructions` inside the container until the process dies.
- Restarts clear the two at different times. A container restart empties the in-memory cache. The `/tmp` directory clears only when the container is recreated, which is what a values change followed by `uv run boatyard up` does. The orchestrator's stop and start leaves the directory in place.
- Each replica caches independently. Scaling the localizer to N replicas duplicates the map memory N times, because there is no shared cache.

## One host, one GPU

The compose tier orchestrates one Docker host, and its slot model describes one GPU card: `GPU_SLOTS` counts how many localizer and reconstructor containers fit on that card, and the pins split the slots between the two classes. The orchestrator's reach ends at its own host, because it drives that host's Docker daemon, and no compose mechanism spans machines. A multi-machine deployment is the Kubernetes tier, with its own limits below.

Three consequences worth knowing before you size a deployment:

- The knobs count containers, not memory. VRAM arithmetic is deliberately refused, because per-replica footprints vary and the GPU's caching allocator misreports free memory. An operator's "three of these fit" is the honest unit, and megabyte budgeting errs toward out-of-memory kills.
- The reconstructor holds one job at a time per replica. A second concurrent reconstruction needs a second replica, and horizontal scale is the only scale.
- The localizer serves from a single worker, so requests serialize on the event loop. The GPU is the bottleneck either way, and more workers would only move the queue.

One more, easy to hit after a tuning session: policy overrides are in-memory. A pin or timer changed through `uv run gpu-policy` or `PATCH /policy` evaporates when the orchestrator restarts. The durable path is editing `boatyard.values.yaml` and bringing the stack up again.

## The Kubernetes tier has fixed localizer routing

The [deployment shapes page](../Deployment/deployment-shapes.md) covers how the Kubernetes tier differs from the single-machine tier. The operator-facing consequences:

- No gpu-orchestrator exists there, because the service is a machine-scoped mechanism. The pin policy, `uv run gpu-policy`, and the demand-driven container swap are compose-only.
- The localizer's replica count is a fixed value from the values file, always running. Query demand never changes it, and the API routes straight to the Service in front of the pods.
- The reconstructor scales to zero and back through KEDA. The cluster must have the KEDA operator installed, or the reconstructor stays at zero replicas and nothing reconstructs. The committed manifest caps that scaling at 8 replicas.

## The capture app has no reconstruction knobs

This is deliberate. The capture app is a capture tool, not a tuning surface, and every decision that shapes a reconstruction lives server-side:

- Reconstruction options ride the API request that creates the job. Any option can be overridden on a rerun, and the [troubleshooting page](troubleshooting.md) holds the queue-a-rerun recipe.
- Keyframes are picked by a server-side pre-pass over the capture's motion, keeping frames at least 0.1 m of device translation apart by default. The spacing is a per-job option on the API, not a setting in the app.
- Priors are derived from the rig, not chosen. A capture whose rig carries more than one camera runs bundle adjustment without position priors, because the stereo baseline anchors metric scale. A monocular capture runs with priors, because they are its only scale source. No field on any request changes this.

## The capture tier ships as a matched set

The phone app, the ZED box appliance, and the server are versioned and released as a matched set. Plan an upgrade as one motion across the three, and keep the phone and the box on the release the server expects. Client libraries pin exact versions, as the [Unity page](../Integration/unity.md) notes.

## Textureless and repetitive scenes

Two failure shapes are structural to the pipeline, and both favor a manual audit before you trust the map:

- Content-free spans can drop out. A stretch of blank wall or ceiling tiles may fail to register, and the frames on either side can end up unconnected, which leaves a split or wrong map rather than a smaller right one.
- Visually identical places can alias. Pair generation proposes loop closures by descriptor similarity, and two different places that look alike produce a pair that is internally coherent, so it survives geometric verification. No inlier threshold separates a true revisit from an alias.

The [troubleshooting page](troubleshooting.md) holds the reconstruction audit recipe that surfaces both, through loop-closure drift, capture teleports, and the trajectory shape report.

## There is no automatic quality gate

> [!WARNING]
> A `succeeded` reconstruction row means the pipeline finished and reported success. Nothing in the row or its metrics grades the map's geometry.

Every emitted metric is a diagnostic, and each grades something other than global correctness: reprojection error grades whether bundle adjustment converged, registration count grades nothing about correctness, and prior-drift residuals disagree with correct loop closures by design. The cheap physical signal, consecutive-frame speed spikes, catches gross teleports only. The sufficient check is localizing held-out frames against the finished map, and nothing runs it for you automatically. Until you run one, shipping a map is your decision, made with the audit recipe, not a threshold the system enforces.

## The confidence calibration is a hand-tuned placeholder

The numbers that gate each localization and scale its reported covariance come from a calibration artifact baked into the localizer image, and the shipped artifact is a stopgap: hand-tuned, fitted against no corpus, with a sample count of zero. The loose gate runs on a single feature, the inlier count, and the tight gate is a no-op. The covariance floors do encode the fix-to-fix scatter seen in recorded runs, so client filters behave sanely, but neither tolerance gate is trustworthy yet. Replace the artifact by running `uv run fit-calibration` against a ground-truthed capture corpus before relying on either gate.

## Reruns are not reproducible by default

A reconstruction is non-deterministic by default. Bundle adjustment thread scheduling and the random draws inside RANSAC vary between runs, so rerunning the same capture with the same options produces a different map. The single reproducibility knob is `deterministic_seed`: set it on the options, and the run pins both random number generators and forces single-threaded bundle adjustment, paying for it in wall time.

The localizer makes the opposite trade. It seeds every request but leaves full GPU determinism off, because that costs 10 to 30 percent in latency, so the same query can return slightly different poses below the inlier threshold. Localization results are stable in practice for the cases the evaluation cache keys on, not bit-identical by contract.

## Platform support today

Two first-class capture platforms exist, Android Mobile and Magic Leap 2, and any other platform needs a custom camera provider on the core package. The [Unity page](../Integration/unity.md) holds the platform table. On the server side, CUDA is the primary GPU path and the ROCm variant is experimental.

## See also

- [Monitoring](monitoring.md): where every service logs, and the 30-day log retention limit.
- [Troubleshooting](troubleshooting.md): the audit, rerun, and GPU-timeline recipes this page keeps pointing at.
- [Backup and data lifecycle](backup-and-data-lifecycle.md): what a map's artifacts are, which is what the localizer cache grows with.
- [Security](security.md): the anonymous-mode boundaries and the docker-socket trust that one-host orchestration rests on.
- [Deployment shapes](../Deployment/deployment-shapes.md): the Kubernetes tier's shape and the KEDA dependency.
