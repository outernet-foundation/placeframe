using System;
using System.Collections.Generic;
using System.Threading;
using System.Threading.Tasks;
using Cysharp.Threading.Tasks;
using Placeframe.Core;
using PlaceframeApiClient.Model;
using R3;
using UnityEngine;
using UnityEngine.Android;

namespace Placeframe.Core.AndroidXR
{
    public class AndroidXRCameraProvider : ICameraProvider
    {
        // Treat camera id "0" as the Aura world camera and expect LENS_FACING_BACK
        private const string WorldCameraId = "0";

        private const string CaptureClassName = "org.outernet.placeframe.androidxr.AndroidXRCamera2Capture";

        private readonly PinholeCameraConfig _cameraConfig;
        private readonly Pose _cameraPoseHeadFromCamera;

        private sealed class JavaCapture : IDisposable
        {
            private readonly AndroidJavaObject _capture;

            public JavaCapture(AndroidJavaObject capture)
            {
                _capture = capture;
            }

            public byte[] TryTakeStill()
            {
                return _capture.Call<byte[]>("tryTakeStill");
            }

            public long GetLastStillExposureMidpointNanos()
            {
                return _capture.Call<long>("getLastStillExposureMidpointNanos");
            }

            public void Dispose()
            {
                try
                {
                    _capture.Call("close");
                }
                catch
                {
                    // Swallow the exception because teardown must not throw
                }
                finally
                {
                    _capture.Dispose();
                }
            }
        }

        // Completes when the user answers the permission dialog
        private sealed class CameraPermissionRequest
        {
            private readonly TaskCompletionSource<bool> _answered = new(TaskCreationOptions.RunContinuationsAsynchronously);

            public Task Answered => _answered.Task;

            public PermissionCallbacks Callbacks { get; } = new();

            public CameraPermissionRequest()
            {
                Callbacks.PermissionGranted += OnAnswered;
                Callbacks.PermissionDenied += OnAnswered;
                Callbacks.PermissionDeniedAndDontAskAgain += OnAnswered;
                Callbacks.PermissionRequestDismissed += OnAnswered;
            }

            private void OnAnswered(string permission) => _answered.TrySetResult(true);
        }

        // Ring buffer of head poses, each stamped on the Android elapsedRealtimeNanos clock, supporting interpolated
        // lookup of the head pose at any past instant the buffer covers
        private sealed class HeadPoseBuffer
        {
            // A jump between consecutive samples larger than real head motion can produce means a recenter moved the
            // world, so the samples spanning the jump must never be interpolated across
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
                Debug.Log("AndroidXRCameraProvider: head pose jumped beyond head motion; clearing the pose history");
                _nextWriteIndex = 0;
                _sampleCount = 0;
            }

            private int WrapIndex(int index)
            {
                return (index + _timestampsNanos.Length) % _timestampsNanos.Length;
            }
        }

        // Pairs each consumed still with the head pose interpolated at the still's mid-exposure instant, both on the
        // Android elapsedRealtimeNanos clock the camera reports its sensor timestamps on
        private sealed class StillCaptureStream : IDisposable
        {
            // 512 samples cover over 7 s at 72 fps, beyond the 1 s localization interval plus any single stall
            private const int PoseHistoryCapacity = 512;

            private readonly JavaCapture _capture;
            private readonly Pose _cameraPoseHeadFromCamera;
            private readonly AndroidJavaClass _systemClock;
            private readonly HeadPoseBuffer _poseHistory = new(PoseHistoryCapacity);

            public StillCaptureStream(JavaCapture capture, Pose cameraPoseHeadFromCamera)
            {
                _capture = capture;
                _cameraPoseHeadFromCamera = cameraPoseHeadFromCamera;
                _systemClock = new AndroidJavaClass("android.os.SystemClock");
            }

            // Runs on every main-thread update tick; Camera.main and its transform are main-thread-only Unity APIs
            public void SampleHeadPose()
            {
                var headCamera = Camera.main;
                if (headCamera == null)
                {
                    return;
                }

                var timestampNanos = _systemClock.CallStatic<long>("elapsedRealtimeNanos");
                _poseHistory.Sample(timestampNanos, headCamera.transform.position, headCamera.transform.rotation);
            }

            // The still poll stays on the main thread because Unity's JNI bridge returns null for object calls from other threads
            public CameraFrame? TryCaptureFrame()
            {
                var jpegBytes = _capture.TryTakeStill();
                if (jpegBytes == null || jpegBytes.Length == 0)
                {
                    return null;
                }

                var exposureMidpointNanos = _capture.GetLastStillExposureMidpointNanos();
                if (!_poseHistory.TryGetPoseAt(exposureMidpointNanos, out var headPosition, out var headRotation))
                {
                    Debug.Log(
                        "AndroidXRCameraProvider: dropping the still with exposureMidpointNanos="
                            + exposureMidpointNanos
                            + " because no pose history samples bracket it"
                    );
                    return null;
                }

                var pollTimeNanos = _systemClock.CallStatic<long>("elapsedRealtimeNanos");
                Debug.Log(
                    "AndroidXRCameraProvider: paired still with exposure midpoint "
                        + ((pollTimeNanos - exposureMidpointNanos) / 1000000.0).ToString("F1")
                        + " ms before the poll"
                );

                return new CameraFrame
                {
                    ImageBytes = jpegBytes,
                    CameraTranslationUnityWorldFromCamera = headPosition + headRotation * _cameraPoseHeadFromCamera.position,
                    CameraRotationUnityWorldFromCamera = headRotation * _cameraPoseHeadFromCamera.rotation,
                };
            }

            public void Dispose()
            {
                _capture.Dispose();
                _systemClock.Dispose();
            }
        }

        public AndroidXRCameraProvider(PinholeCameraConfig cameraConfig, Pose cameraPoseHeadFromCamera = default)
        {
            // Accept the intrinsics and the camera pose in the head frame out of band because the Aura reports them through no API
            _cameraConfig = cameraConfig;
            _cameraPoseHeadFromCamera = cameraPoseHeadFromCamera;
        }

        public Observable<PinholeCameraConfig> CameraConfig() => Observable.Return(_cameraConfig);

        public Observable<CameraFrame> Frames(float intervalSeconds, bool useCameraPoseAnchoring = false)
        {
            return Observable
                .FromAsync(async cancellationToken => await OpenCapture(cancellationToken))
                .SelectMany(capture =>
                {
                    var stream = new StillCaptureStream(capture, _cameraPoseHeadFromCamera);
                    return Observable
                        .EveryUpdate(UnityFrameProvider.Update)
                        .Do(_ => stream.SampleHeadPose())
                        .ThrottleLast(TimeSpan.FromSeconds(intervalSeconds))
                        .Select(_ => stream.TryCaptureFrame())
                        .WhereNotNull()
                        .Do(onDispose: stream.Dispose);
                });
        }

        private async UniTask<JavaCapture> OpenCapture(CancellationToken cancellationToken)
        {
            Debug.Log("AndroidXRCameraProvider: open requested");

            if (Application.platform != RuntimePlatform.Android)
                throw new Exception("The Android XR camera provider only runs on Android");

            // No ARCore session runs on Android XR to trigger the camera permission prompt, so the provider requests it
            if (!Permission.HasUserAuthorizedPermission(Permission.Camera))
            {
                await UniTask.SwitchToMainThread();

                var request = new CameraPermissionRequest();
                Permission.RequestUserPermission(Permission.Camera, request.Callbacks);
                await request.Answered;
            }

            if (!Permission.HasUserAuthorizedPermission(Permission.Camera))
                throw new Exception("Camera permission is not granted");

            using var unityPlayer = new AndroidJavaClass("com.unity3d.player.UnityPlayer");
            Debug.Log("AndroidXRCameraProvider: unityPlayer class loaded");

            // Unity's JNI bridge hangs or returns null for object-returning calls from non-main threads on Android XR,
            // so every AndroidJavaObject call in the open path runs on the main thread
            using var activity = unityPlayer.GetStatic<AndroidJavaObject>("currentActivity");
            Debug.Log("AndroidXRCameraProvider: activity acquired");

            using var cameraManager = activity.Call<AndroidJavaObject>("getSystemService", "camera");
            Debug.Log("AndroidXRCameraProvider: cameraManager acquired");

            using var characteristicsClass = new AndroidJavaClass("android.hardware.camera2.CameraCharacteristics");
            using var lensFacingKey = characteristicsClass.GetStatic<AndroidJavaObject>("LENS_FACING");
            using var streamConfigurationMapKey = characteristicsClass.GetStatic<AndroidJavaObject>(
                "SCALER_STREAM_CONFIGURATION_MAP"
            );

            int lensFacingBack;
            using (var cameraMetadataClass = new AndroidJavaClass("android.hardware.camera2.CameraMetadata"))
                lensFacingBack = cameraMetadataClass.GetStatic<int>("LENS_FACING_BACK");

            int jpegFormat;
            using (var imageFormatClass = new AndroidJavaClass("android.graphics.ImageFormat"))
                jpegFormat = imageFormatClass.GetStatic<int>("JPEG");

            Debug.Log("AndroidXRCameraProvider: camera keys acquired");

            var cameraIds = cameraManager.Call<string[]>("getCameraIdList");
            Debug.Log("AndroidXRCameraProvider: cameraIds=" + string.Join(",", cameraIds));
            if (Array.IndexOf(cameraIds, WorldCameraId) < 0)
                throw new Exception(
                    "Camera2 does not list camera id \"" + WorldCameraId + "\" (the Aura world camera)"
                );

            using var characteristics = cameraManager.Call<AndroidJavaObject>("getCameraCharacteristics", WorldCameraId);
            Debug.Log("AndroidXRCameraProvider: characteristics acquired");

            using var facing = characteristics.Call<AndroidJavaObject>("get", lensFacingKey);

            if (facing == null || facing.Call<int>("intValue") != lensFacingBack)
                throw new Exception(
                    "Camera id \"" + WorldCameraId + "\" is not the LENS_FACING_BACK world camera"
                );

            Debug.Log("AndroidXRCameraProvider: lensFacing verified");

            int timestampSourceRealtime;
            using (var cameraMetadataClass = new AndroidJavaClass("android.hardware.camera2.CameraMetadata"))
                timestampSourceRealtime = cameraMetadataClass.GetStatic<int>("SENSOR_INFO_TIMESTAMP_SOURCE_REALTIME");

            using (var timestampSourceKey = characteristicsClass.GetStatic<AndroidJavaObject>("SENSOR_INFO_TIMESTAMP_SOURCE"))
            using (var timestampSource = characteristics.Call<AndroidJavaObject>("get", timestampSourceKey))
            {
                // A non-REALTIME source puts the sensor timestamps on an unknown clock, so the exposure pairing would be silently wrong
                if (timestampSource == null || timestampSource.Call<int>("intValue") != timestampSourceRealtime)
                    Debug.LogError(
                        "AndroidXRCameraProvider: the world camera does not report REALTIME sensor timestamps; still-to-pose pairing will be wrong"
                    );
            }

            Debug.Log("AndroidXRCameraProvider: timestampSource verified");

            VerifyStillSize(cameraManager, streamConfigurationMapKey, jpegFormat);

            Debug.Log("AndroidXRCameraProvider: stillSize verified");

            var capture = new AndroidJavaObject(
                CaptureClassName,
                cameraManager,
                WorldCameraId,
                _cameraConfig.Width,
                _cameraConfig.Height
            );

            try
            {
                capture.Call("start");
            }
            catch
            {
                try
                {
                    capture.Call("close");
                }
                catch
                {
                    // Swallow the close failure because teardown must not mask the original failure
                }
                finally
                {
                    capture.Dispose();
                }

                throw;
            }

            Debug.Log("AndroidXRCameraProvider: capture started");

            return new JavaCapture(capture);
        }

        private void VerifyStillSize(AndroidJavaObject cameraManager, AndroidJavaObject streamConfigurationMapKey, int jpegFormat)
        {
            var advertisedSizes = new List<string>();
            using (var characteristics = cameraManager.Call<AndroidJavaObject>("getCameraCharacteristics", WorldCameraId))
            using (var configurationMap = characteristics.Call<AndroidJavaObject>("get", streamConfigurationMapKey))
            {
                if (configurationMap == null)
                    throw new Exception("The world camera reports no stream configuration map");

                var sizes = configurationMap.Call<AndroidJavaObject[]>("getOutputSizes", jpegFormat);
                foreach (var size in sizes)
                {
                    using (size)
                    {
                        var width = size.Call<int>("getWidth");
                        var height = size.Call<int>("getHeight");
                        advertisedSizes.Add(width + "x" + height);
                        if (width == _cameraConfig.Width && height == _cameraConfig.Height)
                            return;
                    }
                }
            }

            throw new Exception(
                "The world camera advertises no JPEG still size at "
                    + _cameraConfig.Width
                    + "x"
                    + _cameraConfig.Height
                    + "; the advertised JPEG sizes are "
                    + string.Join(", ", advertisedSizes)
                    + ", so supply the out-of-band intrinsics for an advertised size"
            );
        }
    }
}
