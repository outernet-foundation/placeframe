# Deploy your first Placeframe stack

This page continues the README quick start. You fill in the deployment values, pick your bundles, bring the stack up with boatyard, and verify the API answers at its public URL. By the end you have a running stack that a client can connect to.

## Before you begin

- [uv](https://docs.astral.sh/uv/getting-started/installation/) installed.
- Docker Engine running, with the NVIDIA container toolkit configured for your GPU. Placeframe is CUDA-first. AMD GPUs work through the experimental ROCm path.
- An [ngrok](https://ngrok.com) account, with a reserved static domain and your authtoken from the dashboard. The free tier includes one static subdomain. The [README](https://github.com/outernet-foundation/placeframe) covers the signup steps.
- The repo checked out, and `boatyard.values.sample.yml` copied to `boatyard.values.yaml` at the repo root. The values file is gitignored, so your secrets never enter git.

Run every command in this guide from the repo root. Boatyard resolves your deployment from the files in the working directory.

Boatyard downloads its own pinned Compose binary on first use and caches it under `~/.cache/boatyard/`. You do not need a separate Docker Compose install.

## Fill in the values file

Open `boatyard.values.yaml` and fill the placeholders. Three places need your input.

1. Set `public_host` to your reserved ngrok domain. Keep the sample's `public_scheme: https`, the scheme the tunnel serves. The host is bare, with no scheme and no port.

   ```yaml
   public_host: <your-ngrok-domain>
   public_scheme: https
   public_port: 443
   ```

   Set `public_port: 443` as well. Without it, boatyard mints `PUBLIC_URL` with the gateway port attached, `https://<your-ngrok-domain>:8443`, and the tunnel serves only the bare domain. Everything derived from the public URL, from the OIDC endpoints to Grafana's root URL, would then point where the tunnel cannot answer.

2. Set the two ngrok values to the same domain and your authtoken.

   ```yaml
   values:
     NGROK_DOMAIN: <your-ngrok-domain>
     NGROK_AUTHTOKEN: <your-ngrok-authtoken>
   ```

3. Set `GPU_SLOTS` to the number of GPUs the stack may use. The sample ships `1`, which is right for a single-GPU machine. The key has no default. The stack refuses to start without it, and the value is fixed after boot.

The sample's remaining values are safe for a first deployment. The full key-by-key reference, including everything you can override, lives on the [configuration page](configuration.md).

> [!NOTE]
> The sample's object-store pair `S3_ACCESS_KEY: admin` / `S3_SECRET_KEY: password` is a development default. It is fine for bring-up and evaluation. Set your own credentials before storing real capture data.

## Pick your bundles

The `bundles:` list selects what runs. Bundle names are qualified: the core names its GPU variant, and the optional edges name their provider.

| Bundle | What it selects |
|---|---|
| `core-cuda` | The API, database, object store, observability, and both GPU services, built for CUDA |
| `core-rocm` | The same core, built for ROCm. AMD hosts swap this in for `core-cuda` |
| `auth-keycloak` | The OIDC edge: Keycloak plus the realm configurator. Omit it to run anonymous |
| `tunnel-ngrok` | The ngrok relay that publishes your stack on the public internet |

The sample default is the anonymous tunneled shape:

```yaml
bundles: [core-cuda, tunnel-ngrok]
```

One rule keeps the values file honest: a values key that no selected bundle consumes is refused. When you drop a bundle from the list, drop its block from `values:` too. Dropping `tunnel-ngrok` means removing `NGROK_DOMAIN` and `NGROK_AUTHTOKEN`.

## Bring the stack up

From the repo root, run:

```bash
uv run boatyard up
```

Boatyard resolves the assembly, materializes one compose project per selected bundle plus the gateway, pulls the images, creates the shared network, and starts everything detached. On first boot the database containers create the database and run the migrations automatically, so there is no manual migration step.

The first run pulls several gigabytes of GPU images and takes a while on a slow link. Pass `--quiet-pull` to suppress the per-layer progress display.

Confirm the stack is up by listing the Placeframe containers:

```bash
docker ps --filter name=placeframe
```

Output from a real run, trimmed to the container names:

```text
placeframe-core-cuda-seaweedfs-admin-1
placeframe-core-cuda-gpu-orchestrator-1
placeframe-core-cuda-pf-postgres-1
placeframe-core-cuda-seaweedfs-1
placeframe-core-cuda-api-1
placeframe-core-cuda-lease-server-1
placeframe-core-cuda-localizer-1
placeframe-boatyard-gateway-1
placeframe-tunnel-ngrok-ngrok-1
placeframe-core-cuda-grafana-1
placeframe-core-cuda-alloy-1
placeframe-core-cuda-loki-1
placeframe-core-cuda-seaweedfs-audit-1
```

## Verify the stack answers

1. Open `https://<your-ngrok-domain>` in a browser. The root redirects to the API console, which renders the full OpenAPI schema. From the console you can read every endpoint and send test requests.

2. Ask the server how it is configured. The `server-info` endpoint needs no credentials:

   ```bash
   curl https://<your-ngrok-domain>/server-info
   ```

   Response from a real run of the sample's bundle set:

   ```json
   {"auth_mode":"disabled","issuer_url":null,"auth_url":null,"token_url":null,"audience":null}
   ```

   `auth_mode: "disabled"` means anonymous mode, which is what the sample's bundle list selects. With logins enabled, the same call reports `"keycloak"` and adds the public OIDC endpoints, as the next section shows.

The ngrok inspector is not reachable from the host: the agent binds it to the container's own loopback, and the published port 4040 connects to nothing. When the public URL does not answer, read the agent's log with `docker logs placeframe-tunnel-ngrok-ngrok-1`, or ask the inspector inside the container:

```bash
docker exec placeframe-tunnel-ngrok-ngrok-1 wget -qO- http://127.0.0.1:4040/api/tunnels
```

## Turn on logins

The sample runs anonymous: every client shares one identity, and all captured data is visible to every client. To require per-user logins instead, switch to the OIDC shape.

1. Add the auth bundle:

   ```yaml
   bundles: [core-cuda, auth-keycloak, tunnel-ngrok]
   ```

2. Uncomment the auth block under `values:`. The `AUTH_*` lines derive the OIDC endpoints from your public URL, so leave their references as the sample spells them. Set the Keycloak admin password to a password of your choosing. The other three `KEYCLOAK_*` lines keep the sample's values.

   ```yaml
   AUTH_ISSUER_URL: ${PUBLIC_URL}/auth/realms/placeframe-dev
   AUTH_JWKS_URL: ${EDGE_BASE_URL}/auth/realms/placeframe-dev/protocol/openid-connect/certs
   AUTH_AUTHORIZATION_ENDPOINT: ${PUBLIC_URL}/auth/realms/placeframe-dev/protocol/openid-connect/auth
   AUTH_TOKEN_ENDPOINT: ${PUBLIC_URL}/auth/realms/placeframe-dev/protocol/openid-connect/token
   AUTH_AUDIENCE: placeframe-api
   KEYCLOAK_ADMIN_PASSWORD: <your-keycloak-admin-password>
   KEYCLOAK_ACCESS_TOKEN_LIFESPAN: 3600
   KEYCLOAK_SSO_SESSION_IDLE_TIMEOUT: 2592000
   KEYCLOAK_SSO_SESSION_MAX_LIFESPAN: 2592000
   ```

3. Seed a test user. The realm starts with no users. With `SEED_TEST_USERS` set, the configurator creates or updates those users at boot, with a complete profile so the first login works:

   ```yaml
   SEED_TEST_USERS: user:password
   ```

   The value is a comma-separated list of `username:password` pairs, so `SEED_TEST_USERS: user:password,user2:password2` seeds two users.

4. Apply the change:

   ```bash
   uv run boatyard up
   ```

   Running `up` again re-resolves the assembly and recreates the containers whose configuration changed.

5. Verify. The server now reports the auth shape, with the OIDC endpoints derived from your public URL:

   ```bash
   curl https://<your-ngrok-domain>/server-info
   ```

   ```json
   {"auth_mode":"keycloak","issuer_url":"https://<your-ngrok-domain>/auth/realms/placeframe-dev","auth_url":"https://<your-ngrok-domain>/auth/realms/placeframe-dev/protocol/openid-connect/auth","token_url":"https://<your-ngrok-domain>/auth/realms/placeframe-dev/protocol/openid-connect/token","audience":"placeframe-api"}
   ```

   In the API console, authorize with the `oauth2` scheme and log in with the username `user` and the password `password`. Authenticated requests now carry that user's identity, and each user's data is separate.

## Bring the stack down

```bash
uv run boatyard down
```

Teardown covers every bundle the repo declares, whether or not you selected it, so dropping a bundle from your values file and running `down` still cleans up its containers. The shared network comes down last.

The named volumes, which hold the database and the object store, survive `down`. Pass `--volumes` to remove them too, which deletes all stored data.

## Troubleshooting

| What you see | What to do |
|---|---|
| `boatyard.values.yaml is required` | Copy `boatyard.values.sample.yml` to `boatyard.values.yaml` at the repo root and fill it in |
| A refusal naming a values key, ending `is consumed by no surface` | The key belongs to a bundle you dropped from `bundles:`. Remove the key or add the bundle back |
| `an auth option is selected; public_host is required in boatyard.values.yaml` | `auth-keycloak` needs a public face. Set `public_host` |
| An image pull fails with `not found` | Your working tree names images that were never built or published. Build them with `uv run boatyard build --targets api`, substituting the failing service, then run `up` again |

For deeper diagnosis, see the [troubleshooting runbook](../Operations/troubleshooting.md).

## Next steps

- Pick the shape that matches your deployment on the [deployment shapes](deployment-shapes.md) page: tunneled with OIDC, tunneled anonymous, air-gap LAN, or Kubernetes.
- When something breaks in operation, start with the [troubleshooting runbook](../Operations/troubleshooting.md).
