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
        private readonly Vector3 _cameraTranslationHeadFromCamera;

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

        public AndroidXRCameraProvider(
            PinholeCameraConfig cameraConfig,
            Vector3 cameraTranslationHeadFromCamera = default
        )
        {
            // Accept the intrinsics and the camera-to-head translation out of band because the Aura reports neither
            _cameraConfig = cameraConfig;
            _cameraTranslationHeadFromCamera = cameraTranslationHeadFromCamera;
        }

        public Observable<PinholeCameraConfig> CameraConfig() => Observable.Return(_cameraConfig);

        public Observable<CameraFrame> Frames(float intervalSeconds, bool useCameraPoseAnchoring = false)
        {
            return Observable
                .FromAsync(async cancellationToken => await OpenCapture(cancellationToken))
                .SelectMany(capture =>
                    Observable
                        .EveryUpdate(UnityFrameProvider.Update)
                        .ThrottleLast(TimeSpan.FromSeconds(intervalSeconds))
                        .Select(_ => TryCaptureFrame(capture, _cameraTranslationHeadFromCamera))
                        .WhereNotNull()
                        .Do(onDispose: capture.Dispose)
                );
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

        // The still poll stays on the main thread because Unity's JNI bridge returns null for object calls from other threads
        private static CameraFrame? TryCaptureFrame(JavaCapture capture, Vector3 cameraTranslationHeadFromCamera)
        {
            var jpegBytes = capture.TryTakeStill();
            if (jpegBytes == null)
                return null;

            var headCamera = Camera.main;
            if (headCamera == null)
                throw new Exception("The head camera is not available");

            return new CameraFrame
            {
                ImageBytes = jpegBytes,
                CameraTranslationUnityWorldFromCamera = headCamera.transform.position
                    + headCamera.transform.rotation * cameraTranslationHeadFromCamera,
                CameraRotationUnityWorldFromCamera = headCamera.transform.rotation,
            };
        }
    }
}
