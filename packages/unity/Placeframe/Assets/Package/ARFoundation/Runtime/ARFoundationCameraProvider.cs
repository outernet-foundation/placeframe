using System;
using System.Buffers;
using System.Collections.Generic;
using System.Threading;
using Cysharp.Threading.Tasks;
using PlaceframeApiClient.Model;
using R3;
using Unity.Collections;
using UnityEngine;
using UnityEngine.Android;
using UnityEngine.Experimental.Rendering;
using UnityEngine.XR.ARFoundation;
using UnityEngine.XR.ARSubsystems;
using TrackingState = UnityEngine.XR.ARSubsystems.TrackingState;

namespace Placeframe.Core.ARFoundation
{
    public class ARFoundationCameraProvider : ICameraProvider
    {
        private class AnchorChain
        {
            // Inside ARCore's good-tracking radius; smaller multiplies handovers and cumulative drift, larger degrades the cached transform.
            private const float HandoverDistanceMeters = 4f;

            private readonly ARAnchorManager _anchorManager;
            private readonly List<ARAnchor> _allAnchors = new();

            private ARAnchor _active;
            private Vector3 _originFromActivePosition;
            private Quaternion _originFromActiveRotation;

            public AnchorChain(ARAnchorManager anchorManager, ARAnchor origin)
            {
                _anchorManager = anchorManager;
                _active = origin;
                _originFromActivePosition = Vector3.zero;
                _originFromActiveRotation = Quaternion.identity;
                _allAnchors.Add(origin);
            }

            public async UniTask<(Vector3 position, Quaternion rotation)> SampleCameraPose(Camera camera)
            {
                if (NeedsHandover(camera.transform.position))
                    await Handover(camera);

                // Limited still emits; the reconstructor's truth-alignment gate catches captures that drifted too far to use.
                if (_active.trackingState == TrackingState.None)
                    throw new Exception("Active anchor tracking lost");

                Vector3 activeFromCameraPosition = _active.transform.InverseTransformPoint(camera.transform.position);
                Quaternion activeFromCameraRotation = Quaternion.Inverse(_active.transform.rotation) * camera.transform.rotation;

                Vector3 originFromCameraPosition = _originFromActiveRotation * activeFromCameraPosition + _originFromActivePosition;
                Quaternion originFromCameraRotation = _originFromActiveRotation * activeFromCameraRotation;

                return (originFromCameraPosition, originFromCameraRotation);
            }

            public void Dispose() => UniTask.Post(DestroyAllAnchors);

            private void DestroyAllAnchors()
            {
                foreach (var anchor in _allAnchors)
                {
                    if (anchor != null)
                        UnityEngine.Object.Destroy(anchor.gameObject);
                }
            }

            private bool NeedsHandover(Vector3 cameraWorldPosition)
            {
                if (_active.trackingState != TrackingState.Tracking)
                    return true;

                return Vector3.Distance(cameraWorldPosition, _active.transform.position) > HandoverDistanceMeters;
            }

            private async UniTask Handover(Camera camera)
            {
                var result = await _anchorManager.TryAddAnchorAsync(new Pose(camera.transform.position, camera.transform.rotation));

                if (result.value == null)
                    return;

                var newAnchor = result.value;
                _allAnchors.Add(newAnchor);

                // Skip if either anchor is degraded; a sloppy cached transform poisons every future frame.
                if (_active.trackingState != TrackingState.Tracking || newAnchor.trackingState != TrackingState.Tracking)
                    return;

                Vector3 activeFromNewPosition = _active.transform.InverseTransformPoint(newAnchor.transform.position);
                Quaternion activeFromNewRotation = Quaternion.Inverse(_active.transform.rotation) * newAnchor.transform.rotation;

                _originFromActivePosition = _originFromActiveRotation * activeFromNewPosition + _originFromActivePosition;
                _originFromActiveRotation = _originFromActiveRotation * activeFromNewRotation;
                _active = newAnchor;
            }
        }

        private sealed class HeadPoseBuffer
        {
            // Never interpolate across a jump larger than real head motion can produce, because a jump that large means a recenter moved the world
            private const float MaxSamplePositionDeltaMeters = 0.5f;
            private const float MaxSampleRotationDeltaDegrees = 30f;

            private readonly long[] _timestampsNanos;
            private readonly Vector3[] _positions;
            private readonly Quaternion[] _rotations;
            private int _nextWriteIndex;
            private int _sampleCount;

            public HeadPoseBuffer(int capacity)
            {
                _timestampsNanos = new long[capacity];
                _positions = new Vector3[capacity];
                _rotations = new Quaternion[capacity];
            }

            public void Sample(long timestampNanos, Vector3 position, Quaternion rotation)
            {
                if (_sampleCount > 0 && IsImplausibleJump(position, rotation))
                {
                    Invalidate();
                }

                _timestampsNanos[_nextWriteIndex] = timestampNanos;
                _positions[_nextWriteIndex] = position;
                _rotations[_nextWriteIndex] = rotation;
                _nextWriteIndex = WrapIndex(_nextWriteIndex + 1);
                _sampleCount = Math.Min(_sampleCount + 1, _timestampsNanos.Length);
            }

            public bool TryGetPoseAt(long timestampNanos, out Vector3 position, out Quaternion rotation)
            {
                position = default;
                rotation = default;

                // Walk from the newest sample backwards to the first entry at or before the requested instant
                for (int offset = 1; offset <= _sampleCount; offset++)
                {
                    int lowerIndex = WrapIndex(_nextWriteIndex - offset);
                    if (_timestampsNanos[lowerIndex] > timestampNanos)
                    {
                        continue;
                    }

                    if (offset == 1)
                    {
                        return false;
                    }

                    int upperIndex = WrapIndex(lowerIndex + 1);
                    long spanNanos = _timestampsNanos[upperIndex] - _timestampsNanos[lowerIndex];
                    if (spanNanos <= 0)
                    {
                        return false;
                    }

                    float fraction = (float)(timestampNanos - _timestampsNanos[lowerIndex]) / spanNanos;
                    position = Vector3.Lerp(_positions[lowerIndex], _positions[upperIndex], fraction);
                    rotation = Quaternion.Slerp(_rotations[lowerIndex], _rotations[upperIndex], fraction);
                    return true;
                }

                return false;
            }

            private bool IsImplausibleJump(Vector3 position, Quaternion rotation)
            {
                int previousIndex = WrapIndex(_nextWriteIndex - 1);
                return Vector3.Distance(_positions[previousIndex], position) > MaxSamplePositionDeltaMeters
                    || Quaternion.Angle(_rotations[previousIndex], rotation) > MaxSampleRotationDeltaDegrees;
            }

            private void Invalidate()
            {
                Debug.Log("ARFoundationCameraProvider: head pose jumped beyond head motion, so the pose history is cleared");
                _nextWriteIndex = 0;
                _sampleCount = 0;
            }

            private int WrapIndex(int index)
            {
                return (index + _timestampsNanos.Length) % _timestampsNanos.Length;
            }
        }

        private sealed class HeadPosePairing : IDisposable
        {
            // Cover over 17 s at 30 camera fps, beyond any single tracking or throttling stall
            private const int HeadPoseHistoryCapacity = 512;

            private readonly ARCameraManager _cameraManager;
            private readonly HeadPoseBuffer _headPoseHistory = new(HeadPoseHistoryCapacity);
            private AndroidJavaClass _systemClock;
            private bool _degradedPairingLogged;

            public HeadPosePairing(ARCameraManager cameraManager)
            {
                _cameraManager = cameraManager;

                // Construct AndroidJavaClass only on Android, because construction works only there and elapsedRealtimeNanos shares the clock domain of the frame timestamps
                if (Application.platform == RuntimePlatform.Android)
                    _systemClock = new AndroidJavaClass("android.os.SystemClock");
            }

            public Pose? PairHeadPose(ARCameraFrameEventArgs eventArgs)
            {
                var cameraTransform = _cameraManager.transform;

                if (_systemClock == null && !_degradedPairingLogged)
                {
                    _degradedPairingLogged = true;
                    Debug.Log("ARFoundationCameraProvider: pairing the head pose at frame event receipt outside Android, so the pairing is degraded");
                }

                if (_systemClock == null)
                {
                    return new Pose(cameraTransform.position, cameraTransform.rotation);
                }

                var receiptNanos = _systemClock.CallStatic<long>("elapsedRealtimeNanos");
                _headPoseHistory.Sample(receiptNanos, cameraTransform.position, cameraTransform.rotation);

                if (!_headPoseHistory.TryGetPoseAt(eventArgs.timestampNs, out var headPosition, out var headRotation))
                {
                    Debug.Log(
                        "ARFoundationCameraProvider: dropping the frame with timestampNs="
                            + eventArgs.timestampNs
                            + " because no head pose history samples bracket it"
                    );
                    return null;
                }

                return new Pose(headPosition, headRotation);
            }

            public void Dispose() => _systemClock?.Dispose();
        }

        private readonly ARCameraManager _cameraManager;
        private readonly ARAnchorManager _anchorManager;

        public ARFoundationCameraProvider(ARCameraManager cameraManager, ARAnchorManager anchorManager)
        {
            _cameraManager = cameraManager;
            _anchorManager = anchorManager;

            // Auto-focus is actively detrimental for the visual localization use case
            _cameraManager.autoFocusRequested = false;
        }

        public Observable<CameraConfig> CameraConfig() =>
            Observable
                .FromAsync(async cancellationToken => await PrepareCamera(cancellationToken))
                .SelectMany(config =>
                    Observable
                        .EveryUpdate(UnityFrameProvider.Update)
                        .Select(_ => Screen.orientation)
                        .Prepend(Screen.orientation)
                        .DistinctUntilChanged()
                        .Select(screenOrientation => WithOrientation(config, screenOrientation))
                );

        public Observable<CameraFrame> Frames(float intervalSeconds, bool useCameraPoseAnchoring = false)
        {
            return (
                // If anchoring is requested, asynchronously prepare an anchor chain
                useCameraPoseAnchoring
                    ? Observable.FromAsync(async cancellationToken => await PrepareAnchorChain(cancellationToken))
                    : Observable.Return<AnchorChain>(null)
            ).SelectMany(chain =>
            {
                var pairing = new HeadPosePairing(_cameraManager);
                return Observable
                    // Observe ARCameraManager frameReceived events
                    .FromEvent<ARCameraFrameEventArgs>(h => _cameraManager.frameReceived += h, h => _cameraManager.frameReceived -= h)
                    // Pair each frame event with the AR Camera head pose at the frame's capture instant
                    .Select(eventArgs => pairing.PairHeadPose(eventArgs))
                    // Drop frame events the head pose history does not bracket
                    .WhereNotNull()
                    // Throttle frame events to the requested interval
                    .ThrottleLast(TimeSpan.FromSeconds(intervalSeconds))
                    // Emit a CameraFrame event for each new ARCameraManager frameReceived event
                    .SelectAwait(
                        async (headPose, cancellationToken) => await CreateCameraFrame(chain, headPose, cancellationToken),
                        // Drop also serializes handover so SampleCameraPose is not re-entered during TryAddAnchorAsync.
                        AwaitOperation.Drop
                    )
                    // Filter out null CameraFrame results (happens when TryAcquireLatestCpuImage fails)
                    .WhereNotNull()
                    .Do(onDispose: pairing.Dispose)
                    // When a subscription on this observable is disposed
                    .Do(onDispose: () =>
                    {
                        // If anchoring was requested, dispose all anchors in the chain
                        if (useCameraPoseAnchoring)
                            chain.Dispose();
                    });
            });
        }

        public async UniTask<CameraConfig> PrepareCamera(CancellationToken cancellationToken)
        {
            // ARCore's session start requests the camera permission; the provider only checks it
            if (!Permission.HasUserAuthorizedPermission(Permission.Camera))
                throw new Exception("Camera permission not granted");

            // Select the best available camera configuration (highest resolution)
            XRCameraConfiguration? bestConfig = null;
            using (var configs = _cameraManager.GetConfigurations(Allocator.Temp))
            {
                foreach (var config in configs)
                {
                    if (bestConfig == null || (config.width * config.height) > (bestConfig.Value.width * bestConfig.Value.height))
                        bestConfig = config;
                }
            }

            XRCameraIntrinsics intrinsics = default;

            if (bestConfig.HasValue)
            {
                if (_cameraManager.currentConfiguration != bestConfig)
                {
                    try
                    {
                        _cameraManager.currentConfiguration = bestConfig;
                    }
                    catch
                    {
                        // no-op, platform doesn't support setting config
                    }
                }

                // Wait until intrinsics are available and match the selected configuration
                await UniTask.WaitUntil(
                    () =>
                        _cameraManager.TryGetIntrinsics(out intrinsics)
                        && intrinsics.resolution.x == bestConfig.Value.width
                        && intrinsics.resolution.y == bestConfig.Value.height,
                    cancellationToken: cancellationToken
                );
            }
            else
            {
                // Wait until intrinsics are available
                await UniTask.WaitUntil(() => _cameraManager.TryGetIntrinsics(out intrinsics), cancellationToken: cancellationToken);
            }

            return new CameraConfig(
                orientation: OrientationFor(Screen.orientation),
                width: intrinsics.resolution.x,
                height: intrinsics.resolution.y,
                fx: intrinsics.focalLength.x,
                fy: intrinsics.focalLength.y,
                cx: intrinsics.principalPoint.x,
                cy: intrinsics.principalPoint.y
            );
        }

        private async UniTask<AnchorChain> PrepareAnchorChain(CancellationToken cancellationToken)
        {
            await UniTask.WaitUntil(() => ARSession.state == ARSessionState.SessionTracking, cancellationToken: cancellationToken);

            var result = await _anchorManager.TryAddAnchorAsync(
                new Pose(_cameraManager.transform.position, Quaternion.Euler(0f, _cameraManager.transform.eulerAngles.y, 0f))
            );

            if (result.value == null)
                throw new Exception("Failed to add origin anchor");

            return new AnchorChain(_anchorManager, result.value);
        }

        private async UniTask<CameraFrame?> CreateCameraFrame(AnchorChain chain, Pose headPose, CancellationToken cancellationToken)
        {
            XRCpuImage.AsyncConversion conversion;
            TextureFormat textureFormat;
            uint width;
            uint height;

            // Try to acquire the latest CPU image from ARFoundation
            if (!_cameraManager.TryAcquireLatestCpuImage(out var cpuImage))
                // This is an expected case; ARFoundation does not guarantee that the native buffer is accessible even when frameReceived fires
                return null;

            try
            {
                width = (uint)cpuImage.width;
                height = (uint)cpuImage.height;
                textureFormat = cpuImage.FormatSupported(TextureFormat.RGB24) ? TextureFormat.RGB24 : TextureFormat.RGBA32;

                // Start image conversion
                conversion = cpuImage.ConvertAsync(new XRCpuImage.ConversionParams(cpuImage, textureFormat));
            }
            finally
            {
                // Dispose XRCpuImage immediately after starting conversion (safe, and optimal memory management)
                cpuImage.Dispose();
            }

            // Create a temporary variable for conversion with 'using' keyword to ensure conversion is disposed
            using var conversionHandle = conversion;

            // Read the live camera pose, and the pose lags the frame's capture instant
            (Vector3 cameraPosition, Quaternion cameraRotation) = await GetCameraPose(chain);

            // Await conversion completion
            while (!conversionHandle.status.IsDone())
                await UniTask.Yield(PlayerLoopTiming.Update, cancellationToken);

            // Throw if conversion failed
            if (conversionHandle.status != XRCpuImage.AsyncConversionStatus.Ready)
                throw new Exception($"Image conversion failed: {conversionHandle.status}");

            var bytes = await EncodeToJpg(conversionHandle.GetData<byte>(), textureFormat, width, height, cancellationToken);

            return new CameraFrame
            {
                ImageBytes = bytes,
                CameraTranslationUnityWorldFromCamera = cameraPosition,
                CameraRotationUnityWorldFromCamera = cameraRotation,
                HeadTranslationUnityWorld = headPose.position,
                HeadRotationUnityWorld = headPose.rotation,
            };
        }

        private async UniTask<byte[]> EncodeToJpg(
            NativeArray<byte> bytes,
            TextureFormat textureFormat,
            uint width,
            uint height,
            CancellationToken cancellationToken
        )
        {
            var graphicsFormat = textureFormat == TextureFormat.RGB24 ? GraphicsFormat.R8G8B8_UNorm : GraphicsFormat.R8G8B8A8_UNorm;

            byte[] buffer = ArrayPool<byte>.Shared.Rent(bytes.Length);

            try
            {
                bytes.CopyTo(buffer);

                var jpgBytes = await UniTask.RunOnThreadPool(
                    () => ImageConversion.EncodeArrayToJPG(buffer, graphicsFormat, width, height, 0, 75),
                    cancellationToken: cancellationToken
                );

                if (jpgBytes == null || jpgBytes.Length == 0)
                    throw new Exception("Image encoding failed");

                return jpgBytes;
            }
            finally
            {
                ArrayPool<byte>.Shared.Return(buffer);
            }
        }

        private async UniTask<(Vector3 position, Quaternion rotation)> GetCameraPose(AnchorChain chain)
        {
            if (Camera.main == null)
                throw new Exception("Camera not available");

            if (chain == null)
            {
                return (Camera.main.transform.position, Camera.main.transform.rotation);
            }

            if (ARSession.state != ARSessionState.SessionTracking)
            {
                throw new Exception("AR session not tracking");
            }

            return await chain.SampleCameraPose(Camera.main);
        }

        private static CameraConfig WithOrientation(CameraConfig config, ScreenOrientation screenOrientation) =>
            new CameraConfig(config.Width, config.Height, OrientationFor(screenOrientation), config.Fx, config.Fy, config.Cx, config.Cy);

        public static CameraConfig.OrientationEnum OrientationFor(ScreenOrientation screenOrientation) =>
            screenOrientation switch
            {
                ScreenOrientation.PortraitUpsideDown => CameraConfig.OrientationEnum.RIGHTBOTTOM,
                ScreenOrientation.LandscapeLeft => CameraConfig.OrientationEnum.BOTTOMLEFT,
                ScreenOrientation.LandscapeRight => CameraConfig.OrientationEnum.TOPRIGHT,
                _ => CameraConfig.OrientationEnum.LEFTTOP,
            };
    }
}
