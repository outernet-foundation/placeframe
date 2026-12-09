# Security

The trust model of a running deployment: who authenticates to what, which network paths exist, and which surfaces answer without credentials. Read this before you expose a deployment past your own machine, and again before you put real capture data on one.

## The API is an OIDC resource server

At boot the API asks exactly one question: is `AUTH_ISSUER_URL` set? Set, it runs the OIDC backend and verifies bearer tokens. Unset, it runs the anonymous backend. The mode is structural, and a half-configured auth block is a loud boot error in either direction, never a runtime authentication mystery: the issuer requires its three endpoint variables, and the endpoints without an issuer are refused as well.

What token verification does:

- Signatures must be RS256. No other algorithm is accepted.
- Keys come from the JWKS endpoint, which is the compose-network address of the edge, reachable only from inside the deployment. Keys are cached and refreshed in the background, so a Keycloak restart does not wedge the API.
- Every token must carry `exp`, `iat`, and `sub`. The audience must equal `AUTH_AUDIENCE`, which defaults to `placeframe-api`. The issuer must match. A 60-second leeway absorbs clock skew between the API and the issuer.
- The API never issues tokens and never sees a password. Keycloak is the only issuer. The flows a client runs, and how each typed client attaches the resulting token, are on the [client authentication page](../Integration/client-auth.md).

The API knows the OIDC protocol, not the provider. All five `AUTH_*` variables are passed through verbatim from your values file, because none of the provider-specific spellings, the realm path, the `/auth` route prefix, or the internal host, are derivable by the API. A deployment can swap Keycloak for any OIDC issuer that mints the same claims without touching API code.

Identity rows are created lazily. The first request that arrives with a new `sub` inserts the matching user row and its personal tenant. Keycloak is the record of credentials. The database is the record of content and of who owns it.

The cleartext combination is refused rather than warned about: setting the issuer while `PUBLIC_URL` is cleartext `http` fails at API boot, whatever the network. The [deployment shapes page](../Deployment/deployment-shapes.md) covers the refusal, the three supported combinations, and why the air-gap shape is anonymous by design.

With the auth bundle mounted, Keycloak's realm administration answers at `<your-public-url>/auth/` behind the bootstrap admin credentials, whose password is your `KEYCLOAK_ADMIN_PASSWORD`. The realm is rebuilt from the committed realm export at every boot and starts with no users. Mint them with `SEED_TEST_USERS` or through the admin console. Token and session lifespans ride the `KEYCLOAK_*` values keys.

## Anonymous mode boundaries

When the issuer is unset, the API ignores client identity entirely. Every request authenticates as one shared anonymous user, a fixed sentinel UUID, scoped to one shared tenant. All anonymous clients read and write the same data. A map captured on one device is visible to any other. An identification header a client volunteers, Unity sends `X-Anonymous-Identity`, is ignored. The [deployment shapes page](../Deployment/deployment-shapes.md) covers when that trade is acceptable.

The boundary of the mode: anonymous disables the API's application auth only. The adjacent services keep their own logins in every mode, Grafana through the identity provider or its anonymous access, and the object-store admin console through its own password. And the edge never authenticates anything itself. Whatever protection a route has lives in the service behind it.

## Network isolation

All services of a deployment talk on the internal Docker network. The one intended public entry is the edge, listening in cleartext on the gateway port, 8443 by default, on all interfaces. In the tunneled shapes the relay sits in front of the edge and terminates TLS. In the LAN shape the edge's own port is the public face, and the [deployment shapes page](../Deployment/deployment-shapes.md) covers keeping that machine firewalled to your LAN.

Surfaces published on the host beyond the edge:

| Surface | Bind | Credentials |
|---|---|---|
| Object-store admin console | all interfaces, port 59001 | `admin` plus the object-store secret key |
| ngrok inspector, tunnel shapes only | host port 4040 published, but deaf: the agent binds the container's loopback only | none |
| gpu-orchestrator | loopback only, port 5687 | none |

Everything else is unreachable from off the host: the API's own listener, the lease-server, the localizer, the reconstructor, Postgres, the object store's S3 and filer ports, Loki, Alloy, Grafana, and Keycloak's container port all answer only inside the Docker network. The edge is the only router from the public side, and it routes four path families: everything else to the API, `/grafana` to Grafana, `/loki` to Loki, and `/auth` to Keycloak in the auth shape.

The lease-server carries the isolation furthest. It has no auth middleware in any mode and no route from the edge. The reconstructor reaches it by container DNS, and the Docker network is the entire security boundary. That is a design position, not an omission: the lease endpoints carry no user identity, so a token check there would verify nothing the callers use.

Internal calls carry no tokens. Where a shared secret exists between services, it rides the values file: the object-store keypair for S3 and the per-service database role passwords for Postgres. The object-store filer serves bucket contents with no credentials at all from inside the network, which is an operator convenience and a reason the network boundary matters. The [troubleshooting page](troubleshooting.md) holds the inspection recipe. The object-store keypair defaults to `admin` / `password` in the sample values. Change it before storing real capture data, as the [getting started page](../Deployment/getting-started.md) notes.

## The gpu-orchestrator socket bind

The gpu-orchestrator starts and stops localizer and reconstructor containers through the host's Docker daemon. The compose artifact binds `/var/run/docker.sock` into its container, and that bind is the only sanctioned socket bind in the stack.

Treat it as the deepest trust in the deployment. Access to the Docker socket is root-equivalent on the host, so a compromised gpu-orchestrator container means a compromised host. The service mitigates nothing, and is not meant to. It runs the repo's own image, holds no route from the edge, and its HTTP surface, the state and policy endpoints, publishes on the host's loopback only at `127.0.0.1:5687`, which refuses the LAN by construction.

The bind is also why the service is compose-only. The Kubernetes tier runs its GPU workloads as deployments and has no orchestrator and no socket bind, as the [deployment shapes page](../Deployment/deployment-shapes.md) covers.

## Unauthenticated surfaces

Every path that answers without credentials, so the exposure is a decision rather than a surprise:

- On the API: `/server-info`, `/health`, the OpenAPI schema console at `/schema`, and the root redirect to it. `/server-info` reports the auth shape and the public OIDC parameters, never the internal JWKS endpoint, so it is safe to call before any login.
- The edge's `/loki` prefix. Loki runs with authentication disabled and the edge routes the whole Loki HTTP API, so anyone who can reach the public URL can read and push the deployment's logs. The phone relies on this path to ship its own and the ZED box's logs. The [monitoring page](monitoring.md) covers the route and its query forms.
- Grafana in a deployment without the auth bundle: anonymous admin access, because the evaluation shape runs over plain HTTP. The [monitoring page](monitoring.md) covers Grafana access in both shapes.
- The ngrok inspector in tunnel shapes: the host port 4040 is published but connects to nothing, because the agent binds the inspector to the container's own loopback. Read it with `docker exec` into the tunnel container, as the [getting started page](../Deployment/getting-started.md) shows.

Of these, only the `/loki` family and the anonymous-shape Grafana expose data. Size that exposure against who can reach your public URL before choosing the anonymous tunneled shape.

## See also

- The [deployment shapes page](../Deployment/deployment-shapes.md) homes the supported combinations, the refused fourth, and the LAN firewall advice.
- The [client authentication page](../Integration/client-auth.md) homes the client-side flows this page's server-side model answers.
- The [monitoring page](monitoring.md) homes Grafana access and the log routes.
- The [backup and data lifecycle page](backup-and-data-lifecycle.md) homes what the credentials here gate.
