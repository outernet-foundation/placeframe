# Backup and data lifecycle

All durable state in a deployment lives in exactly two stores: the rows in the PostgreSQL database and the objects in the SeaweedFS object store. This page maps every kind of state to its store, spells out what a deletion actually removes and in which order, and defines the minimum set a backup must capture to rebuild a deployment.

Commands on this page name the CUDA bundle's containers and volumes. A ROCm deployment names them `placeframe-core-rocm-*` instead.

## Where state lives

| State | Home | Shape |
|---|---|---|
| User, tenant, membership rows | database `placeframe` | Created on the first authenticated request, from the token's claims. No passwords live here |
| Capture, reconstruction, map, evaluation, session rows | database `placeframe` | The system of record. Each reconstruction row's `manifest` column carries the run's options and metrics |
| Capture tars | bucket `captures` | One object per capture, key `<capture_session_id>.tar`. The phone's upload, unmodified |
| Reconstruction artifacts | bucket `reconstructions` | Everything a localizer needs, under the `<reconstruction_id>/` prefix |
| Logs | bucket `loki` plus volume `loki-data` | Operational. 30 days of retention, then gone |
| Keycloak realm and user accounts | no durable home | No volume exists. The realm is rebuilt at every boot from the committed realm export |

The database lives in the volume `<project>_pf-postgres-data` and the object store in `<project>_seaweedfs-data`. With the CUDA bundle those are `placeframe-core-cuda_pf-postgres-data` and `placeframe-core-cuda_seaweedfs-data`. `uv run boatyard down` stops the stack and leaves the volumes in place. The data is gone when you delete the volumes.

## What the buckets hold

The `initialize-s3` job creates the three buckets at boot and verifies them on every later start.

- `captures/<capture_session_id>.tar` — the capture as the phone uploaded it. The tar holds `manifest.json`, `rig0/frames.csv`, and the per-camera image directories. The API never unpacks it into separate objects: every manifest, frame, or image read streams members out of this one tar. Capture tars run large, from hundreds of megabytes to gigabytes, so this bucket dominates the object store's size.
- `reconstructions/<reconstruction_id>/` — the map artifacts:
    - `sfm_model/` — the sparse model the SfM stage produced (cameras, frames, images, points).
    - `features.h5` — per-image keypoints and compressed features.
    - `global_descriptors.h5` — the retrieval descriptors.
    - `opq_matrix.tf` and `pq_quantizer.pq` — the OPQ rotation and the product quantizer behind compressed retrieval.
    - `shards/` — the resume record of a run in flight. The worker deletes this prefix when the reconstruction succeeds, so on a succeeded map it is absent.
- `loki` — log chunks and indexes. Written and read only by Loki itself.

The localizer downloads the whole `sfm_model/` prefix plus the four retrieval files on first use of a map, and holds them in the container's own temporary directory. The [troubleshooting page](troubleshooting.md) covers browsing all three buckets.

## What the database holds

Two schemas. `auth` holds `users`, `tenants`, and `memberships`, mirrored from token claims. The `public` schema holds the content tables: `capture_sessions`, `reconstructions`, `localization_maps`, `localization_map_camera_positions`, `localization_evaluations`, and `localization_sessions`.

The role model: `placeframe_owner` owns every table, and the three services connect under their own roles with grants scoped to what they use. The API's role reads and writes the content tables and reads the auth tables. The auth role writes the auth tables. The lease-server's orchestration role reads and updates the content tables. Row-level security scopes every content table except `localization_sessions` to the current tenant. The [troubleshooting page](troubleshooting.md) covers querying as `placeframe_owner`, and the trap of the `-U postgres` default.

The `database-migrator` container applies the schema directory on every `uv run boatyard up`, so a schema upgrade is part of a normal restart.

> [!NOTE]
> Two schema-evolution hazards come from the migration tooling. A schema change that removes an enum value cannot migrate at all: Postgres cannot drop an enum value, so the change requires rebuilding the database from the schema directory. Grant changes against an existing database abort at the `AUTHZ_UPDATE` gate until you run `uv run migrate --allow-hazard AUTHZ_UPDATE`.

## What deletion removes

Deletion is refused upward and performed downward. The API checks references before it deletes anything, so you delete a capture's lineage from the bottom up:

1. A localization map deletes only its row. No storage object belongs to a map. The map's data is the reconstruction prefix it points at.
2. A reconstruction refuses with 409 while any localization map references it. Once free of maps, its delete removes the whole `reconstructions/<id>/` prefix, then the row.
3. A capture refuses with 409 while any reconstruction references it. Once free of reconstructions, its delete removes the `captures/<id>.tar` object, then the row.

Both delete routes remove the S3 objects before the row. The row id is the only handle to the objects, so a failure between the two steps leaves orphaned objects under a known id, which is recoverable, never a healthy-looking row pointing at missing artifacts. The import path mirrors the order for the same reason: artifacts upload before rows insert.

Database-level cascades are narrow. Every content table references its tenant with `ON DELETE RESTRICT`, so a tenant with data cannot be deleted at all. Memberships cascade from users and tenants. Camera positions cascade from their map.

> [!WARNING]
> Deleting rows with raw SQL bypasses the object cleanup. The API's delete routes are the only path that removes both the row and its objects. A `DELETE FROM reconstructions` in psql leaves the artifacts in the bucket forever.

## What a backup must capture

Three artifacts, no more:

1. The database. Either the volume `placeframe-core-cuda_pf-postgres-data`, or a dump taken with the owner role:

    ```bash
    docker exec placeframe-core-cuda-pf-postgres-1 pg_dump -U placeframe_owner -d placeframe > placeframe.sql
    ```

    Output from a real run, the schema section:

    ```text
    CREATE TABLE auth.memberships (
    CREATE TABLE auth.tenants (
    CREATE TABLE auth.users (
    CREATE TABLE public.capture_sessions (
    CREATE TABLE public.localization_evaluations (
    CREATE TABLE public.localization_map_camera_positions (
    CREATE TABLE public.localization_maps (
    CREATE TABLE public.localization_sessions (
    CREATE TABLE public.reconstructions (
    CREATE EXTENSION IF NOT EXISTS postgis WITH SCHEMA public;
    ```

    The dump includes the `postgis` and `uuid-ossp` extensions because the schema uses spatial indexes and UUID generation. Restore into a Postgres that carries both. The stack's own `placeframe/postgres` image ships them.

2. The object store. The volume `placeframe-core-cuda_seaweedfs-data`, or a bucket-level copy of `captures` and `reconstructions` taken with the credentials from your values file. The `loki` bucket is logs and needs no backup unless you want the incident history. The [troubleshooting page](troubleshooting.md) has the awscli invocation for bucket listing and copy.

3. `boatyard.values.yaml`. It is the only place the object-store keypair, the database role passwords, and the Keycloak admin password live. A restored volume answers to the credentials it was created with, not to the ones a fresh values file invents, so the values file belongs with the data.

Two things deliberately stay out of the backup:

- Keycloak. The realm is rebuilt from the committed realm export at every boot, so the realm costs nothing. User accounts do not survive a teardown either way, because the Keycloak container has no volume. Mint users again with `SEED_TEST_USERS` or through the admin console. Re-created users get new UUIDs, so their first logins create new user rows and new personal tenants in the restored database. Data captured under the old accounts stays in the database but is visible to no new account. Identity is re-mintable. Content is not.
- The container images. They are content-addressed in `boatyard.lock.yml` and re-pull from the registry. An air-gap host that cannot pull needs the images saved separately, which is a host provisioning concern, not a data one.

Take the copies at rest, with the stack stopped. A copy taken mid-run can pair a `working` row with a partial artifact prefix. That pairing is the known reconstruction-audit hazard, and the [troubleshooting page](troubleshooting.md) covers reading it.

## Move data between deployments

The API ships the same export and import paths a backup script would use, one tar per object:

- `GET /capture_sessions/{id}/tar` streams the capture tar.
- `GET /reconstructions/{id}/tar` streams a reconstruction tar. Only succeeded rows export, and the tar carries the whole artifact prefix plus a metadata member holding the row.
- `POST /reconstructions` with the tar imports it. Artifacts upload before rows insert. A missing capture session is refused unless you pass `allow_missing_capture_session=true`, in which case the import synthesizes a stand-in capture row and an identity-pose map so the capture tool can list and validate the map.

The `uv run reconstruction export` and `uv run reconstruction import` verbs drive the same endpoints from the command line. Importing into a fresh deployment is the restore path for single maps. Rebuilding a whole deployment from tars is the volume-restore path above, not one import at a time.

## The Kubernetes tier

The same two stores, as claims instead of volumes: the `pf-postgres` StatefulSet's volume claim holds the database, and the SeaweedFS StatefulSet's claim holds the object store. The GPU workloads hold no state on either tier. The reconstructor's state is the lease rows and the shard prefix in the object store, and the localizer holds the map cache in its container's temporary directory. The [deployment shapes page](../Deployment/deployment-shapes.md) covers the tier's scheduling differences.

## See also

- The [troubleshooting page](troubleshooting.md) holds the bucket-inspection, database-query, and reconstruction-audit recipes this page references.
- The [monitoring page](monitoring.md) covers the log retention behind the `loki` bucket.
- The [security page](security.md) covers the credentials that gate both stores and the network they answer on.
