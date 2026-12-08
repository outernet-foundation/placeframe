# Troubleshooting

Runbook recipes for investigating what the system actually did: reading the database as the application sees it, inspecting the object store, auditing a finished reconstruction, queueing a rerun, and reading the GPU actuation timeline.

The commands run on the Docker host of a running deployment. They name the CUDA bundle's containers. A ROCm deployment names its containers `placeframe-core-rocm-*` instead. Recipes that read an image reference or credentials run from the repo root, where `boatyard.lock.yml` and `boatyard.values.yaml` live.

## Read the database as the application

The application tables are owned by the `placeframe_owner` user, and row-level security is scoped to it. Query the database through that user:

```bash
docker exec placeframe-core-cuda-pf-postgres-1 psql -U placeframe_owner -d placeframe -c "<query>"
```

Output from a real run:

```text
 count
-------
     8
(1 row)
```

A bare `psql -U postgres` lands in a default schema with no application tables visible. If your query returns nothing where you expect rows, check the user before suspecting the data.

## Inspect the object store

Captures, reconstructions, and logs live as S3 objects in the deployment's SeaweedFS. List a bucket with the awscli image pinned in the lock file. The credentials are the object-store pair from your `boatyard.values.yaml`, which defaults to `admin` / `password` in development:

```bash
docker run --rm --network placeframe-shared \
  -e AWS_ACCESS_KEY_ID=admin -e AWS_SECRET_ACCESS_KEY=password -e AWS_DEFAULT_REGION=us-east-1 \
  $(grep -A3 'INITIALIZE_S3_IMAGE:' boatyard.lock.yml | grep 'linux/amd64' | awk '{print $2}') \
  s3 ls s3://captures/ --recursive --endpoint-url http://seaweedfs:8333
```

Output from a real run, trimmed:

```text
2026-12-06 07:34:41  191590400 3edc7cad-f7bc-48a2-b307-1da03d6cf712.tar
2026-12-06 07:34:44  606443520 a5c4356d-22b1-4612-9a0d-6d359890f362.tar
```

Single objects need no credentials at all. The object store's filer serves buckets unauthenticated from inside the deployment's network, so the fastest single-object read runs inside the store's own container:

```bash
docker exec placeframe-core-cuda-seaweedfs-1 curl -s \
  http://localhost:8888/buckets/captures/<capture_session_id>.tar -o /tmp/capture.tar
```

Two more surfaces exist for browsing and cluster operations:

- The admin web console is published on the host at port 59001. Log in as `admin` with the object-store secret key as the password.
- `weed shell` answers cluster questions, such as volume placement, that the console does not. Run it inside the store's container: `docker exec placeframe-core-cuda-seaweedfs-1 weed shell -master=localhost:9333`.

> [!NOTE]
> Presence of `sfm_model/` under `reconstructions/<id>/` means SfM completed, whatever the database row says. A worker that dies after uploading but before its success report is accepted leaves a complete prefix under a non-terminal row. The shards beside it are the resume record.

## Audit a finished reconstruction

Check a finished map against its capture: pull the reconstruction's SfM artifacts and the capture's pose priors side by side, read the run's options and metrics from the database, then run the audit verbs.

1. Find the IDs. List reconstructions with `uv run reconstruction list`, then read the capture session id from the database:

   ```bash
   docker exec placeframe-core-cuda-pf-postgres-1 psql -U placeframe_owner -d placeframe \
     -t -A -c "SELECT capture_session_id FROM reconstructions WHERE id='<rid>';"
   ```

2. Pull the SfM artifacts from the object store, using the awscli invocation from the recipe above:

   ```bash
   RID=<reconstruction_id>; CID=<capture_session_id>; WORK=/tmp/recon_audit/$RID
   mkdir -p "$WORK/sfm" "$WORK/cap"
   for f in frames.txt frame_poses.npz rigs.txt cameras.txt images.txt points3D.txt; do
     docker run --rm --network placeframe-shared -v "$WORK/sfm":/work \
       -e AWS_ACCESS_KEY_ID=admin -e AWS_SECRET_ACCESS_KEY=password -e AWS_DEFAULT_REGION=us-east-1 \
       $(grep -A3 'INITIALIZE_S3_IMAGE:' boatyard.lock.yml | grep 'linux/amd64' | awk '{print $2}') \
       s3 cp s3://reconstructions/$RID/sfm_model/$f /work/$f --endpoint-url http://seaweedfs:8333
   done
   ```

3. Pull the capture tar and extract the pose priors and manifest:

   ```bash
   docker exec placeframe-core-cuda-seaweedfs-1 curl -s \
     http://localhost:8888/buckets/captures/$CID.tar -o /tmp/cap.tar
   docker cp placeframe-core-cuda-seaweedfs-1:/tmp/cap.tar "$WORK/cap.tar"
   tar -xf "$WORK/cap.tar" -C "$WORK/cap" manifest.json rig0/frames.csv
   ```

4. Read the run's options and quality metrics from the database:

   ```bash
   docker exec placeframe-core-cuda-pf-postgres-1 psql -U placeframe_owner -d placeframe -c "
     SELECT manifest->'options', manifest->'metrics'->'all_verified_matches',
            manifest->'metrics'->'map_image_count'
     FROM reconstructions WHERE id='<rid>';"
   ```

   Output from a real run, trimmed to the metric columns:

   ```text
    ?column? | ?column? | ?column?
   ----------+----------+----------
    {...}    | 7281     | 372
   ```

5. Run the audit verbs against the pulled files:

   ```bash
   uv run audit-capture-reconstruction "$WORK/sfm" "$WORK/cap/rig0/frames.csv"
   uv run displacement-check "$WORK/sfm" "$WORK/cap/rig0/frames.csv"
   ```

   The audit prints the capture frame count, the registered rig frame count, loop-closure drift, capture teleports, and a trajectory shape report, and writes `audit_summary.json` and `audit_residuals.csv` beside the SfM files. The displacement check flags consecutive-frame displacement outliers and long-range track evidence.

> [!WARNING]
> `frames.csv` and `frames.txt` are different files with different quaternion orders. The capture tar's `frames.csv` carries `world_from_rig` quaternions in xyzw order, scalar last. The SfM output's `frames.txt` carries `rig_from_world` quaternions in wxyz order, scalar first. The audit verbs parse both correctly. Hand-rolled parsing that confuses the two silently corrupts the comparison.

## Queue a rerun

Queue a new reconstruction of an existing capture, optionally with one option overridden, through the API. Open the API console at your deployment's public URL, authorize as on the [getting-started page](../Deployment/getting-started.md), and post to `/reconstructions`:

```json
{
  "create": {"capture_session_id": "<capture_session_id>"},
  "options": {"sequential_window_m": 5.0}
}
```

The `options` object is optional. Omit it to rerun with default options. The response echoes the new row with its queue position, and the reconstructor claims it on its next poll.

The database path does the same without network access. Copy a source reconstruction's row with one option overridden, or with its manifest unchanged to rerun as-is:

```bash
docker exec placeframe-core-cuda-pf-postgres-1 psql -U placeframe_owner -d placeframe -c "
  INSERT INTO reconstructions (tenant_id, capture_session_id, status, manifest_version, manifest)
  SELECT tenant_id, capture_session_id, 'queued'::reconstruction_status, manifest_version,
         jsonb_set(manifest, '{options,<field>}', to_jsonb(<value>))
  FROM reconstructions WHERE id='<source_recon_id>' RETURNING id;"
```

Watch the rerun take its turn in the reconstructor's stream: `{service_name="reconstructor"} |= "reconstruction_id=<new_id>"`.

> [!NOTE]
> The `uv run reconstruction` verb offers export, import, and list only. Creating a rerun goes through the API or the database, not the verb.

## Read the GPU actuation timeline

The gpu-orchestrator decides how many localizer and reconstructor containers run. Its stream records every decision, so the demand-driven swap timeline is readable from this one stream:

- `starting localizer container placeframe-core-cuda-localizer-1 desired=2` and the matching `stopping ...` lines, one per container start and stop.
- Policy mutation lines such as `pinned localizers old=0 new=1`, logged on every change.
- The strand error `pinning all 1 slots to the localizer strands 3 queued jobs, PATCH /policy to release a pin`, raised when a full-card pin meets queued work.

Read the stream from Loki with the query `{service_name="gpu-orchestrator"}`, or straight from the container with `docker logs placeframe-core-cuda-gpu-orchestrator-1`. The [monitoring page](monitoring.md) covers the query forms.

For the live state rather than the history, the orchestrator answers on the host's loopback only. Its port is `127.0.0.1:5687`:

```bash
curl http://127.0.0.1:5687/state
```

Output from a real run, trimmed:

```json
{"running_localizers":1,"running_reconstructors":0,"healthy_localizers":1,"desired_localizers":1,"desired_reconstructors":0,"localization_demand_active":false,"reconstruction_demand_active":false,"queued":0,"in_flight":0,"effective_slots":1}
```

The `uv run gpu-policy status` and `uv run gpu-policy set` verbs drive the same surface, and the orchestrator's own schema console at `http://127.0.0.1:5687/schema` documents the state and policy endpoints in full.

## See also

- The [monitoring page](monitoring.md) covers the query forms these recipes assume and the full map of where every service logs.
- The [getting-started page](../Deployment/getting-started.md) covers the first-deployment failures, including image pulls and values-file refusals.
