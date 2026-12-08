# images/

## What this is

Placeframe's server-side stack: a set of cooperating microservices. The microservices ingest capture sessions from phone clients. The microservices reconstruct sparse 3D maps. The microservices serve real-time 6-DOF localization queries.

## Constraints

- weed sends the S3 audit log over the fluent protocol (weed has no file/stdout mode).
- The admin console (`weed admin`) requires an explicit `-port.grpc`. The console's default gRPC port is HTTP port + 10000. That port overflows the 16-bit range at 59001.
- An allowed standalone import (`allow_missing_capture_session=true`) synthesizes a stand-in capture session because the capture tool lists only reconstructions with a capture session.
- An allowed standalone import also synthesizes an identity-pose map because the capture tool offers validation only once a map exists.
- The `firstName`/`lastName`/`email` profile requirement that gates the first direct grant is stated in `deploy/AGENTS.md` (Constraints, the Keycloak realm bullet).
- Disabled-auth mode authenticates every request as one shared anonymous user scoped to one shared tenant. A map captured on one device is visible to another device. No client needs to send an identity header.
- `SHARED_ANONYMOUS_TENANT`/`SHARED_ANONYMOUS_USER` are sentinel UUIDs that the personal-tenant trigger's `gen_random_uuid()` can never emit, so neither UUID collides with a real tenant or user.
- The ZED box consumes the same stock images and its own configs from the [placeframe-capture-tool](https://github.com/outernet-foundation/placeframe-capture-tool) repo.
- `config.alloy` in the placeframe-capture-tool repo is a mirror of `images/alloy/config.alloy` — the only config the server-side stack and the capture tier share. The `LOKI_WRITE_ENDPOINT` env causes the only difference.
- The published OCI bundle contains the same inlined `content:` configs. Boatyard's bind-inlining post-pass rewrites the configs at generation, `$`-doubled so env expansion happens in the container.

## Debugging

### Postgres

- The application user is `placeframe_owner` (RLS policies are scoped to `placeframe_owner`), not `postgres`:

  ```bash
  docker exec placeframe-core-cuda-pf-postgres-1 psql -U placeframe_owner -d placeframe -c "<query>"
  ```

- A bare `psql -U postgres` opens in a default schema. No app tables are visible in that schema.

### SeaweedFS / S3 buckets

- A worker that dies after uploading but before an accepted `/succeed` leaves a complete `sfm_model/` under a non-terminal row. Nothing reconciles this state by design.
- The shards beside the `sfm_model/` are the resume record.

### Where each service logs

- **zed-capture** (ZED box) → Loki `service_name="zed-capture"`, but **only while the phone is AOA-connected and logged in**.
- The ZED box has no direct backend link. The phone's `LogDrainController` drains the ZED box's logs from the ZED box's `aoa-loki` and pushes the logs verbatim to the backend Loki.
- An empty `{service_name="zed-capture"}` result usually means the phone is not draining. The phone has no AOA link, the phone is not logged in, or nothing is newer than the drain cursor. The empty result does not mean the ZED box logged nothing.
- The whole ZED-box side of this drain (AOA link, the ZED box's Loki, SSH access) belongs to the placeframe-capture-tool repo — see placeframe-capture-tool's `workloads/zed-capture/AGENTS.md`.

## See also

- `images/reconstructor/AGENTS.md` and `images/localizer/AGENTS.md` — the two heavy GPU services the server-side stack hosts.
