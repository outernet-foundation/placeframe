# packages/unity/Placeframe/

## What this is

The Unity-side relocalization client is a static facade (`VisualPositioningSystem`). The facade streams camera frames to `POST /localize`. The facade publishes an ECEF-to-Unity-world transform. The deliverables are the UPM packages under `Assets/Package/`. This host project is the editor harness for the UPM packages.

## Shape

- **The `OrientationEnum` a camera provider reports is a wire contract.** The localizer canonicalizes each query image by the value the camera provider reports (`canonicalize_image(image_buffer, camera.orientation)` in `images/localizer/src/localize.py`). A camera provider must therefore report the EXIF orientation tag matching the rotation of the JPEG bytes the camera provider emits (ARFoundation `LEFTTOP`/EXIF 5, MagicLeap `BOTTOMLEFT`).
- **EXIF `LEFTTOP` (5): the 0th row is the visual left edge. The 0th column is the visual top edge.** Displaying the image as `TOP_LEFT` requires a transpose (swap X/Y): rotate 90° CW then flip left↔right, or flip top↔bottom then rotate 90° CW.

### Authentication

- **The auth package compiles against UniTask and a `Newtonsoft.Json` assembly. `package.json` declares only UniTask.** The consumer's project supplies `Newtonsoft.Json` (NuGetForUnity or `com.unity.nuget.newtonsoft-json`). The generated client obtains `Newtonsoft.Json` the same way.
- **These handlers have a port in lbe-toolkit.** `com.outernet.lbetoolkit`'s `Authorization/` contains its own port of this code. This code and the port must behave identically until lbe-toolkit depends on this package instead.
- **Auth mode discovery is `GET /server-info`** -- the endpoint reports `auth_mode` and the public OIDC params (readable in the OpenAPI schema / generated clients).

## See also

- `images/localizer/AGENTS.md` -- the server side of the `/localize` contract, including the measurement-covariance formula `RelocalizationFilter` consumes.
- `images/AGENTS.md` -- the server stack the relocalization client communicates with.
