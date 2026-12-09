# Architecture

A Placeframe deployment is a set of cooperating services on one Docker network. The API fronts every client, a Postgres-backed work queue schedules reconstruction, and two GPU services build maps and answer localization queries against them. A small control plane fits both GPU workloads onto one card. This page explains how the pieces connect and why they are shaped the way they are. The Deployment and Operations sections tell you what to do with a running stack. This page tells you what you are looking at.

## The services

| Service | Job |
|---|---|
| `api` | The user-facing REST surface: users, captures, maps, localization. Every client reaches the stack through it. |
| `lease-server` | The control-plane work queue for reconstruction. It grants leases, fences worker writes, and owns pause and resume. |
| `reconstructor` | The GPU worker that turns a capture into a sparse 3D map. It claims work from the queue and uploads artifacts to the object store. |
| `localizer` | The GPU service that answers localization queries. It matches a query image against a stored map and estimates a 6-DOF pose. |
| `gpu-orchestrator` | The single-host control plane that decides how many localizer and reconstructor containers run, then starts and stops them. |

The public entry point, the edge, is not one of these images. boatyard emits it when the stack comes up, from the routes in your values file, so the repo ships no edge container. The [deployment shapes page](../Deployment/deployment-shapes.md) covers what routes through it.

Three kinds of support services ride behind those five. PostgreSQL holds every row. SeaweedFS, an S3-compatible object store, holds every blob: capture tars, map artifacts, and logs. Keycloak, the OIDC identity provider, and the ngrok tunnel relay mount only when their bundles are selected. One-shot jobs run at bring-up to create the database, apply the schema, and create the object-store buckets, and a further one-shot job configures the Keycloak realm when that bundle is selected. Logs from all five services flow through the Alloy relay into Loki, and the [monitoring page](../Operations/monitoring.md) holds the query side.

## The data flow

Three paths move everything the stack carries:

```
CAPTURE
  phone -- capture tar --> api -- row + blob --> object store

RECONSTRUCTION
  api -- pause and resume --> lease-server -- lease grant --> reconstructor
                                    |         ^
                                    |         +  progress and result
                                    |
                                    +  queue counts --> gpu-orchestrator
  reconstructor -- reads the capture tar, writes map artifacts --> object store

LOCALIZATION
  client -- query image --> api -- address request --> gpu-orchestrator
                               |
                               +  query image --> localizer -- pose --> api --> client
  object store -- map artifacts --> localizer
```

**Capture.** The capture app records images plus per-frame sensor poses and uploads them as one tar. The API stores the tar unmodified and inserts a reconstruction row in the queued state. The capture tier, the phone app and the ZED box appliance, is a separate repository feeding this same path.

**Reconstruction.** The reconstructor polls the queue, claims the oldest queued job, downloads the capture tar, and builds the map. It uploads artifacts as it goes and reports progress and the result through the same queue. The [reconstruction page](reconstruction.md) follows one job end to end.

**Localization.** A client posts a query image to the API. The API asks the gpu-orchestrator for the address of one healthy localizer, forwards the image to that replica, and returns the pose. While the localizer pool is still scaling up, the API answers with a 503 and a `Retry-After` hint instead of an error, so a cold start reads as wait, not broken. On the Kubernetes tier there is no orchestrator and the API forwards straight to the always-on localizer, as the [deployment shapes page](../Deployment/deployment-shapes.md) covers.

## The lease and worker-pull model

Reconstruction work is pulled, not pushed. The reconstructor polls, and no orchestrator service assigns jobs. The design goal is at-most-once execution of jobs that run for minutes and must survive restarts. A Postgres row claimed under a row lock that skips rows another worker is already claiming gives all three properties, and the row itself is the single authority for job ownership, intent, and progress. There is no separate lease table and no message queue, just the row and the endpoints that transition it.

Two columns of that row carry the whole state. The status column is the lifecycle: queued, paused, working, succeeded, failed. The phase column is display state, worker-reported through progress writes as the pipeline moves through its stages.

Every grant increments a lease attempt number, and every worker write echoes it. A write lands only on a working row whose attempt matches the echo. A stale echo, a queued row, a paused row, or a terminal row is refused with a 409 that carries a reason. This fence is what makes at-most-once real: an evicted worker cannot write over its successor, and a worker that arrives late after being declared dead is refused rather than believed.

Liveness is a heartbeat. The worker re-sends its last progress update on a floor cadence, and the queue stamps the heartbeat on every accepted write. A worker that vanishes without a signal stops heartbeating, and the next queue poll reaps its row. Workers are untrusted reporters that can vanish, go silent while healthy, or arrive late after being declared dead. The row, not the worker, is the record.

## The gpu-orchestrator's reconcile loop

Both GPU classes run as pools of containers created at bring-up, all stopped. The gpu-orchestrator runs a loop: observe the pools, compute the desired counts, converge to them by starting and stopping pool members. It never creates containers. A stopped container holds no GPU reservation, because device requests belong to running containers only, so keeping a stopped pool is free.

Three numbers divide the card. `GPU_SLOTS` is the boot-time fact of how many of these workloads fit. The two pins are the operator's reservations, floors rather than ceilings: pinned containers run regardless of demand. Demand steers only the unpinned remainder, and it arrives through two seams. Every address request from the API is a localization heartbeat, active for an idle window. The queue counts are batch demand, where queued or in-flight work counts as demand and a paused row counts in neither.

One rule carries the scheduling philosophy: when both demands are active, the unpinned slots go to the localizer, because interactive latency outranks preemptable batch. Pins are what make that safe. A pinned reconstructor keeps making progress through localization traffic, and a pinned localizer is always warm. When nothing demands anything, the loop still keeps one warm localizer as the front door, so the first query does not pay a cold start.

Scaling the reconstructor down is deliberately not the orchestrator's write. It stops the container with SIGTERM, and the worker's own eviction handler preempts its lease back to queued. The orchestrator never writes to the job lifecycle. The corollary works the same way in reverse: a paused row exerts no batch demand, so the loop reclaims the reconstructor's slot, and eviction is the expected response to every pause.

Two failure positions shape the loop. A failed queue poll keeps the previous counts, because reading unreachable as no-demand would preempt running work during every lease-server restart. And the address answer is health-gated: the loop returns the address of one specific healthy replica, rotating among them. A starting replica is reachable through DNS while its models still load, and service-level DNS would spread queries onto that cold replica.

A full-card pin, every slot pinned to one class, is representable rather than forbidden. It is the class-pause verb: the other class cannot run at all, and no retry changes that. The API reflects the pinned-out state on queued rows, so a waiting job reads as waiting for the GPU rather than sitting at a queue position that will never drain. The [FAQ](../Operations/faq-known-limitations.md) homes the operator consequences of the one-host slot model.

The orchestrator is compose-only. It drives one host's Docker daemon, so it cannot exist on the Kubernetes tier, where the scheduler and KEDA own activation. The [deployment shapes page](../Deployment/deployment-shapes.md) covers that tier.

## Why it is shaped this way

**The lease-server has no authentication, because the network is the boundary.** The lease endpoints are an in-cluster control plane that carries no user identity. An earlier design ran the lease routes on the API and authenticated the reconstructor with a machine token, but the middleware extracted a subject claim that nothing read: no row was keyed on it, and no authorization branched on it. The ceremony verified nothing the callers used. The right boundary for service-to-service traffic inside the deployment is the network, so the lease-server binds only to the Docker network, publishes no host port, and sits behind no gateway route. The [security page](../Operations/security.md) covers the operator side of that position.

Running the queue as its own service rather than a second listener inside the API buys three more things. A bug in lease handling cannot crash user-facing routes. The queue restarts and redeploys independently. And its image stays small, free of the auth stack and the API console. The split shows up in code generation too: the lease-server has its own generated client, so the API's clients never advertise lease routes they cannot reach.

**Blobs live in an S3-compatible object store, because the S3 API is the portable part.** SeaweedFS serves the S3 API, so captures, map artifacts, and logs share one storage backend on a single host, and the same services can move to a managed object store later without a data migration. The prefix-keyed layout does real work as well: everything for one reconstruction lives under one prefix, so the localizer's map download and the deletion cascade are single-prefix operations. The [backup and data lifecycle page](../Operations/backup-and-data-lifecycle.md) maps the buckets and the deletion order.

**The GPU services split off the API, because they fail differently.** The reconstructor and the localizer hold GPU memory for minutes at a time, where the API's request loop is measured in seconds. They ship dependency stacks the API does not carry, the structure-from-motion pipeline and the GPU builds of the feature models. And a crash or an out-of-memory kill in a GPU workload is a routine event that must not take request handling down with it. Separate containers make those differences invisible to the API's availability.

## When this matters to you

- If you operate a deployment: pause is eviction-shaped by design, and resume continues the job rather than restarting it. Scale-down preempts work instead of failing it. Queued rows can wait on a pinned-out card. The [FAQ](../Operations/faq-known-limitations.md) homes the one-host consequences, and the [troubleshooting page](../Operations/troubleshooting.md) holds the audit recipes.
- If you integrate a client: everything goes through the API, including localization, which is why a warming localizer reads as a retryable 503 rather than an error. The [client authentication page](../Integration/client-auth.md) covers the auth shapes your client meets there.

## See also

- [Reconstruction](reconstruction.md): the pipeline story, from capture tar to localization-ready map.
- [Deployment shapes](../Deployment/deployment-shapes.md): the Kubernetes tier, where the GPU services schedule differently.
- [Security](../Operations/security.md): the network isolation this architecture leans on.
- [Monitoring](../Operations/monitoring.md): where each service logs and how to read it.
