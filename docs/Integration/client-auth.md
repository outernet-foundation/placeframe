# Client authentication

A Placeframe server runs in one of two auth shapes, and the client does not get to choose. You ask the server which shape it runs, then either exchange a username and password for a bearer token or send nothing at all. This page covers both flows from the client side, including how the Unity auth package automates them and how each typed client attaches the token.

## Discover the auth shape with GET /server-info

Every integration starts with one unauthenticated call. `GET /server-info` reports the auth mode and, when logins are enabled, the OIDC endpoints a client needs:

```bash
curl https://<your-server>/server-info
```

An anonymous deployment answers:

```json
{"auth_mode":"disabled","issuer_url":null,"auth_url":null,"token_url":null,"audience":null}
```

A deployment with the auth bundle answers with the public OIDC parameters. [Getting started](../Deployment/getting-started.md#turn-on-logins) walks through turning logins on.

The response fields:

| Field | Meaning |
|---|---|
| `auth_mode` | `"keycloak"` when the server verifies OIDC bearer tokens, `"disabled"` in anonymous mode |
| `issuer_url` | The OIDC issuer behind the server |
| `auth_url` | The OIDC authorization endpoint, for browser-based code flows |
| `token_url` | The token endpoint, where the password grant is posted |
| `audience` | The OAuth client id, sent as `client_id` in token requests |

Branch on the reported `auth_mode`, never on a local toggle. The server is the source of truth: nothing about the realm, the client id, or the endpoints is hardcoded in any Placeframe client, and a swapped identity provider is absorbed by the same discovery call. The endpoint never requires a token, and it reports only public URLs, so it is safe to call before any login UI appears.

A backend that is unreachable or not a Placeframe server fails right here, at the connect step, instead of surfacing later as an unexplained 401 on the first API call.

## Keycloak mode: the resource-owner password grant

Placeframe's Unity clients use the OAuth 2.0 Resource Owner Password Credentials flow: the user types a username and password into the client, and the client exchanges them at the token endpoint from `/server-info`. One form-encoded POST:

```bash
curl -X POST <token_url> \
  --data-urlencode "grant_type=password" \
  --data-urlencode "client_id=<audience>" \
  --data-urlencode "username=<username>" \
  --data-urlencode "password=<password>" \
  --data-urlencode "scope=openid"
```

The token response carries:

| Field | Meaning |
|---|---|
| `access_token` | The bearer token to send on every API request |
| `expires_in` | Seconds until the access token expires |
| `refresh_token` | The token used to obtain the next access token |
| `refresh_expires_in` | Seconds until the refresh token expires |
| `token_type` | `Bearer` |

Failed logins answer the same endpoint with `error` and `error_description` fields and an HTTP error status. Send the access token as `Authorization: Bearer <access_token>` on every API request.

### Refreshing

When the access token expires, post `grant_type=refresh_token` with `client_id` and the current `refresh_token` to the same endpoint. Keycloak rotates the refresh token on every refresh, so replace the whole stored response, not just the access token. When the refresh token itself is expired or refused, fall back to a full login again.

The Unity auth package automates this entire flow in `TokenServerHttpHandler`. It performs the login, injects the bearer header on every request, refreshes inside `SendAsync`, and falls back to a full re-login when a refresh fails. Its `Login(authTokenUrl, clientId, username, password)` method takes the `token_url` and `audience` reported by `/server-info`.

Two facts worth knowing before you ship this flow. Resource Owner Password Credentials is deprecated in OAuth 2.1, and Placeframe ships it anyway: XR users typing credentials into a Unity-rendered form is the lowest-friction path, and a browser-redirect code flow is awkward on headsets. A browser-based client can instead run an authorization-code flow against the reported `auth_url`, which is exactly what the API console at the server's public URL does.

## Anonymous mode: no credentials

When `/server-info` reports `"disabled"`, the server accepts API requests with no token and no credentials. There is nothing to configure client-side.

See [deployment shapes](../Deployment/deployment-shapes.md) for the shared anonymous identity behind this mode, when it is acceptable, and what the alternatives cost.

The Unity auth package provides `AnonymousIdentityHttpHandler`, which sends an `X-Anonymous-Identity` header carrying the device's unique identifier. The server discards the header, so it changes nothing on the wire. The handler exists to give Unity code one uniform authorized-handler shape in both modes.

## Attaching tokens in the typed clients

The generated Python, TypeScript, and C# clients do not run the token flow themselves. Obtain the token as shown above, then attach it where each client sends requests. [Typed clients](typed-clients.md) carries the snippet for each language. In Unity, hand the auth package's handler to `VisualPositioningSystem.Initialize` as [the Unity SDK](unity.md) shows.

## See also

- [The Unity SDK](unity.md): the auth handlers in their natural home, wired into the localization facade.
- [Getting started](../Deployment/getting-started.md): enabling logins on a deployment and seeding the first test users.
- [Deployment shapes](../Deployment/deployment-shapes.md): which auth shapes exist, and why cleartext-with-logins is refused at boot rather than exposed to clients.
- [Security](../Operations/security.md): the operator-side view of the same boundary.
