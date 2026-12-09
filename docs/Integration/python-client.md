# Use the Python client

Install the generated Python client, point it at a running backend, and read your first response. This page carries one verified first-success example. For the rest of the surface, browse the API console at your server's public URL.

## Before you begin

- A running Placeframe backend and its public URL. The [getting started](../Deployment/getting-started.md) guide brings one up.
- The auth shape of that backend, from [client authentication](client-auth.md). The example below needs no token, because it calls the unauthenticated discovery endpoint.

## Install

The generated Python client is not published to PyPI. Install it from the repository:

```bash
uv pip install "placeframe-api-client @ git+https://github.com/outernet-foundation/placeframe.git#subdirectory=packages/generated/python/api-client"
```

In a `pyproject.toml` that resolves through uv, declare it as a git source, the same pattern the capture tool uses for the other Placeframe Python packages:

```toml
placeframe-api-client = { git = "https://github.com/outernet-foundation/placeframe.git", subdirectory = "packages/generated/python/api-client" }
```

Pin a git revision in real use, with `rev = "<commit>"`, so the client you compile against matches the server you deploy, and re-pin when you upgrade the server. The distribution name is `placeframe-api-client` and the import name is `placeframe_api_client`.

## Make the first call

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

A deployment with logins enabled prints `auth_mode: keycloak`, and the same `server_info` object then carries `token_url` and `audience` for the token flow in [client authentication](client-auth.md). To call an authenticated endpoint, open the `ApiClient` with the header pair instead:

```python
api_client = placeframe_api_client.ApiClient(
    configuration,
    header_name="Authorization",
    header_value=f"Bearer {access_token}",
)
```

## Limits

The client is generated code, and it shows. Names and field spellings mirror the backend's OpenAPI schema rather than Python convention: the method is `get_server_info`, the model is `ServerInfo`, the field is `auth_mode`. When the API's routes change, the repo regenerates the client with `uv run generate-clients` and a regeneration becomes the new installable revision, so pin and re-pin as described above.

The client does not run the token flow. Obtain the access token yourself and attach the header, as shown.

For every endpoint, parameter, and error, browse the API console at your server's public URL. It renders the same OpenAPI schema this client was generated from, so everything you see there has a generated counterpart here.

## See also

- [Client authentication](client-auth.md): the token flow that feeds this client's header.
- [The TypeScript client](typescript-client.md) and [the C# client](csharp-client.md): the same surface for other languages.
- [The Unity SDK](unity.md): the full localization client, for XR applications.
