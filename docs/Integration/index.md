# Integration

Everything for the developer wiring a client application to a running Placeframe backend. Start with [client authentication](client-auth.md): every later call depends on knowing how the server authenticates. From there, drive the [Unity SDK](unity.md) if you are building in Unity, or pick a typed client package for Python, TypeScript, or C#.

## Getting requests accepted

- [Client authentication](client-auth.md): discover the server's auth shape with `GET /server-info`, run the OIDC password flow or the anonymous handler, and attach bearer tokens in any client.

## Unity

- [Unity SDK](unity.md): add the scoped registries and packages, drive the `VisualPositioningSystem` lifecycle from initialization to live localization, and anchor content with `GeoPose`.

## Typed clients

- [Python client](python-client.md): install the generated client from the repository and read your first response.
- [TypeScript client](typescript-client.md): install the generated client from npm and read your first response.
- [C# client](csharp-client.md): install the generated client from NuGet and read your first response.

## The full API surface

The typed clients are generated from the server's OpenAPI schema. For every endpoint, parameter, and error, browse the API console at your server's public URL: the root of the deployment redirects there, and Scalar renders the same schema the clients were generated from. The client pages link back here for the rest of the surface after their one first-success example.
