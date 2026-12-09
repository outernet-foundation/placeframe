# Placeframe

Placeframe is a self-hosted visual positioning system: capture a place once, then localize any camera-equipped device against that map, on infrastructure you control.

Shared reference frames are what multi-device AR runs on, and getting one usually means a hosted positioning service where your camera imagery and your maps live in a vendor's cloud, under terms that can change. Placeframe is for teams who need that capability on their own infrastructure: industrial sites, research labs, cultural venues, anyone who cannot hand camera feeds to a third party. Placeframe is a project of [The Outernet Foundation](https://outernetfoundation.org).

[![Integrate](https://github.com/outernet-foundation/placeframe/actions/workflows/integrate.yml/badge.svg)](https://github.com/outernet-foundation/placeframe/actions/workflows/integrate.yml)
[![Release](https://img.shields.io/github/v/release/outernet-foundation/placeframe?include_prereleases)](https://github.com/outernet-foundation/placeframe/releases)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](https://github.com/outernet-foundation/placeframe/blob/main/LICENSE)

**Status:** in active development. The current architecture ships as prereleases, ahead of the stable line that carries the earlier server stack. Moving between the two is covered by the [migration guide](https://outernet-foundation.github.io/placeframe/migration-2.0/). The tested envelope is room and building scale, and [known limitations](https://outernet-foundation.github.io/placeframe/Operations/faq-known-limitations/) lists the rest.

## Quick start

From one GPU host to a verified deployment. The [getting started](https://outernet-foundation.github.io/placeframe/Deployment/getting-started/) guide walks every step, from prerequisites to teardown, and continues into per-user logins with the bundled [Keycloak](https://www.keycloak.org/), bundle selection, and troubleshooting for the first deployment.

## Features

- **Self-hosted, start to finish.** One Docker host or a Kubernetes cluster, resolved from a single values file, with no vendor cloud anywhere in the loop. ([deployment shapes](https://outernet-foundation.github.io/placeframe/Deployment/deployment-shapes/))
- **Your data stays yours.** Camera frames are processed on your GPU, and maps and all other state live in your Postgres and your S3-compatible object store. ([security](https://outernet-foundation.github.io/placeframe/Operations/security/))
- **Apache-2.0, whole stack.** The server, the reconstruction pipeline, and every client. Fork any part of it. ([license](https://github.com/outernet-foundation/placeframe/blob/main/LICENSE))
- **Capture, map, localize.** Structure-from-motion reconstruction with compressed feature maps, run by GPU workers whose scheduling you control. ([reconstruction](https://outernet-foundation.github.io/placeframe/Concepts/reconstruction/))
- **Typed clients from one schema.** Python, TypeScript, and C# clients generated from the same OpenAPI schema the server serves, plus a full Unity SDK. ([integration](https://outernet-foundation.github.io/placeframe/Integration/))
- **Your logins or none.** OIDC against any compliant identity provider, with a Keycloak reference deployment, or anonymous mode for an air-gap LAN. ([client authentication](https://outernet-foundation.github.io/placeframe/Integration/client-auth/))
- **Observable by default.** Loki and Grafana ship with the stack, with per-service log streams and device log drain. ([monitoring](https://outernet-foundation.github.io/placeframe/Operations/monitoring/))

## How it compares

The commercial visual positioning services solve the same problem and trade control away for convenience.

| Axis | Placeframe | Immersal (Hexagon) | MultiSet AI | Niantic Spatial | Google ARCore | Apple (ARKit / visionOS) |
|---|---|---|---|---|---|---|
| Deployment model | Self-hosted on operator hardware, Compose or Kubernetes from one source ([docs](https://outernet-foundation.github.io/placeframe/Deployment/deployment-shapes/)) | Cloud service, [on-device localization](https://developers.immersal.com/docs/immersal-sdk/howdoesitwork/), or on-premise "Private Server" ([Enterprise](https://immersal.com/pricing)) | SaaS, or private cloud, VPC, on-premise, or on-device, all [Enterprise tier](https://multiset.ai/pricing) | Cloud service. [On-premises is an Enterprise feature](https://www.nianticspatial.com/en/pricing), and "on device, edge container or cloud" is [product-page marketing](https://www.nianticspatial.com/products/localize) | Cloud service only, on the [ARCore API endpoint](https://developers.google.com/ar/develop/cloud-anchors) | On-device and peer-to-peer, with [no server component](https://developer.apple.com/documentation/arkit/arworldtrackingconfiguration/iscollaborationenabled) |
| License | [Apache-2.0 across the whole stack](https://github.com/outernet-foundation/placeframe/blob/main/LICENSE) | Proprietary. The [EULA](https://immersal.com/terms-of-service) keeps map IP with Immersal | Proprietary service. Client SDKs are [source-available](https://github.com/MultiSet-AI), with the [Unity SDK proprietary](https://github.com/MultiSet-AI/multiset-unity-sdk) | Proprietary NSDK under a [revocable, non-sublicensable license](https://www.nianticspatial.com/terms-business) | Proprietary SDKs under [Google's ARCore terms](https://developers.google.com/ar/develop/geospatial) | Proprietary, bundled with [Apple's platform SDKs](https://developer.apple.com/documentation/arkit/arworldtrackingconfiguration/iscollaborationenabled) |
| Camera data | Processed on your GPU. Nothing leaves your infrastructure ([security](https://outernet-foundation.github.io/placeframe/Operations/security/)) | Cloud queries go to the [Immersal Cloud Service](https://developers.immersal.com/docs/immersal-sdk/howdoesitwork/), or fully on-device with embedded maps | Localization images are [discarded after answering](https://multiset.ai/terms-of-use), unless image storage is turned on, and then kept up to 360 days to improve the service | Camera imagery goes to the cloud, and scans [must be uploaded and processed there](https://www.nianticspatial.com/en/pricing) | Queries are matched by [Google's VPS](https://developers.google.com/ar/develop/geospatial), and Cloud Anchor visual data is [uploaded to Google servers](https://codelabs.developers.google.com/codelabs/arcore-cloud-anchors) | All on-device. Collaboration data is exchanged [peer-to-peer](https://developer.apple.com/documentation/arkit/arworldtrackingconfiguration/iscollaborationenabled), with transport managed by the app |
| Map ownership | You own captures and maps, stored in your own object storage ([data lifecycle](https://outernet-foundation.github.io/placeframe/Operations/backup-and-data-lifecycle/)) | EULA: IP in maps ("Results") [belongs to Immersal](https://immersal.com/terms-of-service), with an unlimited royalty-free right of use and distribution to the developer | Your content is yours and exportable, but the [localization maps](https://multiset.ai/terms-of-use) the service builds are MultiSet's confidential information | You own generated output, but grant Niantic a perpetual, sublicensable license [covering AI-model training](https://www.nianticspatial.com/terms-business) on uploads and output | Anchors and feature maps are hosted on [Google's endpoint](https://developers.google.com/ar/develop/cloud-anchors). Cloud Anchor TTL is 1 to 365 days, with no map export | No central map. [Shared world anchors](https://developer.apple.com/documentation/arkit/worldanchor/init%28originfromanchortransform:sharedwithnearbyparticipants:%29) do not persist after the session ends |
| Pricing | No license or per-query fees, and you supply the compute and storage ([license](https://github.com/outernet-foundation/placeframe/blob/main/LICENSE)) | [Free](https://immersal.com/pricing) up to 100 images per map, Pro at $99/month up to 500, Enterprise custom | 30-day full-feature [trial](https://multiset.ai/pricing), then an enterprise quote priced to coverage and usage | [Credit model](https://www.nianticspatial.com/en/pricing): free tier of 20,000 credits per month, roughly 1,500 VPS queries, Plus $20/month, Pro $50/month | [No charge documented](https://developers.googleblog.com/make-the-world-your-canvas-with-the-arcore-geospatial-api/). Current docs list [rate quotas](https://developers.google.com/ar/develop/c/geospatial/api-usage-quota) only | No charge, included with the platform SDKs ([ARKit](https://developer.apple.com/documentation/arkit/arworldtrackingconfiguration/iscollaborationenabled)) |

Azure Spatial Anchors is not a column here because Microsoft [retired it on November 21, 2024](https://learn.microsoft.com/en-us/lifecycle/products/azure-spatial-anchors). A cloud-only anchor service switched off with about a year of notice is itself a data point on these axes.

Placeframe trades turnkey breadth for a structural guarantee: query images, maps, and the localization pipeline all stay on hardware you control, under a license you can fork end to end. The commercial platforms above ship more features and larger prebuilt coverage, and none of them can promise that the service you build on exists under the same terms in five years.

## The API console

Every deployment serves an interactive console for its own API at the root of its public URL, described in [the full API surface](https://outernet-foundation.github.io/placeframe/Integration/#the-full-api-surface).

## Clients

Python, TypeScript, and C# clients, generated from the same OpenAPI schema the server serves. Clients and servers ship as matched sets: pin exact versions, and re-pin the whole set when you upgrade a server. Install commands and a tested first-call example for each language are on the [typed clients](https://outernet-foundation.github.io/placeframe/Integration/typed-clients/) page.

## Unity packages

Placeframe ships a Unity SDK through npm scoped registries, added to a project as the [Unity guide](https://outernet-foundation.github.io/placeframe/Integration/unity/) shows.

## Capture tool

The [Placeframe Capture Tool](https://github.com/outernet-foundation/placeframe-capture-tool) is a ready-made Android capture app built on the Unity SDK.

## Acknowledgements

Built by [The Outernet Foundation](https://outernetfoundation.org), and made possible by a generous donation from The Robert Halper Foundation.

Inspired by (and heavily borrowing from) the extremely useful [Hierarchical-Localization](https://github.com/cvg/Hierarchical-Localization) repo.

## License

[Apache-2.0](https://github.com/outernet-foundation/placeframe/blob/main/LICENSE)
