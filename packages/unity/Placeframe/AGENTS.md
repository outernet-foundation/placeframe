# packages/unity/Placeframe/

## What this is

The Unity-side relocalization client: a static facade (`VisualPositioningSystem`) that streams camera frames to `POST /localize` and publishes an ECEF-to-Unity-world transform. The deliverables are the UPM packages under `Assets/Package/`; this host project is their editor harness.

## Shape

- **The `OrientationEnum` a camera provider reports is a wire contract.** The localizer canonicalizes each query image by the reported value (`canonicalize_image(image_buffer, camera.orientation)` in `images/localizer/src/localize.py`), so a provider must report the EXIF orientation tag matching the rotation of the JPEG bytes it emits (ARFoundation `LEFTTOP`/EXIF 5, MagicLeap `BOTTOMLEFT`).

### Authentication

- **The auth package compiles against UniTask and a `Newtonsoft.Json` assembly; `package.json` declares only UniTask.** Newtonsoft arrives via the consumer's project (NuGetForUnity or `com.unity.nuget.newtonsoft-json`), the same way the generated client gets it.
- **These handlers have a twin in lbe-toolkit.** `com.outernet.lbetoolkit`'s `Authorization/` carries its own port of this code; behavior here and there must stay mirrored until lbe-toolkit depends on this package instead.
- **Auth mode discovery is `GET /server-info`** -- it reports `auth_mode` and the public OIDC params (readable in the OpenAPI schema / generated clients).

## See also

- `images/localizer/AGENTS.md` -- the server side of the `/localize` contract, including the measurement-covariance formula this filter consumes.
- `images/AGENTS.md` -- the server stack this client talks to.
