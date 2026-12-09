# Use the C# client

Install the generated C# client from NuGet, point it at a running backend, and read your first response. This page carries one verified first-success example. For the rest of the surface, browse the API console at your server's public URL.

## Before you begin

- A running Placeframe backend and its public URL. The [getting started](../Deployment/getting-started.md) guide brings one up.
- The auth shape of that backend, from [client authentication](client-auth.md). The example below needs no token, because it calls the unauthenticated discovery endpoint.

## Install

```bash
dotnet add package PlaceframeApiClient
```

The library targets .NET Standard 2.1. Building inside Unity instead? The same generated client ships as the `org.outernet.placeframe.apiclient` package, pulled in transitively by the Unity SDK. See [the Unity SDK](unity.md).

## Make the first call

Construct the `DefaultApi` with the server's URL and await the call:

```csharp
using PlaceframeApiClient.Api;

var api = new DefaultApi("https://your-placeframe-host");
var serverInfo = await api.GetServerInfoAsync();
Console.WriteLine($"auth_mode: {serverInfo.AuthMode}");
```

What you should see, against the sample's anonymous deployment:

```text
auth_mode: Disabled
```

The printed value is the enum member name. The wire value is `"disabled"`, and `ServerInfo.AuthMode` is the `AuthModeEnum` with members `Keycloak` and `Disabled`, so compare against the enum rather than strings. A deployment with logins enabled reports `Keycloak`, and the same `serverInfo` object then carries `TokenUrl` and `Audience` for the token flow in [client authentication](client-auth.md).

To call an authenticated endpoint, construct the `DefaultApi` with your own `HttpClient` and set the header on it, or add the header to `Configuration.DefaultHeaders`:

```csharp
var httpClient = new HttpClient();
httpClient.DefaultRequestHeaders.Authorization =
    new System.Net.Http.Headers.AuthenticationHeaderValue("Bearer", accessToken);
var api = new DefaultApi(httpClient, "https://your-placeframe-host");
```

## Limits

The client is generated code, and it shows. The namespaces are `PlaceframeApiClient.Api`, `PlaceframeApiClient.Client`, and `PlaceframeApiClient.Model`, and names follow the generator's C# conventions (`GetServerInfoAsync`, `ServerInfo.AuthMode`). When the API's routes change, the repo regenerates the client with `uv run generate-clients` and a regeneration becomes a new published package version, so pin the package version to match your server and re-pin when you upgrade.

The client does not run the token flow. Obtain the access token yourself and attach the header, as shown.

For every endpoint, parameter, and error, browse the API console at your server's public URL. It renders the same OpenAPI schema this client was generated from, so everything you see there has a generated counterpart here.

## See also

- [Client authentication](client-auth.md): the token flow that feeds this client's header.
- [The Unity SDK](unity.md): the full localization client, built on this package.
- [The Python client](python-client.md) and [the TypeScript client](typescript-client.md): the same surface for other languages.
