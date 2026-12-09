# packages/unity/Logging/

## What this is

`Outernet.Logging` is a Unity package. The package integrates Serilog into a Unity app. The package sends log events to the Placeframe server's Loki. The consumer is the phone capture app in the [placeframe-capture-tool](https://github.com/outernet-foundation/placeframe-capture-tool) repo (`app=capture-tool`).

## Constraints

- **Loki derives `service_name`. The sink does not push it.** Loki auto-derives the `service_name` label from the `app` label. Therefore `{service_name="capture-tool"}` matches the same stream as `{app="capture-tool"}`.
- **`Emit` collapses duplicates in the in-memory queue.** `Emit` serializes each event to a JSON line. `Emit` appends the line to the queue tail, keyed by fingerprint (level, template, exception type, stack-trace head). A fingerprint matching an entry still in the queue collapses that entry in place with `repeated`/`firstAt`/`lastAt` fields. A per-tick failure loop therefore sends one entry with a count, even when other events interleave between occurrences.
- **The drainer dequeues a batch only after a successful POST.** The drainer takes a bounded head slice (`MaxBatchEvents` / `MaxBatchBytes`). The drainer gzips the slice. The drainer POSTs to Loki with `Content-Encoding: gzip`.
- **On 429, the drainer follows `Retry-After`. On other faults, the drainer uses exponential backoff.**
- **The drainer routes drain failures through `SelfLog` to avoid recursive re-enqueue.**
- **Events emitted before `Enable` accumulate for the first-drain flush.** Boot-time and pre-login errors therefore remain queued through a failed login instead of being dropped.
- **The per-attempt HTTP timeout applies to the whole send.** Therefore a hung auth handler (token mint/refresh runs inside `SendAsync` on the injected `HttpMessageHandler`) cannot block the drain.
- **The auth handler performs all auth. A token never reaches the sink.**
- **The sink is custom-built, not the upstream `Serilog.Sinks.Grafana.Loki` NuGet.** The custom sink removes one HTTP/handler abstraction from crossing Unity's IL2CPP boundary.
- **The payload is JSON, not Protobuf (Loki accepts both).** JSON keeps the sink grep-able. JSON avoids a Protobuf dependency crossing Unity's IL2CPP boundary.
- **`SerializeLine` orders keys** level, `logGroup`, `messageTemplate`, `message`, then everything else, then `stackTrace` and `exception` last. These keys are the visible columns of a Grafana log row.
- **`Fatal` maps to `critical` because Grafana has no native `fatal` level.**

## See also

- `images/AGENTS.md` -- `service_name` label conventions for Loki queries and the zed-capture drain gotcha.
