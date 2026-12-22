# Typed clients

The Python, TypeScript, and C# clients are generated from the server's OpenAPI schema. Each section installs one client, makes a verified first call against a running backend, and attaches the bearer token that [client authentication](client-auth.md) obtains. For the rest of the surface, see [the full API surface](index.md#the-full-api-surface).

## Python

The generated Python client is not published to PyPI. Install it from the repository:

```bash
uv pip install "placeframe-api-client @ git+https://github.com/outernet-foundation/placeframe.git#subdirectory=packages/generated/python/api-client"
```

In a `pyproject.toml` that resolves through uv, declare it as a git source, the same pattern the capture tool uses for the other Placeframe Python packages:

```toml
placeframe-api-client = { git = "https://github.com/outernet-foundation/placeframe.git", subdirectory = "packages/generated/python/api-client" }
```

Pin a git revision in real use, with `rev = "<commit>"`, so the client you compile against matches the server you deploy, and re-pin when you upgrade the server. The distribution name is `placeframe-api-client` and the import name is `placeframe_api_client`.

The client is async throughout. Construct a `Configuration` with the server's URL, open an `ApiClient` context, and call through the `DefaultApi`:

```python
import asyncio

import placeframe_api_client


async def main() -> None:
    configuration = placeframe_api_client.Configuration(
        host="https://your-placeframe-host"
    )
    async with placeframe_api_client.ApiClient(configuration) as api_client:
        api = placeframe_api_client.DefaultApi(api_client)
        server_info = await api.get_server_info()
        print(f"auth_mode: {server_info.auth_mode}")


asyncio.run(main())
```

What you should see, against the sample's anonymous deployment:

```text
auth_mode: disabled
```

To call an authenticated endpoint, open the `ApiClient` with the header pair instead:

```python
api_client = placeframe_api_client.ApiClient(
    configuration,
    header_name="Authorization",
    header_value=f"Bearer {access_token}",
)
```

## TypeScript

```bash
npm install @placeframe/api-client
```

The package's runtime requirements are documented on its [npm page](https://www.npmjs.com/package/@placeframe/api-client).

Construct a `Configuration` with the server's URL and call through the `DefaultApi`:

```typescript
import { Configuration, DefaultApi } from "@placeframe/api-client";

async function main(): Promise<void> {
  const configuration = new Configuration({
    basePath: "https://your-placeframe-host",
  });
  const api = new DefaultApi(configuration);
  const serverInfo = await api.getServerInfo();
  console.log(`auth_mode: ${serverInfo.authMode}`);
}

main();
```

What you should see, against the sample's anonymous deployment:

```text
auth_mode: disabled
```

Property names are camelCase on your side of the wire (`authMode`, `tokenUrl`) while the wire itself is snake_case, and the client converts in both directions, so send and read through the model objects rather than hand-writing raw JSON keys.

To call an authenticated endpoint, put the header in the configuration once and every request carries it:

```typescript
const configuration = new Configuration({
  basePath: "https://your-placeframe-host",
  headers: { Authorization: `Bearer ${accessToken}` },
});
```

## C#

```bash
dotnet add package PlaceframeApiClient
```

The library targets .NET Standard 2.1. The generator's namespaces and naming conventions are documented in the [package README on NuGet](https://www.nuget.org/packages/PlaceframeApiClient).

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
