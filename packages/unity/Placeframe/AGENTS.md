# packages/unity/Placeframe/

## What this is

The Unity-side relocalization client is a static facade (`VisualPositioningSystem`). The facade streams camera frames to `POST /localize`, round-tripping an opaque state bundle and a calibration estimate. The facade publishes an ECEF-to-Unity-world transform. The deliverables are the UPM packages under `Assets/Package/`. This host project is the editor harness for the UPM packages.

## Shape

- **The `OrientationEnum` a camera provider reports is a wire contract.** The localizer canonicalizes each query image by the value the camera provider reports (`canonicalize_image(image_buffer, camera.orientation)` in `images/localizer/src/localize.py`). A camera provider must therefore report the EXIF orientation tag matching the rotation of the JPEG bytes the camera provider emits (MagicLeap `BOTTOMLEFT`). A wrong tag rolls the localizer's pose by 90 degrees relative to the client's camera pose, and the facade applies the rolled pose without any gate.
- **The ARFoundation tag must follow `Screen.orientation`.** ARCore delivers the CPU image in the sensor's readout orientation, which never rotates with the display. The AR Camera transform (the pose source) is display-oriented, so it rolls with the logical orientation. `ARFoundationCameraProvider` therefore computes the tag from `Screen.orientation`, and `CameraConfig()` re-emits the config when the orientation changes.
- **The ARFoundation tag table: `Portrait` `LEFTTOP`, `PortraitUpsideDown` `RIGHTBOTTOM`, `LandscapeLeft` `BOTTOMLEFT`, `LandscapeRight` `TOPRIGHT`.** Portrait is the device-measured anchor (Pixel). The other entries compose the portrait tag with the display's quarter-turn, so all four sit in the transpose family. As of Unity 6.5, `LandscapeLeft` names the device rotated counter-clockwise from portrait (home button on the right). Unexpected values map to the portrait tag; `Screen.orientation` never returns `AutoRotation` on a read.
- **EXIF `LEFTTOP` (5): the 0th row is the visual left edge. The 0th column is the visual top edge.** Displaying the image as `TOP_LEFT` requires a transpose (swap X/Y): rotate 90° CW then flip left↔right, or flip top↔bottom then rotate 90° CW.
- **Every camera provider pairs each image with the head pose at the image's capture instant.** `CameraFrame`'s `HeadTranslationUnityWorld` and `HeadRotationUnityWorld` carry the pose, and the facade sends it as the `vio_pose` request field. A pose read at emit time or poll time makes every VIO delta wrong by the pairing error.
- **`ARFoundationCameraProvider` pairs by timestamp on Android.** Head-pose samples carry `SystemClock.elapsedRealtimeNanos` stamps. `ARCameraFrameEventArgs.timestampNs` shares that clock domain. A frame the head-pose history does not bracket is dropped. Outside Android the provider pairs at event receipt and logs the degraded pairing once per session.
- **The AR Camera transform is the ARFoundation head-pose source.** Head and camera coincide on phone-class ARCore devices, so the camera transform serves as the head pose.
- **AndroidXR takes the intrinsics and the head-from-camera pose out of band.** The Aura reports neither through any API. `AndroidXRCameraProvider` receives both at construction and composes the camera pose from the head pose. Each pairs at its mid-exposure instant on the `elapsedRealtimeNanos` clock the camera's sensor timestamps report.
- **The state bundle relationship is hold, echo, discard.** The facade holds the returned bytes, echoes them on every request, and drops them in `Initialize` and `StopLocalizing`. A persisted bundle would be stale regardless, because VIO re-anchors on restart.
- **Localization failures arrive as null entries, not errors.** An entry with a null transform is a miss. 422 means malformed request only.
- **`EcefToUnityWorldTransform` composes the held alignment with the map anchor, never the live camera pose.** Composing the live camera pose against the stale map pose drags the world with the camera. The held alignment staying constant between replies is the VIO dead-reckoning.
- **The estimate adoption gate: `sample_count` at least 500 and `held_out_residual` at most 1.5 pixels.** The client alone decides adoption.
- **The adopted estimate persists to `PlayerPrefs` under `placeframe.calibration-estimate` and reloads on `Initialize`.** The state bundle never persists. A bundle drop loses correspondence history, never the estimate.
- **The per-query config merges the estimate's `fx, fy, cx, cy, k1, k2` into the provider's live `CameraConfig`.** The provider keeps authority over `width`, `height`, and `orientation`, which vary at runtime. The merge keeps the provider's `p1` and `p2` because the calibration fit emits zero tangential forever.

### Authentication

- **The auth package compiles against UniTask and a `Newtonsoft.Json` assembly. `package.json` declares only UniTask.** The consumer's project supplies `Newtonsoft.Json` (NuGetForUnity or `com.unity.nuget.newtonsoft-json`). The generated client obtains `Newtonsoft.Json` the same way.
- **These handlers have a port in lbe-toolkit.** `com.outernet.lbetoolkit`'s `Authorization/` contains its own port of this code. This code and the port must behave identically until lbe-toolkit depends on this package instead.
- **Auth mode discovery is `GET /server-info`** -- the endpoint reports `auth_mode` and the public OIDC params (readable in the OpenAPI schema / generated clients).

## See also

- `images/localizer/AGENTS.md` -- the server side of the `/localize` contract.
- `images/AGENTS.md` -- the server stack the relocalization client communicates with.
