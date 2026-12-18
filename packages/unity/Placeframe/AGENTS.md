# packages/unity/Placeframe/

## What this is

The Unity-side relocalization client is a static facade (`VisualPositioningSystem`). The facade streams camera frames to `POST /localize`. The facade publishes an ECEF-to-Unity-world transform. The deliverables are the UPM packages under `Assets/Package/`. This host project is the editor harness for the UPM packages.

## Shape

- **The `OrientationEnum` a camera provider reports is a wire contract.** The localizer canonicalizes each query image by the value the camera provider reports (`canonicalize_image(image_buffer, camera.orientation)` in `images/localizer/src/localize.py`). A camera provider must therefore report the EXIF orientation tag matching the rotation of the JPEG bytes the camera provider emits (MagicLeap `BOTTOMLEFT`). A wrong tag rolls the localizer's pose by 90 degrees relative to the client's camera pose; the innovation gate then rejects every measurement.
- **The ARFoundation tag must follow `Screen.orientation`.** ARCore delivers the CPU image in the sensor's readout orientation, which never rotates with the display. The AR Camera transform (the pose source) is display-oriented, so it rolls with the logical orientation. `ARFoundationCameraProvider` therefore computes the tag from `Screen.orientation`, and `CameraConfig()` re-emits the config when the orientation changes.
- **The ARFoundation tag table: `Portrait` `LEFTTOP`, `PortraitUpsideDown` `RIGHTBOTTOM`, `LandscapeLeft` `BOTTOMLEFT`, `LandscapeRight` `TOPRIGHT`.** Portrait is the device-measured anchor (Pixel). The other entries compose the portrait tag with the display's quarter-turn, so all four sit in the transpose family. As of Unity 6.5, `LandscapeLeft` names the device rotated counter-clockwise from portrait (home button on the right). Unexpected values map to the portrait tag; `Screen.orientation` never returns `AutoRotation` on a read.
- **EXIF `LEFTTOP` (5): the 0th row is the visual left edge. The 0th column is the visual top edge.** Displaying the image as `TOP_LEFT` requires a transpose (swap X/Y): rotate 90° CW then flip left↔right, or flip top↔bottom then rotate 90° CW.

### Frame-pose pairing

- **A camera provider must deliver the camera pose at the image's capture instant.** A pose read at processing time lags the image by the pipeline latency. Head rotation during that window rotates the published world by the same rotation; the user sees the map tilt with their own motion.
- **ARCore pairs image and pose itself.** `ArCamera_getPose` is documented as the camera pose at the center of exposure of the latest image (developers.google.com/ar, 2026-04-28). `ARFoundationCameraProvider` reads image and camera transform in the same tick; no client-side pairing is needed.
- **Android XR provides no session that pairs Camera2 frames with poses.** `AndroidXRCameraProvider` interpolates a head-pose ring buffer at each still's mid-exposure instant, on the `elapsedRealtimeNanos` clock the sensor timestamps use.
- **Magic Leap 2 pairs through `MLCVCameraGetFramePose` keyed by the frame's `VcamTimestamp`, called inside the capture callback.** The tracker caches a bounded pose set; a query after its frame passes returns `MLResult_PoseNotFound` (ml_cv_camera.h, v11 Nov 2025).
- **`MLCVCameraGetFramePose` returns the camera pose in the ML C-API world origin, not Unity world.** Magic Leap staff state the C-API world origin aligns with their `XR_MSFT_unbounded_reference_space` implementation (forum.magicleap.cloud thread 2956, 2024-01-10).
- **`MagicLeapWorldSpaceFeature` converts that pose into Unity world by locating, not fitting.** It creates a secondary unbounded reference space and locates it against the app's own reference space at the frame's timestamp. ML staff document this composition in thread 2956; the base space is any space the app chooses. No stillness detection or fitted transform may replace it.
- **Never switch the app's tracking origin to Unbounded.** The operator tried it once; it caused broad downstream problems (reason unrecorded). The secondary-space locate above delivers the same transform without touching the tracking origin.
- **`MLTime` is synonymous with `XrTime` under the OpenXR loader** (SDK `MLTime` doc comment). Pass `VcamTimestamp` values to `xrLocateSpace` directly; no clock conversion runs anywhere.
- **The camera pose in Unity world is the XR rig transform composed with the located transform and the ML pose.** Unity applies runtime reference-space poses as the camera's local pose under the XR Origin's floor-offset object, so that object's world transform is the rig transform. `MagicLeapCameraProvider` composes on the main thread after `SwitchToMainThread`, because the frame event fires on the camera callback thread.
- **The Magic Leap consumer must enable two OpenXR settings: the `org.outernet.placeframe.magicleap.worldspace` feature and the Magic Leap perception snapshots setting.** The feature requests `XR_MSFT_unbounded_reference_space`; the snapshots pump keeps the C-API pose cache fresh under OpenXR (ML camera guide, v11 Nov 2025). `MagicLeapCamera.Start` fails loudly at startup when either is missing — per-frame callback checks for configuration errors are the wrong place for them.
- **`MLCVCameraTrackingCreate` requires only `android.permission.CAMERA`; `MLCVCameraGetFramePose` requires no permission** (ml_cv_camera.h, v11 Nov 2025). The SDK comment "Requires ComputerVision permission" is stale; no such permission constant exists.
- **The Magic Leap pixel buffer is a single array guarded by a busy flag, released by the encoder in a `finally`.** A callback overwriting the buffer mid-encode tears the image. The emission throttle lives in the callback, where the pixel copy happens; a pipeline-side throttle would hold references to a buffer the next callback overwrites.

### Authentication

- **The auth package compiles against UniTask and a `Newtonsoft.Json` assembly. `package.json` declares only UniTask.** The consumer's project supplies `Newtonsoft.Json` (NuGetForUnity or `com.unity.nuget.newtonsoft-json`). The generated client obtains `Newtonsoft.Json` the same way.
- **These handlers have a port in lbe-toolkit.** `com.outernet.lbetoolkit`'s `Authorization/` contains its own port of this code. This code and the port must behave identically until lbe-toolkit depends on this package instead.
- **Auth mode discovery is `GET /server-info`** -- the endpoint reports `auth_mode` and the public OIDC params (readable in the OpenAPI schema / generated clients).

## See also

- `images/localizer/AGENTS.md` -- the server side of the `/localize` contract, including the measurement-covariance formula `RelocalizationFilter` consumes.
- `images/AGENTS.md` -- the server stack the relocalization client communicates with.
