# gpu-orchestrator/

## What this is

The compose-only GPU control plane: a demand-driven reconcile loop that decides how many
`localizer` and `reconstructor` instances run (count allocation from three knobs) and
converges the instance pools to those counts. There is no mode vocabulary anywhere — no
`POST /mode`, no `/gpu-mode/*` gateway route, no `gpu-mode` verb, and no `GPU_CONTENDED`
anywhere in the tree. A compose-only score workload
(`stack/score/gpu-orchestrator.yaml`) carrying the `boatyard/docker-socket` annotation;
it is absent from the k8s rendering, where KEDA/scheduler own activation. This file
describes the shipped behavior.

## Shape

```
src/gpu_orchestrator/
|-- settings.py        pydantic-settings; boot values below the floors clamp with an Error log
|-- orchestrator.py    the control plane: the Orchestrator class (the reconcile loop and Docker
|                      actuation over instance pools), the demand predicates, and
|                      instances_by_service/_instance_number (instance listing and identity)
`-- main.py            the Litestar surface: wire models, routes, bootstrap and compose
                       discovery; delegates to the Orchestrator held in the module-global
                       `_orchestrator`
```

The split is one behavior class over one state object: `orchestrator.py` defines
`Orchestrator`, which owns the loop and the actuation, and `main.py` is the HTTP
surface plus bootstrap delegating to it. `bootstrap` (in `main.py`) validates
`Settings`, discovers the compose project, builds one `BootState` dataclass (docker
client, compose project, queue-poll httpx client, both service URLs, the five
runtime-mutable knob values), constructs the `Orchestrator` from it, stores it in the
module-global `_orchestrator`, and starts the loop task on `app.state`; every
handler first passes the unconfigured guard, which raises until bootstrap has run.
The loop state — queue sample, heartbeat, last-pass stamp, poll cadence, desired
counts, `effective_slots`, the two edge flags, poke event — lives as public instance
attributes on the `Orchestrator`, and the five knob values mutate `BootState` in
place (PATCH rewrites `idle_window_s`/`poll_interval_s`/`gpu_slots`/
`localizer_provision`/`reconstructor_provision`; the `boot_*` copies captured at
`Orchestrator` construction never move). The clock is constructor-injected
(`Callable[[], float]`, default `monotonic`): tests drive time through a fake clock,
not monkeypatching. `require_managed_pair` is a module function in `main.py` beside
`bootstrap` (its only production caller), the two demand predicates
(`localization_demand_active`, `reconstruction_demand_active`) are zero-arg query
methods on the `Orchestrator` reading the cached heartbeat age and queue sample
where they live, and `orchestrator.py` never imports from `main.py`. `BootState` is a
plain dataclass, not a pydantic model: nothing validates it, because everything in it
was already validated at `Settings` parse time. The other classes are pydantic
input-validation models — `QueueSample` doubles as the wire validation of the
lease-server's `/queue-state` response and the domain value the loop caches.

- **The loop** — one background task started at boot (`bootstrap` starts
  `Orchestrator.run_forever`). Each pass refreshes the queue sample on the poll
  cadence, lists the instance pools, computes `effective_slots` and the desired
  counts inline in the pass, and converges the diff. Boot repair is the first tick —
  there is no separate repair path. The wait between passes is an `asyncio.Event`
  with timeout at the poll interval; `/localizer-address` sets the event so the
  interactive path reacts in milliseconds. Pokes are never load-bearing:
  poke-triggered passes reuse the cached queue sample, and deleting the poke degrades
  to plain periodic behavior. A pass that raises is logged
  (`logger.exception`) and the loop continues — the top of the loop is the boundary.
- **Demand inputs** — localization demand is the router seam: every `/localizer-address`
  query is a heartbeat, null answer or not, and stays active for the idle window. The
  heartbeat clock is in-memory and dies at orchestrator restart — a fresh process must
  observe demand itself. Batch demand is the queue seam: plain-httpx
  `GET /queue-state` on the lease-server (`queued > 0 OR in_flight > 0`, computed
  here — the endpoint is a dumb attribute read). A paused job counts in neither
  bucket, so it exerts no batch demand: the orchestrator will not start a
  reconstructor for a job an operator has put on hold — distinct from
  `RECONSTRUCTOR_PROVISION: 0`, which pauses the whole class. Poll failure holds the
  last successful sample with an Info log; reading "unreachable" as no-demand would
  preempt a running reconstruction during every lease-server restart. The cached
  sample is never null: it starts as a zero sample at boot and only a successful poll
  overwrites it.
- **Count allocation** — per pass, with the demand predicates above:
  `localizer_ceiling = min(LOCALIZER_PROVISION, effective_slots)`,
  `reconstructor_ceiling = min(RECONSTRUCTOR_PROVISION, queued + in_flight,
  effective_slots)`. Localization demand active → `desired_local =
  localizer_ceiling` (localization wins when K forces a choice; batch takes the
  remainder). Localization idle and batch demand active → `desired_local = 0` — the
  warm door yields to batch. Nothing demanded → `desired_local =
  min(1, localizer_ceiling)` — the warm front door, bounded by the provision, so
  `LOCALIZER_PROVISION: 0` holds the door closed too. Always
  `desired_recon = min(reconstructor_ceiling, effective_slots − desired_local)`.
  Nothing undemanded runs except that one warm instance. Allocation is declared,
  not computed: the provisions are the operator's spelled utility split (the units —
  client latency against job completion — are incommensurable, and no signal in the
  tree relates them), so there is no utility function to derive. At
  `GPU_SLOTS: 1` with provisions (1, 1) this is the shipped one-slot truth table;
  `test_k1_equivalence_matches_the_shipped_truth_table` in
  `tests/test_orchestrator.py` is the regression contract — a failure there is a
  regression, not a tuning question.
- **The pool law** — compose `up` creates K instances of each class, all stopped, K
  interpolated from values through the `boatyard/replicas` marker on the two
  workloads (see `stack/AGENTS.md`; `GPU_SLOTS` is required in values — no default
  exists anywhere in the chain). The orchestrator never creates containers: it
  actuates only by starting and stopping pool members (`start`/`stop`/`wait` on
  existing containers — cloning containers by copying Docker inspect output would
  re-implement compose's creation semantics and drift). K per class is the envelope
  of reachable states, not a knob: under a total cap of K no class can usefully
  exceed K instances (`l, r ≤ K` follows from `l + r ≤ K`), and a pool tied to the
  provisions would make runtime PATCHes hit pool clamps that only a re-up could
  lift. Stopped instances are free: device requests are runtime attributes of
  running containers, so a stopped instance holds no GPU reservation — disk metadata
  and `docker compose ps` noise only. Per pass,
  `effective_slots = min(GPU_SLOTS, created localizer instances, created
  reconstructor instances)` — the clamp that degrades loudly when values name a K
  the artifacts do not provide.
- **The two rising-edge logs** — the `effective_slots` degradation is an Error naming
  `GPU_SLOTS`, both created counts, the effective value, and the remedy (raise the
  pool with a matching `GPU_SLOTS` at `boatyard up`, or lower `GPU_SLOTS` in
  `boatyard.values.yaml`); the held-out hint is an Info naming the desired vs.
  ceiling counts and the three values-file knobs to raise. Each fires once per
  rising edge, never per tick — a per-tick spelling would flood Loki.
- **Instance identity and convergence** — `instances_by_service` (module function in
  `orchestrator.py`) lists each class's instances by the automatic
  `com.docker.compose.service` + project labels with `all=True` (stopped pool
  members count), sorted by `_instance_number`: the
  `com.docker.compose.container-number` label's int, falling back to the numeric
  suffix of the container name (a compose version can omit the label). Scale-up
  starts the lowest-numbered stopped instance first, so instance 1's map cache stays
  warm across idle windows; scale-down stops the highest-numbered running instance
  first — worker eviction is arbitrary by instance number (lease rows carry no worker
  identity), and the preempt protocol absorbs a busy victim. Stop-first ordering
  frees the slots before the winners start; transitions serialize and run to
  completion inside their pass. The localizer (interactive class) drains
  `LOCALIZATION_DRAIN_SECONDS` before stopping; the reconstructor (batch class)
  stops with `stop(timeout=60)` because preemption costs a checkpoint cycle inside
  that budget — the worker drains its shard-upload queue, preempts its own lease
  back to `QUEUED`, and exits; the next grant resumes from shard markers. Docker's
  10 s default would SIGKILL mid-drain. `converge` raises `ValueError` naming the
  class when the pool holds fewer instances than a desired count — the
  out-of-band-deletion guard (`effective_slots` should make it unreachable; the
  remedy is `boatyard up`). The orchestrator itself only starts and stops containers
  and reads `queue-state`; it never writes to the job lifecycle. The managed pair is
  hardcoded (`localizer`, `reconstructor` constants in `orchestrator.py`): config
  that can only be changed by also changing code is indirection, not config, and the
  orchestrator never identifies its own container — boot requires both classes to
  hold at least one instance in the injected project before the loop starts.
- **The health-gated address and DNS spreading** — `localizer_address()` returns the
  service URL iff at least one running localizer instance reads `healthy` from
  Docker's healthcheck status (`container.reload()` first — the listed attrs can
  predate a recent transition; a container without a healthcheck reads as not
  healthy). A running localizer container is not a serving localizer: models load
  before uvicorn accepts, so a starting replica is in DNS behind a closed door —
  which is exactly why the gate reads health, not running state. Docker's embedded
  DNS resolves the service name round-robin across running replicas (stopped
  instances are excluded), and no per-replica addressing exists on the router side —
  the API builds a fresh client per request, so resolution happens per request and
  every replica eventually caches every hot map (N× duplicated map memory is the
  accepted cost of the DNS-as-load-balancer shape). The API's proxy retries a
  connect-refused call once on a fresh client before the 503 (see
  `workloads/api/src/routers/localization.py`), covering the window where a cold
  replica is in the DNS mix but a warm one exists.
- **The HTTP surface** — `GET /localizer-address` → `{address, retry_after_seconds}`
  (non-null only when a healthy localizer exists; the field is meaningful only on
  the null answer); contractually reserved to the API's localize path — nothing else
  may poll it. `GET /state` → open object (running/healthy/desired counts, demand
  signals, queue counts, `effective_slots`, the five knobs twice — `boot_*` values
  captured at construction beside the unprefixed live values, so
  `gpu-policy status` surfaces a restart-mid-override drift, and `last_pass_at`)
  and doubles as the healthcheck. `PATCH /policy` → the five knobs: the timers keep
  their 400-below-floor behavior (window ≥ 60 s, poll ≥ 5 s), `gpu_slots` below 1 is
  a 400, `gpu_slots` above the boot K clamps to the boot K with an Error naming both
  values (raising K cannot create instances that do not exist), and provisions clamp
  to `[0, K]` after K's own clamp; every applied mutation logs old→new. Overrides
  are in-memory only and evaporate at restart — values is truth at boot, and the
  durable change path is editing values and re-upping (the same path that changes
  the pool). Nothing is gateway-reachable; the operator surface is the loopback
  publish (host 127.0.0.1:5687, from the root config's `ports:`) and
  `uv run gpu-policy {status|set}`.

## Constraints

- **The values knobs** — `GPU_SLOTS` (K — the hardware fact "how many of these
  workloads fit on this card"), `LOCALIZER_PROVISION`, `RECONSTRUCTOR_PROVISION`
  (the operator's declared utility split; both default 1), `GPU_IDLE_WINDOW_S`
  (600), `GPU_POLL_INTERVAL_S` (15), `GPU_RETRY_AFTER_SECONDS` (60), all in
  `boatyard.values.yaml`'s flat list with slots in the placeframe-config compose
  outputs. `GPU_SLOTS` is the one knob with no default anywhere: the workload
  replicas marker and the config output spell it bare/required, and `up` refuses
  when values do not set it. All three count knobs are integers counting containers
  — VRAM arithmetic is refused (per-replica footprints vary and the caching
  allocator misreports, so MB budgeting errs toward OOM; an operator's "three of
  these fit" is cheaper and honest as a count). `GPU_CONTENDED` is retired:
  migrating a values file, `true` maps to `GPU_SLOTS: 1`, `false` to
  `GPU_SLOTS: 2`. Boot values below the floors clamp with an Error log (`gpu_slots`
  below 1, negative provisions, the timer floors).
- **All container lifecycle is the Docker SDK** — start/stop/wait on existing
  containers; the orchestrator never creates containers. Both GPU workloads carry
  `boatyard/autostart: "false"` plus the `boatyard/replicas` marker: `up` always
  creates the K-per-class pool stopped and the loop's first tick starts what the
  policy wants, one code path in every deployment — which makes the orchestrator a
  boot-ordering dependency for GPU function, bounded to the boot window
  (actuation-only control: containers keep running if it dies later).
- **The docker-socket bind is root-equivalent.** The one sanctioned scoped-bind
  exception in the compose artifacts; operator access is being on the host, which the
  socket bind already makes root-equivalent — the loopback-only publish grants nothing
  new and refuses the LAN.

## See also

- `stack/score/gpu-orchestrator.yaml` — the workload declaration.
- `stack/AGENTS.md` — the `boatyard/replicas` marker mechanism that sizes the pool.
- `workloads/api/src/routers/localization.py` — the API side of the
  `/localizer-address` contract, the 503 + `Retry-After` echo, and the one
  connect-refused retry.
- `scripts/src/scripts/gpu_policy.py` — the operator verb.
