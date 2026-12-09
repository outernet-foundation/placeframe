# gpu-orchestrator/

## What this is

The compose-only GPU control plane: a demand-driven reconcile loop. The loop decides how many `localizer` and `reconstructor` containers run. The operator reserves slots with **pins**. Demand determines the unpinned remainder. The loop converges the container pools to those counts by Docker start/stop.

## Constraints

- Poll failure keeps the previous queue with an Info log. Reading "unreachable" as no-demand would preempt a running reconstruction during every lease-server restart.
- The two demand expressions are written twice — once in the pass, once in `/state`'s report — and must stay identical. The k1 table pins the loop's copy. The `/state` tests pin the report's copy. A divergence between the two copies passes silently.
- Stopped containers are free. Device requests are runtime attributes of running containers, so a stopped container holds no GPU reservation. The only cost is disk metadata and `docker compose ps` noise.
- The address rebuilds `localizer_url`'s scheme and port around the container's name. Container names resolve on the compose network's embedded DNS. The service name would round-robin across running replicas, including cold replicas.
- **The docker-socket bind is root-equivalent.** The one sanctioned scoped-bind exception in the compose artifacts. Operator access is being on the host, and the socket bind already makes that access root-equivalent. The loopback-only publish grants nothing new and refuses the LAN.

## See also

- `deploy/score/gpu-orchestrator.yaml` — the workload declaration.
- `deploy/AGENTS.md` — the score tier.
- `images/api/src/routers/localization.py` — the API side of the `/localizer-address` contract and the 503 + `Retry-After` echo.
- `images/api/src/routers/reconstructions.py` — the `scheduler_blocked` field.
- `scripts/src/scripts/gpu_policy.py` — the operator verb.
