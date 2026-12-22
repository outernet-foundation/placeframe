# images/

## What this is

Placeframe's server-side stack: a set of cooperating microservices. The microservices ingest capture sessions from phone clients. The microservices reconstruct sparse 3D maps. The microservices serve real-time 6-DOF localization queries.

## Constraints

- weed sends the S3 audit log over the fluent protocol (weed has no file/stdout mode).
- The admin console (`weed admin`) requires an explicit `-port.grpc`. The console's default gRPC port is HTTP port + 10000. That port overflows the 16-bit range at 59001.
- An allowed standalone import (`allow_missing_capture_session=true`) synthesizes a stand-in capture session because the capture tool lists only reconstructions with a capture session.
- An allowed standalone import also synthesizes an identity-pose map because the capture tool offers validation only once a map exists.
- A deployment's data moves through the API with raw REST only, never a rows-only bulk or a stand-in import. Export: `GET /capture_sessions`, `GET /capture_sessions/{id}/tar`, `GET /reconstructions/{id}/tar` (succeeded rows only), `GET /localization-maps`. Import, in this order: `POST /capture_sessions` (multipart tar, id preserved), `POST /reconstructions/tar` per reconstruction tar, `POST /localization-maps` per map row.
- The import order is load-bearing: each reconstruction tar's metadata names its capture session id, and the capture must already exist under that id or the import refuses (or synthesizes a stand-in under the allow flag).
- The linked, non-standalone tar import creates no map row; map rows come only from `POST /localization-maps`, which restores the real map poses.
- A stand-in session poisons later reconstruction: a row created from it queues and claims, then dies at its first object-store read with `NoSuchKey` for `{capture_session_id}.tar` (observed on randori 2026-12-13; the `reconstruction` CLI verb that drove the stand-in path was deleted for this reason).
- The `firstName`/`lastName`/`email` profile requirement that gates the first direct grant is stated in `deploy/AGENTS.md` (Constraints, the Keycloak realm bullet).
- `SHARED_ANONYMOUS_TENANT`/`SHARED_ANONYMOUS_USER` are sentinel UUIDs that the personal-tenant trigger's `gen_random_uuid()` can never emit, so neither UUID collides with a real tenant or user.
- The ZED box consumes the same stock images and its own configs from the [placeframe-capture-tool](https://github.com/outernet-foundation/placeframe-capture-tool) repo.
- `config.alloy` in the placeframe-capture-tool repo is a mirror of `images/alloy/config.alloy` — the only config the server-side stack and the capture tier share. The `LOKI_WRITE_ENDPOINT` env causes the only difference.
- Loki runs multi-tenant (`auth_enabled: true`): every request needs `X-Scope-OrgID`, and a headerless request 401s with `no org id` (as of Loki 3.5.0).
- Cross-tenant queries are off by default in Loki: `querier.multi_tenant_queries_enabled: true` enables the `X-Scope-OrgID: a|b` pipe form, on query endpoints only.
- alloy stamps tenant `server` for all OTLP-derived server telemetry and for the docker-stderr scrape of every container on the daemon. Auth-disabled Loki (the ZED box) ignores the org header, so the shared config serves both stacks.
- `config.alloy`'s docker-stderr scrape relabels the container name (compose index stripped) into `service_name`. The scrape drops containers whose stderr logger-conf already mirrors to OTLP — `api`, `localizer`, `reconstructor`, `lease-server`, `gpu-orchestrator`, `zed-capture` — because they would otherwise land in Loki twice; a renamed or newly OTLP-shipping service must update the drop list or double ingestion happens silently.
- A deployment edge stamps per-user Loki tenants onto validated app pushes. Randori implements the stamping edge; nothing in this repo does.
- The auth-initializer reconciles the `logs-reader` realm role from the realm template on every realm update; a deployment edge requires that role on Loki reads.
- Data written before the flip lives under Loki's implicit `fake` tenant and goes invisible once `auth_enabled: true`.
- The make-it-sing LokiSink and the capture-tool log drain send no org header. Do not bump their stacks to this bundle until a stamping edge or client-side tenant support exists.
- The published OCI bundle contains the same inlined `content:` configs. Boatyard's bind-inlining post-pass rewrites the configs at generation, `$`-doubled so env expansion happens in the container.

## See also

- `images/reconstructor/AGENTS.md` and `images/localizer/AGENTS.md` — the two heavy GPU services the server-side stack hosts.
- The ZED-box side of the log drain (AOA link, box-side Loki, SSH access) belongs to [placeframe-capture-tool](https://github.com/outernet-foundation/placeframe-capture-tool)'s `workloads/zed-capture/AGENTS.md`.
