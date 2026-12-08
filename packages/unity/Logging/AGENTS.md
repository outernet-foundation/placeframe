# packages/unity/Logging/

## What this is

`Outernet.Logging` is a Unity package that wires Serilog into a Unity app and ships log events to the Placeframe server's Loki; the consumer is the phone capture app in the [placeframe-capture-tool](https://github.com/outernet-foundation/placeframe-capture-tool) repo (`app=capture-tool`).

## Constraints

- **The Loki sink's source of truth is its block comment** on `LokiSink` in `Runtime/LokiSink.cs`.
- **`service_name` is derived, not pushed.** Loki auto-derives the `service_name` label from the `app` label, so `{service_name="capture-tool"}` matches the same stream as `{app="capture-tool"}`.

## See also

- `images/AGENTS.md` -- `service_name` label conventions for Loki queries and the zed-capture drain gotcha.
