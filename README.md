# Placeframe

Placeframe is a self-hosted visual positioning system: capture a place once, then localize any camera-equipped device against that map, on infrastructure you control.

Shared reference frames are what multi-device AR runs on, and getting one usually means a hosted positioning service where your camera imagery and your maps live in a vendor's cloud, under terms that can change. Placeframe is for teams who need that capability on their own infrastructure: industrial sites, research labs, cultural venues, anyone who cannot hand camera feeds to a third party. Placeframe is a project of [The Outernet Foundation](https://outernetfoundation.org).

[![Integrate](https://github.com/outernet-foundation/placeframe/actions/workflows/integrate.yml/badge.svg)](https://github.com/outernet-foundation/placeframe/actions/workflows/integrate.yml)
[![Release](https://img.shields.io/github/v/release/outernet-foundation/placeframe?include_prereleases)](https://github.com/outernet-foundation/placeframe/releases)
[![License](https://img.shields.io/badge/license-Apache--2.0-blue)](https://github.com/outernet-foundation/placeframe/blob/main/LICENSE)

**Status:** in active development. The current architecture ships as prereleases, ahead of the stable line that carries the earlier server stack. Moving between the two is covered by the [migration guide](https://outernet-foundation.github.io/placeframe-docs/migration-2.0/). The tested envelope is room and building scale, and [known limitations](https://outernet-foundation.github.io/placeframe-docs/Operations/faq-known-limitations/) lists the rest.

## Run it

This is the typed-client first call against a running Placeframe deployment, captured for real. Install the generated Python client:

```bash
uv pip install "placeframe-api-client @ git+https://github.com/outernet-foundation/placeframe.git#subdirectory=packages/generated/python/api-client"
```

Save this as `server_info.py`:

```python
import asyncio
import os

import placeframe_api_client


async def main() -> None:
    configuration = placeframe_api_client.Configuration(
        host=os.environ.get("PLACEFRAME_HOST", "https://your-placeframe-host")
    )
    async with placeframe_api_client.ApiClient(configuration) as api_client:
        api = placeframe_api_client.DefaultApi(api_client)
        server_info = await api.get_server_info()
        print(f"auth_mode: {server_info.auth_mode}")


if __name__ == "__main__":
    asyncio.run(main())
```

Point it at your server and run it:

```console
$ PLACEFRAME_HOST=http://localhost:8000 python server_info.py
auth_mode: disabled
```

The output above is a captured transcript, not an illustration. Getting a deployment worth pointing at — GPU reconstruction included — is the [getting started](https://outernet-foundation.github.io/placeframe-docs/Deployment/getting-started/) guide, and the whole pipeline over plain curl is the [test drive](https://outernet-foundation.github.io/placeframe-docs/TestDrive/). Depth defers there; the demonstration stays here.

## Features

- **Self-hosted, start to finish.** One Docker host or a Kubernetes cluster, no vendor cloud in the loop. ([deployment shapes](https://outernet-foundation.github.io/placeframe-docs/Deployment/deployment-shapes/))
- **Your data stays yours.** Frames process on your GPU; maps and state live in your Postgres and S3-compatible object store. ([security](https://outernet-foundation.github.io/placeframe-docs/Operations/security/))
- **Apache-2.0, whole stack.** Server, reconstruction pipeline, and every client. ([license](https://github.com/outernet-foundation/placeframe/blob/main/LICENSE))
- **Capture, map, localize.** Structure-from-motion reconstruction with compressed feature maps, on GPU workers you schedule. ([reconstruction](https://outernet-foundation.github.io/placeframe-docs/Concepts/reconstruction/))
- **Typed clients from one schema.** Python, TypeScript, and C# clients generated from one OpenAPI schema, plus a full Unity SDK. ([integration](https://outernet-foundation.github.io/placeframe-docs/Integration/))
- **Your logins or none.** OIDC against any compliant identity provider, a Keycloak reference deployment, or anonymous mode for an air-gap LAN. ([client authentication](https://outernet-foundation.github.io/placeframe-docs/Integration/client-auth/))
- **Observable by default.** Loki and Grafana ship with the stack, with per-service log streams and device log drain. ([monitoring](https://outernet-foundation.github.io/placeframe-docs/Operations/monitoring/))

## How it compares

The commercial visual positioning services solve the same problem and trade control away for convenience. Three axes decide most evaluations:

| Axis | Placeframe | Hosted visual positioning services |
|---|---|---|
| License | [Apache-2.0](https://github.com/outernet-foundation/placeframe/blob/main/LICENSE) across the whole stack; fork any part | Proprietary SDKs under terms that can change |
| Data location | Camera frames and maps stay on your infrastructure, processed on your GPU | Imagery uploaded to the vendor's cloud and processed there |
| Pricing model | No license or per-query fees; you supply the compute and storage | Subscriptions, per-query credits, or enterprise quotes |

Placeframe loses the convenience axis: hosted services ship prebuilt coverage and zero ops, while Placeframe asks you to run the GPUs. The full dated grid — every cell sourced to where the fact lives, losing cases included — is on the [comparison page](https://outernet-foundation.github.io/placeframe-docs/Comparison/).

## The SDK payoff

The same call in Unity, through the npm-distributed SDK:

```csharp
var host = System.Environment.GetEnvironmentVariable("PLACEFRAME_HOST") ?? "https://your-placeframe-host";
var api = new DefaultApi(host);
var serverInfo = await api.GetServerInfoAsync();
System.Console.WriteLine($"auth_mode: {serverInfo.AuthMode}");
```

The [Unity guide](https://outernet-foundation.github.io/placeframe-docs/Integration/unity/) covers installing the packages through the npm scoped registries and the rest of the SDK.

## Pointers

- **Docs:** [deploy](https://outernet-foundation.github.io/placeframe-docs/Deployment/), [test drive](https://outernet-foundation.github.io/placeframe-docs/TestDrive/), [capture](https://outernet-foundation.github.io/placeframe-docs/Capture/), [integrate](https://outernet-foundation.github.io/placeframe-docs/Integration/).
- Every deployment serves an interactive console for its own API at the root of its public URL ([the full API surface](https://outernet-foundation.github.io/placeframe-docs/Integration/#the-full-api-surface)).
- The first-party capture app is the [Placeframe Capture Tool](https://github.com/outernet-foundation/placeframe-capture-tool).
- [Contributing](https://github.com/outernet-foundation/.github/blob/main/CONTRIBUTING.md) · [security policy](https://github.com/outernet-foundation/placeframe/blob/main/SECURITY.md)

## Acknowledgements

Built by [The Outernet Foundation](https://outernetfoundation.org), and made possible by a generous donation from The Robert Halper Foundation.

Inspired by (and heavily borrowing from) the extremely useful [Hierarchical-Localization](https://github.com/cvg/Hierarchical-Localization) repo.

## License

[Apache-2.0](https://github.com/outernet-foundation/placeframe/blob/main/LICENSE)
