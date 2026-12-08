# images/

## What this is

Placeframe's server-side stack: a set of cooperating microservices that ingest capture sessions from phone clients, reconstruct sparse 3D maps, and serve real-time 6-DOF localization queries.

## Constraints

- The S3 audit log ships over the fluent protocol (no file/stdout mode in weed). The admin console (`weed admin`) requires an explicit `-port.grpc` — its default gRPC port is HTTP port + 10000, which overflows the 16-bit range at 59001.
- An allowed standalone import (`allow_missing_capture_session=true`) synthesizes a stand-in capture session, because the capture tool lists only reconstructions with one, and an identity-pose map, because the capture tool offers validation only once a map exists.
- The `firstName`/`lastName`/`email` profile requirement that gates the first direct grant lives in `deploy/AGENTS.md` (Constraints, the Keycloak realm bullet).
- The ZED box consumes the same stock images + its own configs from the [placeframe-capture-tool](https://github.com/outernet-foundation/placeframe-capture-tool) repo (`config.alloy` there is a mirror of `images/alloy/config.alloy` — the one config the two stacks shared; `LOKI_WRITE_ENDPOINT` env drives the only difference).
- The published OCI bundle carries the same inlined `content:` configs (boatyard's bind-inlining post-pass rewrites them at generation, `$`-doubled so env expansion stays in the container).

## Debugging

### Postgres

The application user is `placeframe_owner` (RLS policies are scoped to it), not `postgres`:

```bash
docker exec placeframe-core-cuda-pf-postgres-1 psql -U placeframe_owner -d placeframe -c "<query>"
```

A bare `psql -U postgres` lands in a default schema with no app tables visible.

### SeaweedFS / S3 buckets

Operational gotcha: a worker that dies after uploading but before an accepted `/succeed` leaves a complete `sfm_model/` under a non-terminal row — nothing reconciles this by design, and the shards beside it are the resume record.

### Where each service logs

- **zed-capture** (ZED box) → Loki `service_name="zed-capture"`, but **only while the phone is AOA-connected and logged in**. The box has no direct backend link: its logs are drained from box-side `aoa-loki` by the phone's `LogDrainController` and pushed verbatim to the backend Loki. An empty `{service_name="zed-capture"}` result usually means the phone isn't draining (no AOA link, not logged in, or nothing newer than the drain cursor) — not that the box logged nothing. The whole box side of this drain (AOA link, box-Loki, SSH access) is capture-repo territory — see placeframe-capture-tool's `workloads/zed-capture/AGENTS.md`.

## See also

- `images/reconstructor/AGENTS.md` and `images/localizer/AGENTS.md` — the two heavy GPU services this stack hosts.
