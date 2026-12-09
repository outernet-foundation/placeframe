# Deployment shapes

A deployment shape is the combination of how clients reach your stack and whether requests carry user identities. You select both in `boatyard.values.yaml`: the public face (`public_host` and `public_scheme`) decides how clients connect, and the `bundles:` list decides whether Keycloak rides. This page routes you to your shape.

The walk-through for the tunneled shapes, including first `up` and verification, is the [getting started](getting-started.md) guide. This page assumes you know how a values file is filled.

## Which shape are you?

| Your situation | Shape |
|---|---|
| Clients on the public internet, users must log in | [Tunneled with OIDC](#tunneled-with-oidc) |
| Clients on the public internet, no logins needed (demos, evaluation) | [Tunneled anonymous](#tunneled-anonymous) |
| Clients on a closed LAN only, no external exposure | [Air-gap LAN](#air-gap-lan) |
| You run Kubernetes instead of a single Docker host | [Kubernetes](#kubernetes) |
| Cleartext HTTP on a LAN, but with logins | [Not supported](#the-rejected-combination) |

## How the two axes work

The [security page](../Operations/security.md) covers the auth and network model behind both axes.

## Tunneled with OIDC

The default public-facing shape: an ngrok relay in front, HTTPS to clients, and Keycloak behind it issuing tokens. Every request carries a user identity, and each user's data is separate.

```yaml
bundles: [core-cuda, auth-keycloak, tunnel-ngrok]
```

For the step-by-step path from a clean machine, including login verification, read [getting started](getting-started.md).

## Tunneled anonymous

The sample's default: the same relay and HTTPS front door, with no credentialing at all. Useful for exposing a demo or an evaluation deployment where logins would be overhead.

```yaml
bundles: [core-cuda, tunnel-ngrok]
```

The shared-identity consequence of anonymous mode is covered in the [security page](../Operations/security.md).

## Air-gap LAN

For a stack that never leaves your network: no relay, no tunnel account, no TLS. Phones and other clients on the LAN talk to the edge directly.

```yaml
public_host: <lan-ip-of-this-machine>
bundles: [core-cuda]

values:
  # NGROK_DOMAIN and NGROK_AUTHTOKEN must go: a values key
  # no selected bundle consumes is refused
```

`public_scheme` is omitted here because its default is `http`, which is the only scheme this shape uses. The edge publishes on all interfaces at the gateway port, so clients browse to `http://<lan-ip>:8443` and reach the same API console as the tunneled shapes. To move the port, set `gateway_port:` in the values file.

Auth is off in this shape, which is the design, not a limitation you should work around. See [the rejected combination](#the-rejected-combination) for why cleartext-with-logins does not exist and why there is no self-signed-certificate variant.

Verify from any device on the LAN: `http://<lan-ip>:8443/server-info` answers with `"auth_mode":"disabled"`, the same check as the [getting started](getting-started.md) verification.

Keep the machine firewalled to your LAN. The edge binds all interfaces, so anything that can route to the port can reach the stack, and in anonymous mode it can also write to it.

## The rejected combination

Cleartext HTTP with OIDC enabled is refused at API boot, whatever the network. The guard in the API's settings spells out the reason:

```text
AUTH_ISSUER_URL is set but PUBLIC_URL is cleartext http; OAuth must not travel unencrypted.
```

Sending OAuth credentials unencrypted is the hazard, and the air-gap shape exists to remove the ceremony this refusal would otherwise force on you.

The neighboring idea, TLS on the LAN with a self-signed certificate, is deliberately not a shape. It would mean generating an internal CA and distributing it to every client device, which is exactly the pain the anonymous LAN shape removes. If you need authenticated users, run a tunneled shape.

## Kubernetes

The same service descriptions compile into a second rendering: the Kubernetes manifest committed at `deploy/generated/k8s/manifests.yaml`. It runs the same API, database, object store, lease server, Keycloak, localizer, and reconstructor, with observability chart-rendered in.

The Kubernetes tier differs from the single-machine tier where the GPU is concerned:

- The localizer and reconstructor run as deployments you schedule onto GPU nodes. There is no gpu-orchestrator on Kubernetes, because that service drives the local Docker daemon, a machine-scoped mechanism. The pin policy, `uv run gpu-policy`, and the demand-driven container swap are compose-only.
- The reconstructor scales to zero between jobs through KEDA. The KEDA operator is cluster infrastructure, installed once per cluster. Without it the reconstructor stays at zero replicas and nothing reconstructs. The committed manifest caps that scaling at 8 replicas.
- The localizer runs always-on instead of scaling with query demand.
- Keycloak realm setup runs as a Job on each apply, where the compose shape runs it as a boot container.

If you run your own cluster, apply the manifest with the tooling you already use, and install KEDA first.

The manifest reads every credential from a `placeframe-secrets` Secret you provision yourself. The generated mint list `deploy/generated/secrets.txt` carries the exact key set: random values for the credentials, real or empty values for the passthroughs.

The manifest ships no Ingress, so the public edge is cluster infrastructure. The manifest also publishes no host ports. Reach the API directly with `kubectl port-forward deploy/api 8000:8000`.

For a local trial, use k3d and the local rendering:

```bash
k3d cluster create score-poc --no-lb --k3s-arg "--disable=traefik@server:0"
uv run boatyard generate-score --local
kubectl apply -f deploy/generated/k8s/manifests.local.yaml
```

The `--local` flag selects the local storage class and writes to the gitignored `manifests.local.yaml`. Keep the local rendering on local clusters: applying it to a real cluster leaves the Postgres and SeaweedFS volumes unbindable on the next rebuild. A fresh k3d cluster pulls through Docker Hub, whose unauthenticated rate limit can fail a cold start, so preload large images into the cluster if pulls stall:

```bash
docker save <image> | docker exec -i k3d-score-poc-server-0 ctr -n k8s.io images import -
```

## See also

- [Getting started](getting-started.md): the full walk-through for the tunneled shapes, with the same values the sample ships.
- [Configuration](configuration.md): every values key and environment variable, generated from the repo.
- [Security](../Operations/security.md): the auth model, the anonymous boundary, and the network isolation of internal services.
- [Architecture](../Concepts/architecture.md): why the GPU services split off the API and how the lease model schedules work.
