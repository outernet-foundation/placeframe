# gpu-orchestrator/

## What this is

The compose-only GPU control plane: a demand-driven reconcile loop that decides how many
`localizer` and `reconstructor` containers run — the operator reserves slots with **pins**,
demand steers the unpinned remainder — and converges the container pools to those counts by
Docker start/stop. There is no mode vocabulary anywhere — no `POST /mode`, no `/gpu-mode/*`
gateway route, no `gpu-mode` verb. A compose-only score workload
(`deploy/score/gpu-orchestrator.yaml`) carrying the `boatyard/docker-socket` annotation; it is
absent from the k8s rendering, where KEDA/scheduler own activation. This file describes the
shipped behavior.

## Shape

```
src/gpu_orchestrator/
|-- settings.py        pydantic-settings; boot values below the floors or above the slots clamp with an Error log
|-- compose.py         the compose vocabulary: managed service names, labels, container identity and listing
|-- orchestrator.py    the control plane: Policy, OrchestratorState, the start entry point, the reconcile
|                      loop (observe, compute, actuate), converge, and the healthy-localizer observation
`-- main.py            the API surface: wire models, routes, the cached-state address answer, and the app wiring
```

The split is module functions over one state object: `orchestrator.py` defines `Policy` and
`OrchestratorState` plus the module functions that read and mutate them, and `main.py` is the
HTTP surface and nothing else. `start` (in `orchestrator.py`, registered directly on Litestar's
on_startup) validates `Settings`, discovers the compose project's pools, refuses to start when
either managed class holds zero containers or either pool's size disagrees with `GPU_SLOTS`
(a botched deploy, not something to clamp), constructs `OrchestratorState`, stores it in the
module-global `_state` (every handler first passes the `state_or_raise` guard), and anchors the
loop task (`create_task(run_forever(_state))`) on `app.state`. The five policy values are
spelled once, as the live `Policy` dataclass on the state: `gpu_slots`, `pinned_localizers`,
`pinned_reconstructors`, `idle_window_seconds`, `poll_interval_seconds` — field names matching
the wire, so every wire projection derives from the `Policy` by a prefixed field spread
(`policy_wire` in `main.py`), with the env-var names living only in the `Settings` validation
aliases. `OrchestratorState` and `Policy` are plain dataclasses, not pydantic models: nothing
validates them at runtime, because every boot value was already validated at `Settings` parse
time and every runtime mutation re-validates at its write site; the rest is derived loop state.
The rest of the state is the immutable config scalars copied from `Settings` (`compose_project`,
`localizer_url`, `retry_after_s`), the dependencies (`docker`, `queue_api`, `clock` — a
defaulted field, `monotonic` in production, a fake clock in tests, never monkeypatched), the
shared loop signals and telemetry (the cached queue, heartbeat, last-pass stamp, desired
counts, the address rotation cursor, the poke event), and the loop's cached observations (the
last pass's container listing and healthy-localizer set). The poll cadence is a local in
`run_forever`; nothing outside the loop reads it, and `while True` persists it across passes.

- **The policy space** — `gpu_slots` (K) is the hardware fact "how many of these workloads fit
  on this card": boot-only, from values, never PATCHable. The two pins are the operator's
  reservations: how many slots are *guaranteed* to each class regardless of demand. A pin is a
  floor, not a ceiling — the retired `LOCALIZER_PROVISION`/`RECONSTRUCTOR_PROVISION` knobs were
  ceilings (maxima demand fills up to) and could not express "always keep one reconstructor
  making progress during localization traffic"; pins express exactly that. Pin arithmetic
  caps are expressible by subtraction: `floating = K − pinned_L − pinned_R`, so "cap batch at
  2 with K=4" is "pin 2 slots to the localizer". Pins are validated purely arithmetically
  (`pinned_L + pinned_R ≤ K`) — no Docker fact participates in policy validation.
- **The allocation** — declared, not computed: pins are the operator's declared static split,
  demand steers only the undeclared remainder on/off. Per pass:

  ```
  floating = K - pinned_L - pinned_R
  localization demand (heartbeat within the idle window) -> floating to the localizer (ties win)
  batch demand (queue holds queued or in-flight work)     -> floating to the reconstructor
  neither                                                  -> one warm localizer from floating,
                                                            only when no pin already holds the door
  desired_L = pinned_L + floating_L        desired_R = pinned_R + floating_R
  ```

  Pinned containers run unconditionally: a pinned reconstructor runs on an empty queue
  (pre-warming before a known upload), a pinned localizer is always warm. The tie rule gives
  floating slots to the localizer because interactive latency outranks preemptable batch — and
  pins make that safe: a pinned reconstructor is never starved to zero under localization
  demand. Batch demand is binary — the allocator never consumes the queue's magnitude, only
  `queued + in_flight > 0`; the counts stay in `/state` as telemetry. A full-card pin
  (`pinned_L == K` or `pinned_R == K`) is representable by design: it is the class-pause /
  maintenance verb (preempt everything back to QUEUED, keep the front door warm, resume by
  re-pinning). At `GPU_SLOTS: 1` with no pins this is the shipped one-slot truth table;
  `test_k1_equivalence_matches_the_shipped_truth_table` in `tests/test_orchestrator.py` is the
  regression contract — the old design is the zero-pin point of this space, and a failure
  there is a regression, not a tuning question.
- **The demand seams** — localization demand is the router seam: every `/localizer-address`
  query is a heartbeat, null answer or not, active for the idle window. The heartbeat clock is
  in-memory and dies at orchestrator restart — a fresh process must observe demand itself.
  Batch demand is the queue seam: the generated client's `get_queue` call on the lease-server,
  computed orchestrator-side. A paused job counts in neither bucket and exerts no batch demand.
  Poll failure keeps the previous queue with an Info log; reading "unreachable" as no-demand
  would preempt a running reconstruction during every lease-server restart. The cached queue is
  never null: it starts as zero at boot and only a successful poll overwrites it. The two
  demand expressions are spelled twice — once in the pass, once in `/state`'s report — and must
  stay identical: the k1 table pins the loop's copy, the `/state` tests pin the report's copy,
  and a divergence between them passes silently.
- **The pool law and the a-priori axiom** — compose `up` creates K containers of each class,
  all stopped, K interpolated from values through the `boatyard/replicas` marker on the two
  workloads (see `deploy/AGENTS.md`); `GPU_SLOTS` is required in values — no default exists
  anywhere in the chain. The orchestrator never creates containers: it actuates only by
  starting and stopping pool members. A priori, only two things ever mutate containers:
  boatyard (`up`/`down`, which bracket the orchestrator's lifetime) and the orchestrator
  itself (start/stop). Nothing happens out of band, so the orchestrator never re-derives pool
  size after boot, never clamps policy against Docker, and never consults the socket to answer
  a policy question. Stopped containers are free: device requests are runtime attributes of
  running containers, so a stopped container holds no GPU reservation — disk metadata and
  `docker compose ps` noise only.
- **Docker-I/O confinement** — Docker is touched in exactly two places: `start` (the
  compose→orchestrator handoff — one listing, for container identity and the consistency
  check) and the loop's pass. Each pass observes (lists the pools once, reloads each running
  localizer's health) → computes the allocation → actuates (`converge` on the pass's own
  listing — no second listing, no race between arithmetic and actuation). The observations are
  published to the state as the cached listing and the cached healthy-localizer set, and every
  HTTP route is a pure memory read or write over that cache — the request path never touches
  the Docker socket. Freshness rides the poke: every `/localizer-address` query wakes the loop,
  so observations refresh at query cadence — sub-second under traffic, stale only when nobody
  is asking. The accepted cost: the crash window widens by one request — the first query after
  a replica crash may be handed a dead address (the caller surfaces it as its own 5xx), and
  the next query pokes the pass that observes the crash and repairs it. `last_pass_at` in
  `/state` is the stuck-loop tell: a frozen stamp means the loop (not the process) is wedged,
  which is why `/state` doubling as the healthcheck reports process liveness rather than
  socket liveness.
- **The write-site law** — validity decidable at write time is enforced at write time, purely
  arithmetically. Boot: `Settings` clamps floors (slots ≥ 1, pins ≥ 0, the timer floors) and
  the pin sum (`pinned_L + pinned_R ≤ K`) with Error logs. `PATCH /policy` refuses below-floor
  timers and negative pins with a 400, and refuses a pin sum above `gpu_slots` with a 400
  naming both pins and the slots. The loop never polices validity. A PATCH that pins the whole
  card to the localizer while the cached queue holds work logs one Error at the write site
  ("this strands N queued jobs") — the causal operator action is where the warning belongs,
  not per-tick in the loop.
- **Availability and the client affordances** — a full-card pin makes the other class
  unrunnable, and no amount of retrying changes that, so the surface tells the truth rather
  than forbidding the state: `/state` exposes `localization_available` and
  `reconstruction_available` (computed from the pins: a class is available iff the other class
  does not hold every slot). On `/localizer-address`, `retry_after_seconds` is `null` exactly
  when localization is pinned out — null-with-retry means a replica is starting; null-no-retry
  means the operator must change the policy. The api TTL-caches `/state` (~10 s; the bits flip
  only on operator PATCH) to annotate queued reconstructions (`scheduler_blocked`, a computed
  per-read field in the style of `queue_position`/`queue_depth` — never a status enum value,
  which would crash old phone clients on unknown enum values), and echoes `Retry-After` on its
  503 only when the orchestrator supplied one — see `images/api/src/routers/localization.py`
  and `images/AGENTS.md` for the api side. Full-pin is the one state where the queue can hold
  work that no retry will ever schedule; the affordance is legibility, on the phone row ("queued
  — waiting for GPU") and in the operator's logs, not new retry machinery — the queue already
  handles waiting, resuming, and retrying.
- **The healthy-replica address** — `/localizer-address` answers the address of one specific
  healthy localizer container, rotating through the cached healthy set via a cursor on the
  state, and null when none is healthy. Health, not running state: a starting replica is in
  DNS behind a closed door while its models load, so the pass's observation reloads each
  running container (`container.reload()`) and gates on the Docker healthcheck status; a
  container without a healthcheck or without a name reads as not healthy. The address rebuilds
  `localizer_url`'s scheme and port around the container's name: container names resolve on the
  compose network's embedded DNS, while the service name would round-robin across running
  replicas including cold ones. The API builds a fresh client per request, so per-request
  rotation through the orchestrator preserves load spreading, and every replica eventually
  caches every hot map (N× duplicated map memory is the accepted cost). No consumer-side retry
  exists: a refused connection means the specific replica stopped between the pass's
  observation and the call.
- **The HTTP surface** — `GET /localizer-address` → `{address, retry_after_seconds}` (non-null
  retry only on the null answer, and null only when pinned out); contractually reserved to the
  API's localize path — nothing else may poll it. `GET /state` → open object (running/healthy/
  desired counts from the cached observations, the demand signals, queue counts, the
  availability bits, the five live policy values, `last_pass_at`) and doubles as the
  healthcheck and as the api's availability source. `PATCH /policy` → the two pins and the two
  timers (slots are immutable): timer/pin floors are 400s, the pin sum above slots is a 400,
  applied mutations log old→new per changed knob and swap in the resolved `Policy`. Overrides
  are in-memory only and evaporate at restart — values is truth at boot, and the durable change
  path is editing values and re-upping (the same path that changes the pool). Nothing is
  gateway-reachable; the operator surface is the loopback publish (host 127.0.0.1:5687, from
  the root config's `ports:`) and `uv run gpu-policy {status|set}`.

## Constraints

- **The values knobs** — `GPU_SLOTS` (K, required, no default), `PINNED_LOCALIZERS` and
  `PINNED_RECONSTRUCTORS` (default 0), `GPU_IDLE_WINDOW_S` (600), `GPU_POLL_INTERVAL_S` (15),
  `GPU_RETRY_AFTER_SECONDS` (60), all in `boatyard.values.yaml`'s flat list with the count knobs
  in the placeframe-config compose outputs. All count knobs are integers counting containers —
  VRAM arithmetic is refused (per-replica footprints vary and the caching allocator
  misreports, so MB budgeting errs toward OOM; an operator's "three of these fit" is cheaper
  and honest as a count). Boot values below the floors or above the pin-sum cap clamp with an
  Error log. `GPU_CONTENDED` is retired: migrating a values file, `true` maps to
  `GPU_SLOTS: 1`, `false` to `GPU_SLOTS: 2`. The retired provision knobs have no migration
  path — no deployment predates pins.
- **All container lifecycle is the Docker SDK** — start/stop/wait on existing containers; the
  orchestrator never creates containers. Both GPU workloads carry `boatyard/autostart: "false"`
  plus the `boatyard/replicas` marker: `up` always creates the K-per-class pool stopped and the
  loop's first tick starts what the policy wants, one code path in every deployment — which
  makes the orchestrator a boot-ordering dependency for GPU function, bounded to the boot
  window (actuation-only control: containers keep running if it dies later).
- **The docker-socket bind is root-equivalent.** The one sanctioned scoped-bind exception in
  the compose artifacts; operator access is being on the host, which the socket bind already
  makes root-equivalent — the loopback-only publish grants nothing new and refuses the LAN.

## See also

- `deploy/score/gpu-orchestrator.yaml` — the workload declaration.
- `deploy/AGENTS.md` — the `boatyard/replicas` marker mechanism that sizes the pool.
- `images/api/src/routers/localization.py` — the API side of the `/localizer-address` contract,
  the 503 + `Retry-After` echo, and the availability-derived `scheduler_blocked` field.
- `scripts/src/scripts/gpu_policy.py` — the operator verb.
