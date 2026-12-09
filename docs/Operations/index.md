# Operations

Keep a Placeframe deployment healthy over time: watch what the stack is doing, diagnose what it did, know where its state lives and who can reach it, and know the limits before they surprise you.

## Observing and investigating

- [Monitoring](monitoring.md): the Loki and Grafana stack, the stream each service logs to, and how the phone and the ZED box get their logs to the server.
- [Troubleshooting](troubleshooting.md): the runbook recipes, from querying the database as the application and inspecting the object store to auditing a finished reconstruction, queueing a rerun, and reading the GPU actuation timeline.

## State and trust

- [Backup and data lifecycle](backup-and-data-lifecycle.md): where every kind of state lives, what deletion removes and in which order, and the minimum set a backup must capture.
- [Security](security.md): the auth model, the anonymous-mode boundaries, network isolation, and the docker-socket trust behind GPU orchestration.

## Limits

- [FAQ and known limitations](faq-known-limitations.md): the honest limits in prose, from the scale envelope and one-host GPU orchestration to the capture app's deliberately thin options surface, the placeholder calibration, and rerun non-determinism.
