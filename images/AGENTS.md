# images/

## What this is

Placeframe's server-side stack: a set of cooperating microservices. The microservices ingest capture sessions from phone clients. The microservices reconstruct sparse 3D maps. The microservices serve real-time 6-DOF localization queries.

## Constraints

- weed sends the S3 audit log over the fluent protocol (weed has no file/stdout mode).
- The admin console (`weed admin`) requires an explicit `-port.grpc`. The console's default gRPC port is HTTP port + 10000. That port overflows the 16-bit range at 59001.
- An allowed standalone import (`allow_missing_capture_session=true`) synthesizes a stand-in capture session because the capture tool lists only reconstructions with a capture session.
- An allowed standalone import also synthesizes an identity-pose map because the capture tool offers validation only once a map exists.
- The `firstName`/`lastName`/`email` profile requirement that gates the first direct grant is stated in `deploy/AGENTS.md` (Constraints, the Keycloak realm bullet).
- `SHARED_ANONYMOUS_TENANT`/`SHARED_ANONYMOUS_USER` are sentinel UUIDs that the personal-tenant trigger's `gen_random_uuid()` can never emit, so neither UUID collides with a real tenant or user.
- The ZED box consumes the same stock images and its own configs from the [placeframe-capture-tool](https://github.com/outernet-foundation/placeframe-capture-tool) repo.
- `config.alloy` in the placeframe-capture-tool repo is a mirror of `images/alloy/config.alloy` — the only config the server-side stack and the capture tier share. The `LOKI_WRITE_ENDPOINT` env causes the only difference.
- The published OCI bundle contains the same inlined `content:` configs. Boatyard's bind-inlining post-pass rewrites the configs at generation, `$`-doubled so env expansion happens in the container.

## See also

- `images/reconstructor/AGENTS.md` and `images/localizer/AGENTS.md` — the two heavy GPU services the server-side stack hosts.
- The ZED-box side of the log drain (AOA link, box-side Loki, SSH access) belongs to [placeframe-capture-tool](https://github.com/outernet-foundation/placeframe-capture-tool)'s `workloads/zed-capture/AGENTS.md`.
