# packages/unity/Logging/

## What this is

`Outernet.Logging` is a Unity package. The package integrates Serilog into a Unity app. The package sends log events to the Placeframe server's Loki. The consumers are the phone capture app in the [placeframe-capture-tool](https://github.com/outernet-foundation/placeframe-capture-tool) repo (`app=capture-tool`) and the Make It Sing app in the make-it-sing repo (`app=make-it-sing`).

## Constraints

- **The bridge subscribes `Application.logMessageReceivedThreaded`, not `Application.logMessageReceived`.** Unity fires `logMessageReceived` only for messages logged on the main thread. Shader-compiler and other worker-thread engine messages (for example `Shader error in ...`) fire only the Threaded event. Subscribing the non-threaded event drops every off-main-thread engine log from Loki; the log line then exists only in logcat.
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
- **The logcat relay forwards lines on the Java reader thread; the consumer's `ForwardLine` must be thread-safe.** Serilog and the Loki sink are thread-safe; consumers must not marshal to the main thread.
- **Without `android.permission.READ_LOGS` the kernel exposes only the consumer's own process lines to `LogcatRelay`.** READ_LOGS is `signature|privileged|development`; grant per package via `adb shell pm grant <package> android.permission.READ_LOGS`. The grant survives reboots and same-signature `adb install -r` updates; an uninstall removes it. The androidlib's manifest declares the permission so every consumer's merged manifest carries it.
- **Relayed lines never re-print into logcat, and Unity-tag console re-prints never relay back.** `UnityDebugSink` re-prints every managed line into logcat under tag `Unity` with its managed stack; `ConsoleSinkSuppression` makes the sink skip relay-originated events, and the relay drops Unity-tag lines shaped like the re-print (the `[logGroup]`/`<color=` prelude, `Method(Args)` stack fragments, and spaceless truncated fragments). Without both, the relay loops on its own output at ~900 lines/second.
- **The consumer owns the tag filter list and the level routing; the package owns transport and echo-drop.** `LogcatRelay.Start` takes the filter array (logcat tag specs) and a `ForwardLine` delegate; the consumer routes levels (for example E/F/A to Error) into its own `Log<TLogGroup>`.
- **The reader dies with the process, and `-T 1` starts the tail at `Start` time.** A native crash's logcat tail never reaches Loki; the managed log stream stopping is the crash signal. Lines logged before `Start` are not captured.

## See also

- `images/AGENTS.md` -- `service_name` label conventions for Loki queries and the zed-capture drain gotcha.
