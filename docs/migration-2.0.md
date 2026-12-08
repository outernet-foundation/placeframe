# Migrate to 2.0

The 2.0 line is the first stable cut of the current architecture. The last stable line, 1.x, shipped the earlier server stack, so this move is a redeployment rather than an in-place upgrade: integrators re-pin packages, and operators bring the stack up through the current path. Deployments already running a 2.0 prerelease update in place. Per-release detail lives in [GitHub Releases](https://github.com/outernet-foundation/placeframe/releases), linked here and never duplicated.

## For API consumers

Re-pin your packages. The published lines move like this:

| Package | Registry | Line |
|---|---|---|
| `org.outernet.placeframe` | Unity, npm scoped registry | 1.x → 2.0 |
| `org.outernet.placeframe.arfoundation` | Unity | 1.x → 2.0 |
| `org.outernet.placeframe.magicleap` | Unity | 1.x → 2.0 |
| `org.outernet.placeframe.apiclient` | Unity | new, on the 2.0 line |
| `org.outernet.placeframe.auth` | Unity | new, on the 2.0 line |
| `PlaceframeApiClient` | NuGet | 0.1.x → 2.0 |
| `@placeframe/api-client` | npm | stays on the 0.1 line |
| `placeframe-common`, `placeframe-core` | PyPI | 2.0 line |

The generated Python client is not on a registry. Install it from the repository and pin a git revision, as the [Python client page](Integration/python-client.md) shows.

Four changes touch code you may already have:

- **The Unity packages ship as a matched set.** The packages pin each other at exact versions, so one release's platform package pulls in that release's whole set. Upgrade the set together.
- **The Unity API client changed source.** The 1.x core package resolved the generated client as `org.nuget.placeframeapiclient` through the NuGet mirror. The 2.0 set ships it as `org.outernet.placeframe.apiclient`, from the same scoped registry as the rest, and the core package pulls it in transitively. Keep the `org.nuget` scope too, because the core package still takes Math.NET and Polly from it. The [Unity page](Integration/unity.md) has the registry setup.
- **The Unity auth handlers moved.** They lived inside the core package, in the `Placeframe.Core` namespace. They now ship as the separate `org.outernet.placeframe.auth` package, where `TokenServerHttpHandler` and `AnonymousIdentityHttpHandler` replace the earlier handler. The [client authentication page](Integration/client-auth.md) covers them.
- **The NuGet client jumps to the 2.0 line.** Its generated surface follows the current server, so recompile and retest rather than swapping the pin alone. The [C# client page](Integration/csharp-client.md) carries the install and a first call.

The TypeScript client keeps its own 0.1 line. Its numbering does not mirror the server's, so pin it and verify it against your server's API console. The [TypeScript client page](Integration/typescript-client.md) has the install.

Clients and servers ship as matched sets. Each server release cuts the full set of client packages together, the capture tier repins its registry pins after each release, and the phone and box capture apps ship as a matched pair with each other. Pin exact versions, and re-pin the whole set when you upgrade a server.

## For operators

Your starting point decides the path.

**From a 1.x-era deployment.** That stack ran the repository's compose files with an environment file. The current stack resolves from `boatyard.values.yaml` instead, and no tooling migrates a 1.x deployment or its data. Bring up a fresh stack with the [getting started](Deployment/getting-started.md) guide and treat the old deployment as retired.

**From a 2.0 prerelease.** The dev channel runs the same architecture as the stable cut, so the update is the normal flow:

1. Update your checkout. A release re-pins the images the stack runs.
2. Fix your values file, using the knob changes below.
3. Run `uv run boatyard up`. It pulls the newly pinned images, recreates the containers whose configuration changed, and applies the database migrations automatically.

The values-file changes:

- `GPU_CONTENDED` is retired. Set `GPU_SLOTS` instead: `true` maps to `GPU_SLOTS: 1`, `false` to `2`. The key is required, has no default, and is fixed once the stack has booted.
- Retired keys do not fail silently. A values key that no selected bundle consumes is refused, and a retired key is consumed by nothing, so an old key stops `up` with a refusal that names the key and ends `is consumed by no surface`. Remove retired keys rather than carrying them forward.

An air-gap host cannot pull the new images from the registry. Transfer the new image set to the host the same way the host was first provisioned. The [backup and data lifecycle page](Operations/backup-and-data-lifecycle.md) homes the image-provisioning note.

## What stays put

- The auth model and the `/server-info` discovery flow. Clients keep asking the server which auth shape it runs, and the wire values are unchanged. See [client authentication](Integration/client-auth.md).
- The deployment shapes: tunneled with OIDC, tunneled anonymous, air-gap LAN, and the Kubernetes tier. See [deployment shapes](Deployment/deployment-shapes.md).
- The storage layout. Rows live in Postgres and blobs in the object store, and upgrades apply schema migrations automatically. See [backup and data lifecycle](Operations/backup-and-data-lifecycle.md).
- The API console at your server's public URL. After any upgrade, browse it to read the exact schema your clients compile against. See [the Integration index](Integration/index.md).
