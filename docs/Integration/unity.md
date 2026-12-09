# Integrate the Unity SDK

Add the Placeframe Unity packages to a project, authenticate, and drive the localization facade from initialization to live localization. By the end your app streams camera frames to a running Placeframe backend and publishes a smoothed ECEF-to-Unity-world transform that anchors virtual content to the physical place.

## Before you begin

- A running Placeframe backend and its public URL. The [getting started](../Deployment/getting-started.md) guide brings one up.
- The auth shape of that backend, discovered as shown in [client authentication](client-auth.md). The handler you build there is an input to this page.
- Unity 6000.0 or later.

## Add the scoped registries

Unity's package manager resolves the Placeframe packages from npm and their .NET dependencies from UnityNuGet. Add both scoped registries to your project's `Packages/manifest.json`:

```json
  "scopedRegistries": [
    {
      "name": "npmjs",
      "url": "https://registry.npmjs.org",
      "scopes": [ "org.outernet" ]
    },
    {
      "name": "UnityNuGet",
      "url": "https://unitynuget-registry.openupm.com",
      "scopes": [ "org.nuget" ]
    }
  ]
```

The `org.outernet` scope delivers the Placeframe packages themselves. The `org.nuget` scope delivers the .NET libraries those packages declare, such as Math.NET and Polly. Without the second registry, package resolution fails with missing-dependency errors.

## Install the packages

In the Unity Package Manager, use **Add package by name** for each package you need. Unity resolves the version from the registry.

| Package | What it provides |
|---|---|
| `org.outernet.placeframe.arfoundation` | Camera provider for Android Mobile, through AR Foundation (ARCore and ARKit) |
| `org.outernet.placeframe.magicleap` | Camera provider for Magic Leap 2 |
| `org.outernet.placeframe` | The core: `VisualPositioningSystem`, `RelocalizationFilter`, `GeoPose`, `WGS84`. For custom platforms |
| `org.outernet.placeframe.auth` | The authorization handlers from [client authentication](client-auth.md) |
| `org.outernet.placeframe.apiclient` | The generated C# API client the core is built on |
| `org.outernet.logging` | Optional utility: structured Serilog logging with a Grafana Loki drain, used by the capture tool |

The two platform packages depend on the core package, which depends on the API client, so installing a platform package pulls in everything below it. Build a custom-platform integration on the core package directly. The [Placeframe Capture Tool](https://github.com/outernet-foundation/placeframe-capture-tool) is a complete Android Mobile application built on these packages, and a working reference for every step on this page.

## Drive the VisualPositioningSystem lifecycle

`VisualPositioningSystem` is a static facade: one localization session per process, with one set of maps, one pose filter, and one camera. The session has three stages, each a call on the facade.

`Initialize` wires the session together. It builds the generated API client over the handler you supply, so every request the session makes carries your authorization. It is called exactly once per process, and a second call throws:

```csharp
VisualPositioningSystem.Initialize(
    apiUrl,
    cameraProvider,
    message => Debug.Log(message),
    message => Debug.LogWarning(message),
    message => Debug.LogError(message),
    httpMessageHandler: handler
);
```

`SetLocalizationMaps` selects where to localize. Either discover the maps near a place by ECEF position and radius, or set an explicit list of map ids. It diffs against the loaded set, so you can swap maps while a session runs, and `StartLocalizing` refuses to start with no map loaded:

```csharp
await VisualPositioningSystem.SetLocalizationMaps(ecefPosition, radiusMeters);
VisualPositioningSystem.SetLocalizationMaps(mapIds);
VisualPositioningSystem.AddLocalizationMap(mapId);
VisualPositioningSystem.RemoveLocalizationMap(mapId);
```

`StartLocalizing` begins streaming. The facade captures a camera frame at the interval you pass, encodes it, sends it to the backend's localize endpoint once per loaded map, and feeds every response through a Bayesian pose filter. The first accepted measurement snaps the published transform, later refinements slew it over half a second, and measurements that fail the filter's outlier gate are dropped without moving the pose. `StopLocalizing` ends the stream, and a later `StartLocalizing` re-bootstraps the filter, so a stop and start is a real recovery rather than a stale continuation.

A complete first session, from a blank `MonoBehaviour`, against an anonymous backend:

```csharp
using System.Net.Http;
using Cysharp.Threading.Tasks;
using Placeframe.Auth;
using Placeframe.Core;
using Unity.Mathematics;
using UnityEngine;

public class PlaceframeLocalize : MonoBehaviour
{
    [SerializeField] private CameraProviderComponent cameraProvider;

    private async UniTaskVoid Start()
    {
        var handler = new AnonymousIdentityHttpHandler(SystemInfo.deviceUniqueIdentifier)
        {
            InnerHandler = new HttpClientHandler(),
        };

        VisualPositioningSystem.Initialize(
            "https://your-placeframe-host",
            cameraProvider,
            message => Debug.Log(message),
            message => Debug.LogWarning(message),
            message => Debug.LogError(message),
            httpMessageHandler: handler
        );

        var ecef = WGS84.CartographicToEcef(
            CartographicCoordinates.FromLatitudeLongitudeHeight(40.7128, -74.0060, 10.0)
        );
        await VisualPositioningSystem.SetLocalizationMaps(ecef, 100.0);

        VisualPositioningSystem.StartLocalizing(1.0f);
    }
}
```

The handler must have its `InnerHandler` set before it reaches the facade, or the first request throws. On a backend with logins enabled, replace the anonymous handler with a `TokenServerHttpHandler` after its `Login` call, as [client authentication](client-auth.md) shows.

### Reading the session state

| Member | What it reports |
|---|---|
| `Localizing` | Whether a stream is running |
| `EcefToUnityWorldTransform` / `UnityWorldToEcefTransform` | The published alignment, as a `double4x4` |
| `CurrentUncertainty` | The filter's current pose covariance, summarized |
| `MostRecentMetrics` / `LastReceivedMetrics` | Per-localization metrics, after filtering and as received |
| `IsLocalizationLost` | The stream is running but measurements stopped being accepted |
| `FilterHealth.Snapshot()` | A struct with the rejection count, seconds since the last accept, the last rejection reason, and the localizer's retry hint when it is unavailable |
| `Api` | The underlying generated client, for calls the facade does not cover |

Two events fire during a session. `OnEcefToUnityWorldTransformUpdated` fires whenever the published transform changes, by snap or by slew tick, and `OnMetricsReceived` fires per accepted measurement. Subscribe after `Initialize`, since the events are on the static facade.

## Anchor content with GeoPose

The published transform maps ECEF, the Earth-centered coordinate frame the backend speaks, onto your Unity world. Unity is Y-up and left-handed, ECEF is Z-up and right-handed, and the package performs the basis change, so you never hand-translate between them.

For content that should sit at a real place, use the `GeoPose` component. It stores an ECEF position and rotation, subscribes to `OnEcefToUnityWorldTransformUpdated` itself, and re-applies its world transform every time the alignment changes, so the object tracks the physical place as localization refines:

```csharp
var geoPose = gameObject.AddComponent<GeoPose>();
geoPose.ecefPosition = ecef;
geoPose.ecefRotation = quaternion.identity;
```

In the editor, `GeoPose` round-trips: move the object in the scene view and it records the ECEF that position implies, which survives a later play-mode localization that shifts the alignment. The `SetEcefTransform` method sets both fields and applies immediately.

When you would rather do the math yourself, the facade exposes the same conversion the component uses:

```csharp
(Vector3 position, Quaternion rotation) = VisualPositioningSystem.EcefToUnityWorld(ecefPosition, ecefRotation);
(double3 position, quaternion rotation) = VisualPositioningSystem.UnityWorldToEcef(worldPosition, worldRotation);
```

The `WGS84` utility converts between cartographic coordinates and the ECEF positions the API and `SetLocalizationMaps` expect: `WGS84.CartographicToEcef` and `WGS84.EcefToCartographic`, with `CartographicCoordinates.FromLatitudeLongitudeHeight` constructing the input in the order its name spells.

## Platform support

| Platform | Package | Camera wiring |
|---|---|---|
| Android Mobile (ARCore, ARKit) | `org.outernet.placeframe.arfoundation` | `ARFoundationCameraProviderComponent` with `ARCameraManager` and `ARAnchorManager` references |
| Magic Leap 2 | `org.outernet.placeframe.magicleap` | `MagicLeapCameraProviderComponent`, no inspector wiring |
| Android XR | none yet | Roadmap |
| Any platform with a readable camera | `org.outernet.placeframe` | Implement `ICameraProvider` yourself |

For a custom platform, implement the `ICameraProvider` interface: `CameraConfig()` emits the camera's pinhole configuration once known, and `Frames(intervalSeconds)` emits `CameraFrame` values carrying JPEG bytes plus the camera's Unity-world pose. One contract is load-bearing: the EXIF orientation the provider reports must match the rotation of the JPEG bytes it emits, because the backend canonicalizes each query image by that reported value. `NoOpCameraProvider` emits nothing, for editor scenes and tests.

## Limits

The facade is static and single-session by design: one map set, one filter, one camera per process. A second `Initialize` call throws rather than rebuilding, and re-login mid-process works because the auth handler refreshes tokens in place, not because the session restarts.

The API client underneath is generated code. Its names follow the backend's OpenAPI schema, the repo regenerates it whenever routes change, and a regeneration ships as a new package version. Pin your package versions so the client you compile against matches the server you deploy, and re-pin when you upgrade the server.

## See also

- [Client authentication](client-auth.md): building the handler this page's `Initialize` call takes.
- [The C# client](csharp-client.md): the same generated API client outside Unity, with the NuGet install.
- [Placeframe Capture Tool](https://github.com/outernet-foundation/placeframe-capture-tool): the reference Android Mobile application, including capture and map creation.
- [Concepts: reconstruction](../Concepts/reconstruction.md): where the maps you localize against come from.
