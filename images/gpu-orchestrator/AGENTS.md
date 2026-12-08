# gpu-orchestrator/

The compose-only GPU control plane: a demand-driven reconcile loop that decides how many
`localizer` and `reconstructor` containers run — the operator reserves slots with **pins**,
demand steers the unpinned remainder — and converges the container pools to those counts by
Docker start/stop.

## Constraints

- Poll failure keeps the previous queue with an Info log; reading "unreachable" as no-demand
  would preempt a running reconstruction during every lease-server restart.
- The two demand expressions are spelled twice — once in the pass, once in `/state`'s report —
  and must stay identical: the k1 table pins the loop's copy, the `/state` tests pin the
  report's copy, and a divergence between them passes silently.
- Stopped containers are free: device requests are runtime attributes of running containers,
  so a stopped container holds no GPU reservation — disk metadata and `docker compose ps`
  noise only.
- The address rebuilds `localizer_url`'s scheme and port around the container's name: container
  names resolve on the compose network's embedded DNS, while the service name would round-robin
  across running replicas including cold ones.
- **The docker-socket bind is root-equivalent.** The one sanctioned scoped-bind exception in
  the compose artifacts; operator access is being on the host, which the socket bind already
  makes root-equivalent — the loopback-only publish grants nothing new and refuses the LAN.

## See also

- `deploy/score/gpu-orchestrator.yaml` — the workload declaration.
- `deploy/AGENTS.md` — the score tier.
- `images/api/src/routers/localization.py` — the API side of the `/localizer-address` contract
  and the 503 + `Retry-After` echo.
- `images/api/src/routers/reconstructions.py` — the `scheduler_blocked` field.
- `scripts/src/scripts/gpu_policy.py` — the operator verb.
