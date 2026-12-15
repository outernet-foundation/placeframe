# packages/unity/Placeframe/

## What this is

The Unity-side relocalization client is a static facade (`VisualPositioningSystem`). The facade streams camera frames to `POST /localize`. The facade publishes an ECEF-to-Unity-world transform. The deliverables are the UPM packages under `Assets/Package/`. This host project is the editor harness for the UPM packages.

## Shape

- **The `OrientationEnum` a camera provider reports is a wire contract.** The localizer canonicalizes each query image by the value the camera provider reports (`canonicalize_image(image_buffer, camera.orientation)` in `images/localizer/src/localize.py`). A camera provider must therefore report the EXIF orientation tag matching the rotation of the JPEG bytes the camera provider emits (MagicLeap `BOTTOMLEFT`). A wrong tag rolls the localizer's pose by 90 degrees relative to the client's camera pose; the innovation gate then rejects every measurement.
- **The ARFoundation tag must follow `Screen.orientation`.** ARCore delivers the CPU image in the sensor's readout orientation, which never rotates with the display. The AR Camera transform (the pose source) is display-oriented, so it rolls with the logical orientation. `ARFoundationCameraProvider` therefore computes the tag from `Screen.orientation`, and `CameraConfig()` re-emits the config when the orientation changes.
- **The ARFoundation tag table: `Portrait` `LEFTTOP`, `PortraitUpsideDown` `RIGHTBOTTOM`, `LandscapeLeft` `BOTTOMLEFT`, `LandscapeRight` `TOPRIGHT`.** Portrait is the device-measured anchor (Pixel). The other entries compose the portrait tag with the display's quarter-turn, so all four sit in the transpose family. As of Unity 6.5, `LandscapeLeft` names the device rotated counter-clockwise from portrait (home button on the right). Unexpected values map to the portrait tag; `Screen.orientation` never returns `AutoRotation` on a read.
- **EXIF `LEFTTOP` (5): the 0th row is the visual left edge. The 0th column is the visual top edge.** Displaying the image as `TOP_LEFT` requires a transpose (swap X/Y): rotate 90° CW then flip left↔right, or flip top↔bottom then rotate 90° CW.

### Authentication

- **The auth package compiles against UniTask and a `Newtonsoft.Json` assembly. `package.json` declares only UniTask.** The consumer's project supplies `Newtonsoft.Json` (NuGetForUnity or `com.unity.nuget.newtonsoft-json`). The generated client obtains `Newtonsoft.Json` the same way.
- **These handlers have a port in lbe-toolkit.** `com.outernet.lbetoolkit`'s `Authorization/` contains its own port of this code. This code and the port must behave identically until lbe-toolkit depends on this package instead.
- **Auth mode discovery is `GET /server-info`** -- the endpoint reports `auth_mode` and the public OIDC params (readable in the OpenAPI schema / generated clients).

## See also

- `images/localizer/AGENTS.md` -- the server side of the `/localize` contract, including the measurement-covariance formula `RelocalizationFilter` consumes.
- `images/AGENTS.md` -- the server stack the relocalization client communicates with.
