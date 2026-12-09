# Use the TypeScript client

Install the generated TypeScript client from npm, point it at a running backend, and read your first response. This page carries one verified first-success example. For the rest of the surface, browse the API console at your server's public URL.

## Before you begin

- A running Placeframe backend and its public URL. The [getting started](../Deployment/getting-started.md) guide brings one up.
- The auth shape of that backend, from [client authentication](client-auth.md). The example below needs no token, because it calls the unauthenticated discovery endpoint.

## Install

```bash
npm install @placeframe/api-client
```

The package ships TypeScript source and compiles with its own `tsc` build step. It calls the platform's global `fetch`, so it runs in the browser and in Node without a polyfill.

## Make the first call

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

A deployment with logins enabled prints `auth_mode: keycloak`, and the same `serverInfo` object then carries `tokenUrl` and `audience` for the token flow in [client authentication](client-auth.md). To call an authenticated endpoint, put the header in the configuration once and every request carries it:

```typescript
const configuration = new Configuration({
  basePath: "https://your-placeframe-host",
  headers: { Authorization: `Bearer ${accessToken}` },
});
```

## Limits

The client is generated code, and it shows. Property names are camelCase on your side of the wire (`authMode`, `tokenUrl`) while the wire itself is snake_case, and the client converts in both directions, so send and read through the model objects rather than hand-writing raw JSON keys. When the API's routes change, the repo regenerates the client with `uv run generate-clients` and a regeneration becomes a new published package version, so pin the package version to match your server and re-pin when you upgrade.

The client does not run the token flow. Obtain the access token yourself and attach the header, as shown.

For every endpoint, parameter, and error, browse the API console at your server's public URL. It renders the same OpenAPI schema this client was generated from, so everything you see there has a generated counterpart here.

## See also

- [Client authentication](client-auth.md): the token flow that feeds this client's header.
- [The Python client](python-client.md) and [the C# client](csharp-client.md): the same surface for other languages.
- [The Unity SDK](unity.md): the full localization client, for XR applications.
