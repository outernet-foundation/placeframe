# Monitoring

Placeframe collects the logs of every service into Loki and serves Grafana on top of it. This page maps each service to the stream that holds its logs, shows how to open Grafana and query Loki directly, and explains how logs from the phone and the ZED box reach the server.

Commands on this page name the CUDA bundle's containers. A ROCm deployment names its containers `placeframe-core-rocm-*` instead of `placeframe-core-cuda-*`.

## How logs reach Loki

Three paths feed the log store.

1. The five Python services push their logs over OTLP to the Alloy relay on the deployment's internal network. The services are the API, lease-server, localizer, reconstructor, and gpu-orchestrator. Alloy forwards the records to Loki. Each record's service name becomes the indexed `service_name` label, so `{service_name="api"}` selects the API's stream. The same records also go to each container's stdout, so `docker logs` shows the same stream when Loki itself is the problem.
2. The capture app on the phone pushes its own logs to Loki through the deployment's public URL. The edge routes the `/loki` prefix to Loki, and the phone authenticates against that route exactly like it does against the API. Phone streams answer to `{app="capture-tool"}`.
3. The ZED box has no network link to the server. The phone drains the box's logs over the USB accessory cable and pushes what it finds, unchanged, to the server's Loki. Box streams keep their `service_name` labels. The box's capture service answers to `{service_name="zed-capture"}`.

Loki stores its data in the `loki` bucket of the deployment's object store, alongside the capture and reconstruction data, and keeps it for 30 days. Entries older than that are gone.

## Where each service logs

| Service | Stream | What the stream carries |
|---|---|---|
| API | `{service_name="api"}` | Every HTTP request and every handled error |
| lease-server | `{service_name="lease-server"}` | Lease claims, progress writes, refusals with their reason |
| reconstructor | `{service_name="reconstructor"}` | Per-image progress, artifact uploads, job lifecycle lines |
| localizer | `{service_name="localizer"}` | Map downloads, per-batch matching, per-query timings |
| gpu-orchestrator | `{service_name="gpu-orchestrator"}` | One line per container start and stop: the demand-driven swap timeline is readable from this stream alone |
| Phone capture app | `{app="capture-tool"}` | The phone's own log, pushed through the public URL |
| ZED box | `{service_name="zed-capture"}` | The box's log, present only while the phone is draining it |

Lines worth grepping in the reconstructor's stream: `Reconstruction succeeded`, `Reconstruction failed`, `Lease lost, abandoning job`, and the eviction lines. In the lease-server's stream, a lease request answered with a null lease means no work was available, and steady progress writes mean an active job is reporting in.

The remaining containers do not push logs anywhere. Read them with `docker logs`:

- Postgres, Keycloak, Grafana, Loki, Alloy, ngrok, and the edge write their own stdout only.
- The object store and its admin console write stdout only.
- The object store's audit relay echoes every S3 access record to its stdout. `docker logs placeframe-core-cuda-seaweedfs-audit-1` is the deployment's object-store access trail.

## Open Grafana

1. Open `<your-public-url>/grafana/` in a browser. The edge routes the `/grafana` prefix to the Grafana container, so Grafana is reachable wherever your deployment is.

2. Log in. A deployment with the auth bundle logs you in through its identity provider. A deployment without it has no login step, because anonymous admin access is enabled for evaluation over plain HTTP.

3. Open Explore and pick the Loki datasource. It is provisioned automatically and set as the default. Any query from the table above runs there.

## Query Loki directly

Grafana is the comfortable path. For a quick check or a script, query Loki's HTTP API from inside the Loki container, which needs no credentials:

```bash
docker exec placeframe-core-cuda-loki-1 wget -qO- \
  'http://localhost:3100/loki/api/v1/query_range?query=%7Bservice_name%3D%22api%22%7D&limit=200&direction=backward&since=30m'
```

The `query` parameter is URL-encoded LogQL. `%7Bservice_name%3D%22api%22%7D` reads `{service_name="api"}`. The `since` parameter accepts durations like `5m` or `24h`, and the response is JSON.

Filters you will use:

- `|= "literal"` keeps lines containing the exact string: `{service_name="reconstructor"} |= "Reconstruction failed"`.
- `|~ "(?i)error|fail"` keeps lines matching the case-insensitive regular expression.
- `| json` unpacks each line's fields. Every stored line is a JSON record with the message in `body` and the severity in `severity`.

To pin a query to an exact incident window, replace `since` with `&start=<unix-nanos>&end=<unix-nanos>`. Convert a wall-clock time to nanoseconds with `date -d '13:11:00 UTC' +%s%N`.

List every service label value present in the store:

```bash
docker exec placeframe-core-cuda-loki-1 wget -qO- \
  'http://localhost:3100/loki/api/v1/label/service_name/values'
```

> [!NOTE]
> The `uv run loki-query` helper formats this same API's output as readable lines. It targets a fixed container name that matches no current deployment's Loki container, so prefer the raw form above or Grafana until the helper learns the per-bundle container names.

## Phone and box logs

The phone is the only network path for its own logs and the box's logs.

- The capture app ships its own logs to the server's Loki whenever it is running and logged in. Query the stream with `{app="capture-tool"}`.
- The phone drains the box's log store over the USB accessory cable and pushes what it finds, unchanged, to the server's Loki. An empty `{service_name="zed-capture"}` result usually means the phone is not draining. The causes are no cable link, no login, or nothing newer than the drain cursor. An empty result does not mean the box logged nothing.
- Box entries keep the timestamps of when the box actually ran. The phone corrects the box's clock offset before pushing, so query the window in which the capture happened, not the window in which the phone later connected. The store accepts box history up to the 30-day retention limit.

The relay's internals, meaning the cable link, the box's own log store, and the clock handling, belong to the [Placeframe Capture Tool](https://github.com/outernet-foundation/placeframe-capture-tool) repo.

## The Kubernetes tier

The Kubernetes rendering runs Loki and Grafana from their upstream charts with the same Alloy config in front of them. The `service_name` labels are identical, so every query on this page applies unchanged. The access paths differ from the compose recipes on this page.

## See also

- When a query surfaces a failure, the [troubleshooting runbook](troubleshooting.md) holds the recipes for pulling the related database rows, object-store artifacts, and GPU actuation timeline.
