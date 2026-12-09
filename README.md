# Placeframe

Placeframe is a self-hosted visual positioning system: capture a place once, then localize any camera-equipped device against that map, on infrastructure you control.

Shared reference frames are what multi-device AR runs on, and getting one usually means a hosted positioning service where your camera imagery and your maps live in a vendor's cloud, under terms that can change. Placeframe is for teams who need that capability on their own infrastructure: industrial sites, research labs, cultural venues, anyone who cannot hand camera feeds to a third party. The whole stack is Apache-2.0. It runs from one GPU host or a Kubernetes cluster, and every part of it is forkable. Placeframe is a project of [The Outernet Foundation](https://outernetfoundation.org).

[![Integrate](https://github.com/outernet-foundation/placeframe/actions/workflows/integrate.yml/badge.svg)](https://github.com/outernet-foundation/placeframe/actions/workflows/integrate.yml)
[![Release](https://img.shields.io/github/v/release/outernet-foundation/placeframe?include_prereleases)](https://github.com/outernet-foundation/placeframe/releases)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](https://github.com/outernet-foundation/placeframe/blob/main/LICENSE)
[![npm](https://img.shields.io/npm/v/org.outernet.placeframe)](https://www.npmjs.com/package/org.outernet.placeframe)
[![PyPI](https://img.shields.io/pypi/v/placeframe-core)](https://pypi.org/project/placeframe-core/)

**Status:** in active development. The current architecture ships as prereleases, ahead of the stable line that carries the earlier server stack. Moving between the two is covered by the [migration guide](https://outernet-foundation.github.io/placeframe/migration-2.0/). The tested envelope is room and building scale, and [known limitations](https://outernet-foundation.github.io/placeframe/Operations/faq-known-limitations/) lists the rest.

## Quick start

One GPU host to a verified deployment in four steps. You need [uv](https://docs.astral.sh/uv/getting-started/installation/), Docker Engine with the NVIDIA container toolkit, an NVIDIA CUDA GPU (experimental [ROCm](https://rocm.docs.amd.com/) support), and a free [ngrok](https://ngrok.com) account. Boatyard downloads its own pinned Compose binary, so a separate Docker Compose install is not needed.

1. Sign up at [ngrok.com](https://ngrok.com) and reserve a static domain, which the free tier includes.

2. Copy `boatyard.values.sample.yml` to `boatyard.values.yaml` and fill in `public_host`, `NGROK_DOMAIN`, and `NGROK_AUTHTOKEN`. The sample's remaining values are safe for a first deployment.

3. Bring the stack up. The first run pulls several gigabytes of GPU images, so it takes a while on a slow link:

   ```bash
   uv run boatyard up
   ```

4. Verify. Open `https://<your-ngrok-domain>` in a browser and the root redirects to the API console, which renders the full OpenAPI schema. Or ask the server directly, since `server-info` needs no credentials:

   ```bash
   curl https://<your-ngrok-domain>/server-info
   ```

   On the sample's anonymous bundle set it answers `{"auth_mode":"disabled",...}`.

Tear down with `uv run boatyard down`. The named volumes survive teardown, so stored data is still there on the next `up`.

The [getting started](https://outernet-foundation.github.io/placeframe/Deployment/getting-started/) guide is the continuation: turning on per-user logins with the bundled [Keycloak](https://www.keycloak.org/), seeding a test user, bundle selection, and troubleshooting for the first deployment.

## Features

- **Self-hosted, start to finish.** One Docker host or a Kubernetes cluster, resolved from a single values file, with no vendor cloud anywhere in the loop. ([deployment shapes](https://outernet-foundation.github.io/placeframe/Deployment/deployment-shapes/))
- **Your data stays yours.** Camera frames are processed on your GPU, and maps and all other state live in your Postgres and your S3-compatible object store. ([security](https://outernet-foundation.github.io/placeframe/Operations/security/))
- **Apache-2.0, whole stack.** The server, the reconstruction pipeline, and every client. Fork any part of it. ([license](https://github.com/outernet-foundation/placeframe/blob/main/LICENSE))
- **Capture, map, localize.** Structure-from-motion reconstruction with compressed feature maps, run by GPU workers whose scheduling you control. ([reconstruction](https://outernet-foundation.github.io/placeframe/Concepts/reconstruction/))
- **Typed clients from one schema.** Python, TypeScript, and C# clients generated from the same OpenAPI schema the server serves, plus a full Unity SDK. ([integration](https://outernet-foundation.github.io/placeframe/Integration/))
- **Your logins or none.** OIDC against any compliant identity provider, with a Keycloak reference deployment, or anonymous mode for an air-gap LAN. ([client authentication](https://outernet-foundation.github.io/placeframe/Integration/client-auth/))
- **Observable by default.** Loki and Grafana ship with the stack, with per-service log streams and device log drain. ([monitoring](https://outernet-foundation.github.io/placeframe/Operations/monitoring/))

## What you get

| Area | What it gives you | Docs |
|---|---|---|
| Deployment | A single-host Compose stack or a Kubernetes tier, resolved from one values file | [Deployment shapes](https://outernet-foundation.github.io/placeframe/Deployment/deployment-shapes/) |
| Configuration | Every deployment values key and per-service environment variable, with type, default, and meaning | [Configuration](https://outernet-foundation.github.io/placeframe/Deployment/configuration/) |
| Client auth | OIDC resource-server operation with any compliant IdP, plus a fully anonymous mode | [Client authentication](https://outernet-foundation.github.io/placeframe/Integration/client-auth/) |
| Unity SDK | The `VisualPositioningSystem` localization lifecycle and `GeoPose` content anchoring | [Unity](https://outernet-foundation.github.io/placeframe/Integration/unity/) |
| Python client | The generated client installed from the repository, with a first-call example | [Python client](https://outernet-foundation.github.io/placeframe/Integration/python-client/) |
| TypeScript client | The generated client installed from npm, with a first-call example | [TypeScript client](https://outernet-foundation.github.io/placeframe/Integration/typescript-client/) |
| C# client | The generated client installed from NuGet, with a first-call example | [C# client](https://outernet-foundation.github.io/placeframe/Integration/csharp-client/) |
| Monitoring | The Loki and Grafana stack, per-service log streams, and device log drain | [Monitoring](https://outernet-foundation.github.io/placeframe/Operations/monitoring/) |
| Troubleshooting | Runbook recipes: database queries, object-store inspection, job audits, queueing a rerun | [Troubleshooting](https://outernet-foundation.github.io/placeframe/Operations/troubleshooting/) |
| Backup and data lifecycle | Where every kind of state lives, what deletion removes and in which order, what a backup must capture | [Backup and data lifecycle](https://outernet-foundation.github.io/placeframe/Operations/backup-and-data-lifecycle/) |
| Security | The auth model, the anonymous-mode boundaries, network isolation, and the Docker-socket trust | [Security](https://outernet-foundation.github.io/placeframe/Operations/security/) |
| Known limits | The honest envelope: scale, single-GPU orchestration, the capture app's thin options surface | [FAQ and known limitations](https://outernet-foundation.github.io/placeframe/Operations/faq-known-limitations/) |
| Architecture | The service inventory, the data paths, the lease and worker-pull model, GPU orchestration | [Architecture](https://outernet-foundation.github.io/placeframe/Concepts/architecture/) |
| Reconstruction | How a capture becomes a localization-ready map, and why the pipeline is shaped as it is | [Reconstruction](https://outernet-foundation.github.io/placeframe/Concepts/reconstruction/) |
| Migration | What changes for integrators and operators between release lines | [Migration guide](https://outernet-foundation.github.io/placeframe/migration-2.0/) |

## How it compares

The commercial visual positioning services solve the same problem and trade control away for convenience. The table runs on the categorical axes that decide that trade, not on feature counts. Every cell links its source.

| Axis | Placeframe | Immersal (Hexagon) | MultiSet AI | Niantic Spatial | Google ARCore | Apple (ARKit / visionOS) |
|---|---|---|---|---|---|---|
| Deployment model | Self-hosted on operator hardware, Compose or Kubernetes from one source ([docs](https://outernet-foundation.github.io/placeframe/Deployment/deployment-shapes/)) | Cloud service, [on-device localization](https://developers.immersal.com/docs/immersal-sdk/howdoesitwork/), or on-premise "Private Server" ([Enterprise](https://immersal.com/pricing)) | SaaS, or private cloud, VPC, on-premise, or on-device, all [Enterprise tier](https://multiset.ai/pricing) | Cloud service. [On-premises is an Enterprise feature](https://www.nianticspatial.com/en/pricing), and "on device, edge container or cloud" is [product-page marketing](https://www.nianticspatial.com/products/localize) | Cloud service only, on the [ARCore API endpoint](https://developers.google.com/ar/develop/cloud-anchors) | On-device and peer-to-peer, with [no server component](https://developer.apple.com/documentation/arkit/arworldtrackingconfiguration/iscollaborationenabled) |
| License | [Apache-2.0 across the whole stack](https://github.com/outernet-foundation/placeframe/blob/main/LICENSE) | Proprietary. The [EULA](https://immersal.com/terms-of-service) keeps map IP with Immersal | Proprietary service. Client SDKs are [source-available](https://github.com/MultiSet-AI), with the [Unity SDK proprietary](https://github.com/MultiSet-AI/multiset-unity-sdk) | Proprietary NSDK under a [revocable, non-sublicensable license](https://www.nianticspatial.com/terms-business) | Proprietary SDKs under [Google's ARCore terms](https://developers.google.com/ar/develop/geospatial) | Proprietary, bundled with [Apple's platform SDKs](https://developer.apple.com/documentation/arkit/arworldtrackingconfiguration/iscollaborationenabled) |
| Camera data | Processed on your GPU. Nothing leaves your infrastructure ([security](https://outernet-foundation.github.io/placeframe/Operations/security/)) | Cloud queries go to the [Immersal Cloud Service](https://developers.immersal.com/docs/immersal-sdk/howdoesitwork/), or fully on-device with embedded maps | Localization images are [discarded after answering](https://multiset.ai/terms-of-use), unless image storage is turned on, and then kept up to 360 days to improve the service | Camera imagery goes to the cloud, and scans [must be uploaded and processed there](https://www.nianticspatial.com/en/pricing) | Queries are matched by [Google's VPS](https://developers.google.com/ar/develop/geospatial), and Cloud Anchor visual data is [uploaded to Google servers](https://codelabs.developers.google.com/codelabs/arcore-cloud-anchors) | All on-device. Collaboration data is exchanged [peer-to-peer](https://developer.apple.com/documentation/arkit/arworldtrackingconfiguration/iscollaborationenabled), with transport managed by the app |
| Map ownership | You own captures and maps, stored in your own object storage ([data lifecycle](https://outernet-foundation.github.io/placeframe/Operations/backup-and-data-lifecycle/)) | EULA: IP in maps ("Results") [belongs to Immersal](https://immersal.com/terms-of-service), with an unlimited royalty-free right of use and distribution to the developer | Your content is yours and exportable, but the [localization maps](https://multiset.ai/terms-of-use) the service builds are MultiSet's confidential information | You own generated output, but grant Niantic a perpetual, sublicensable license [covering AI-model training](https://www.nianticspatial.com/terms-business) on uploads and output | Anchors and feature maps are hosted on [Google's endpoint](https://developers.google.com/ar/develop/cloud-anchors). Cloud Anchor TTL is 1 to 365 days, with no map export | No central map. [Shared world anchors](https://developer.apple.com/documentation/arkit/worldanchor/init%28originfromanchortransform:sharedwithnearbyparticipants:%29) do not persist after the session ends |
| Client SDKs | Python, TypeScript, and C# from one OpenAPI schema, plus a Unity SDK ([integration](https://outernet-foundation.github.io/placeframe/Integration/)) | Unity, iOS, Android, Web, REST, and many AR headsets ([compatibility](https://developers.immersal.com/docs/immersal-sdk/compatibility/)) | Unity, iOS, Android, WebXR, Quest, ROS 2, REST ([SDKs](https://multiset.ai/docs/sdks)) | Unity, Swift, Kotlin ([downloads](https://www.nianticspatial.com/docs/nsdk/downloads/)) | Android, iOS, Unity, and [Jetpack XR](https://developer.android.com/develop/xr/jetpack-xr-sdk/arcore/geospatial) | ARKit and visionOS SDKs, Apple platforms only ([ARKit](https://developer.apple.com/documentation/arkit/arworldtrackingconfiguration/iscollaborationenabled)) |
| Auth model | OIDC with any compliant IdP, or anonymous mode ([client auth](https://outernet-foundation.github.io/placeframe/Integration/client-auth/)) | [Developer token](https://developers.immersal.com/docs/rest-api/) from the Developer Portal | Client ID and secret, [scoped API keys](https://multiset.ai/docs/sdks), RBAC, SSO on request | [Scaniverse business account](https://www.nianticspatial.com/docs/nsdk/downloads/) plus vendor console credentials | [API key or keyless](https://developers.google.com/ar/develop/ios/cloud-anchors/developer-guide) OAuth authorization | None, since there is no service to authenticate to ([ARKit](https://developer.apple.com/documentation/arkit/arworldtrackingconfiguration/iscollaborationenabled)) |
| Self-host and offline | The whole stack, including an anonymous air-gap LAN shape ([docs](https://outernet-foundation.github.io/placeframe/Deployment/deployment-shapes/)) | On-premise is Enterprise-only. [On-device localization](https://developers.immersal.com/docs/immersal-sdk/howdoesitwork/) works fully offline with embedded maps | On-premise, private cloud, on-device, and air-gapped are [Enterprise options](https://multiset.ai/pricing), with no public self-host docs | Not self-hostable. On-prem and edge are [Enterprise offerings](https://www.nianticspatial.com/en/pricing) | None, the service is [cloud-only](https://developers.google.com/ar/develop/cloud-anchors) | Fully offline by design, and colocated same-room only ([ARKit](https://developer.apple.com/documentation/arkit/arworldtrackingconfiguration/iscollaborationenabled)) |
| Pricing | No license or per-query fees, and you supply the compute and storage ([license](https://github.com/outernet-foundation/placeframe/blob/main/LICENSE)) | [Free](https://immersal.com/pricing) up to 100 images per map, Pro at $99/month up to 500, Enterprise custom | 30-day full-feature [trial](https://multiset.ai/pricing), then an enterprise quote priced to coverage and usage | [Credit model](https://www.nianticspatial.com/en/pricing): free tier of 20,000 credits per month, roughly 1,500 VPS queries, Plus $20/month, Pro $50/month | [No charge documented](https://developers.googleblog.com/make-the-world-your-canvas-with-the-arcore-geospatial-api/). Current docs list [rate quotas](https://developers.google.com/ar/develop/c/geospatial/api-usage-quota) only | No charge, included with the platform SDKs ([ARKit](https://developer.apple.com/documentation/arkit/arworldtrackingconfiguration/iscollaborationenabled)) |

Azure Spatial Anchors is not a column here because Microsoft [retired it on November 21, 2024](https://learn.microsoft.com/en-us/lifecycle/products/azure-spatial-anchors). A cloud-only anchor service switched off with about a year of notice is itself a data point on these axes.

Placeframe trades turnkey breadth for a structural guarantee: query images, maps, and the localization pipeline all stay on hardware you control, under a license you can fork end to end. The commercial platforms above ship more features and larger prebuilt coverage, and none of them can promise that the service you build on exists under the same terms in five years.

## The API console

Every deployment serves an interactive console for its own API. The root of your public URL redirects to it, and Scalar renders the same OpenAPI schema the typed clients are generated from, so you can read every endpoint, parameter, and error, and send test requests from the page. On a deployment with logins enabled, authorize with the console's `oauth2` scheme to send authenticated requests. The [integration index](https://outernet-foundation.github.io/placeframe/Integration/) holds the per-language entry points.

## Clients

Typed clients, generated from the server's OpenAPI schema. Clients and servers ship as matched sets: pin exact versions, and re-pin the whole set when you upgrade a server.

| Language | Package | Source | Install |
|---|---|---|---|
| TypeScript | `@placeframe/api-client` | [npm](https://www.npmjs.com/package/@placeframe/api-client) | `npm install @placeframe/api-client` |
| C# (.NET) | `PlaceframeApiClient` | [NuGet](https://www.nuget.org/packages/PlaceframeApiClient) | `dotnet add package PlaceframeApiClient` |
| Python | `placeframe-api-client` | [repo subdirectory](https://github.com/outernet-foundation/placeframe/tree/dev/packages/generated/python/api-client) | `uv pip install "placeframe-api-client @ git+https://github.com/outernet-foundation/placeframe.git#subdirectory=packages/generated/python/api-client"` |

The Python client is not published to a registry, so it installs from the repository. Pin a git revision in real use, so the client you compile against matches the server you deploy. Each client has a docs page with a tested first-call example: [Python](https://outernet-foundation.github.io/placeframe/Integration/python-client/), [TypeScript](https://outernet-foundation.github.io/placeframe/Integration/typescript-client/), [C#](https://outernet-foundation.github.io/placeframe/Integration/csharp-client/).

## Unity packages

Placeframe ships a Unity SDK through npm scoped registries. Add the `org.outernet` and `org.nuget` scoped registries to your project's package manifest as the [Unity guide](https://outernet-foundation.github.io/placeframe/Integration/unity/) shows, then install packages by name.

First-class platform support today is Android Mobile, through AR Foundation, and Magic Leap 2, with Android XR planned:

| Package | npm | Purpose |
|---|---|---|
| `org.outernet.placeframe.arfoundation` | [npm](https://www.npmjs.com/package/org.outernet.placeframe.arfoundation) | Android Mobile camera provider |
| `org.outernet.placeframe.magicleap` | [npm](https://www.npmjs.com/package/org.outernet.placeframe.magicleap) | Magic Leap 2 camera provider |

Build support for custom platforms on the core package, which the platform packages pull in transitively:

| Package | npm | Purpose |
|---|---|---|
| `org.outernet.placeframe` | [npm](https://www.npmjs.com/package/org.outernet.placeframe) | `VisualPositioningSystem`, `GeoPose`, and the `ICameraProvider` contract |

Utility packages, used by the capture tool and useful in their own right:

| Package | npm | Purpose |
|---|---|---|
| `org.outernet.placeframe.apiclient` | [npm](https://www.npmjs.com/package/org.outernet.placeframe.apiclient) | The generated C# API client |
| `org.outernet.placeframe.auth` | [npm](https://www.npmjs.com/package/org.outernet.placeframe.auth) | JWT and anonymous auth handlers for Unity |
| `org.outernet.logging` | [npm](https://www.npmjs.com/package/org.outernet.logging) | Structured Serilog logging with a Grafana Loki drain |

## Capture tool

The [Placeframe Capture Tool](https://github.com/outernet-foundation/placeframe-capture-tool) is a complete Android application built on the Unity SDK: it captures scan data, creates maps, and localizes against them, from a phone or from the ZED box capture appliance. It is maintained by The Outernet Foundation and doubles as the reference Unity integration.

## Acknowledgements

Built by [The Outernet Foundation](https://outernetfoundation.org), and made possible by a generous donation from The Robert Halper Foundation.

Inspired by (and heavily borrowing from) the extremely useful [Hierarchical-Localization](https://github.com/cvg/Hierarchical-Localization) repo.

## License

[Apache-2.0](https://github.com/outernet-foundation/placeframe/blob/main/LICENSE)
