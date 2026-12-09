using System;
using System.Collections.Generic;
using System.Threading;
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

        // Outlast auto-exposure convergence between localization ticks
        private const long StillCaptureTimeoutMilliseconds = 5000;

        private readonly PinholeCameraConfig _cameraConfig;

        private sealed class JavaCapture : IDisposable
        {
            private readonly AndroidJavaObject _capture;

            public JavaCapture(AndroidJavaObject capture)
            {
                _capture = capture;
            }

            public byte[] CaptureStill()
            {
                return _capture.Call<byte[]>("captureStill", StillCaptureTimeoutMilliseconds);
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

        public AndroidXRCameraProvider(PinholeCameraConfig cameraConfig)
        {
            // Accept the intrinsics out of band because the Aura reports no LENS_INTRINSIC_CALIBRATION
            _cameraConfig = cameraConfig;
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
                        .SelectAwait(
                            async (_, cancellationToken) => await CaptureFrame(capture, cancellationToken),

                            // Serialize the stills through Drop because the ImageReader must not be re-entered
                            AwaitOperation.Drop
                        )
                        .Do(onDispose: capture.Dispose)
                );
        }

        private async UniTask<JavaCapture> OpenCapture(CancellationToken cancellationToken)
        {
            if (Application.platform != RuntimePlatform.Android)
                throw new Exception("The Android XR camera provider only runs on Android");

            // Check the camera permission because no ARCore session runs on Android XR to trigger the prompt
            if (!Permission.HasUserAuthorizedPermission(Permission.Camera))
                throw new Exception("Camera permission is not granted");

            using (var unityPlayer = new AndroidJavaClass("com.unity3d.player.UnityPlayer"))
            using (var activity = unityPlayer.GetStatic<AndroidJavaObject>("currentActivity"))
            using (var cameraManager = activity.Call<AndroidJavaObject>("getSystemService", "camera"))
            {
                var cameraIds = cameraManager.Call<string[]>("getCameraIdList");
                if (Array.IndexOf(cameraIds, WorldCameraId) < 0)
                    throw new Exception(
                        "Camera2 does not list camera id \"" + WorldCameraId + "\" (the Aura world camera)"
                    );

                using (var characteristics = cameraManager.Call<AndroidJavaObject>("getCameraCharacteristics", WorldCameraId))
                using (var characteristicsClass = new AndroidJavaClass("android.hardware.camera2.CameraCharacteristics"))
                using (var lensFacingKey = characteristicsClass.GetStatic<AndroidJavaObject>("LENS_FACING"))
                using (var facing = characteristics.Call<AndroidJavaObject>("get", lensFacingKey))
                {
                    int lensFacingBack;
                    using (var cameraMetadataClass = new AndroidJavaClass("android.hardware.camera2.CameraMetadata"))
                        lensFacingBack = cameraMetadataClass.GetStatic<int>("LENS_FACING_BACK");

                    if (facing == null || facing.Call<int>("intValue") != lensFacingBack)
                        throw new Exception(
                            "Camera id \"" + WorldCameraId + "\" is not the LENS_FACING_BACK world camera"
                        );
                }

                VerifyStillSize(cameraManager);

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

                return new JavaCapture(capture);
            }
        }

        private void VerifyStillSize(AndroidJavaObject cameraManager)
        {
            var advertisedSizes = new List<string>();
            using (var characteristics = cameraManager.Call<AndroidJavaObject>("getCameraCharacteristics", WorldCameraId))
            using (var characteristicsClass = new AndroidJavaClass("android.hardware.camera2.CameraCharacteristics"))
            using (var mapKey = characteristicsClass.GetStatic<AndroidJavaObject>("SCALER_STREAM_CONFIGURATION_MAP"))
            using (var configurationMap = characteristics.Call<AndroidJavaObject>("get", mapKey))
            {
                if (configurationMap == null)
                    throw new Exception("The world camera reports no stream configuration map");

                int jpegFormat;
                using (var imageFormatClass = new AndroidJavaClass("android.graphics.ImageFormat"))
                    jpegFormat = imageFormatClass.GetStatic<int>("JPEG");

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

        private static async UniTask<CameraFrame> CaptureFrame(JavaCapture capture, CancellationToken cancellationToken)
        {
            // Run the blocking capture on the thread pool and take the camera's JPEG as delivered
            var jpegBytes = await UniTask.RunOnThreadPool(
                () => capture.CaptureStill(),
                cancellationToken: cancellationToken
            );

            // Get the head pose at the moment of delivery on the main thread
            await UniTask.SwitchToMainThread(cancellationToken);

            var headCamera = Camera.main;
            if (headCamera == null)
                throw new Exception("The head camera is not available");

            return new CameraFrame
            {
                ImageBytes = jpegBytes,
                CameraTranslationUnityWorldFromCamera = headCamera.transform.position,
                CameraRotationUnityWorldFromCamera = headCamera.transform.rotation,
            };
        }
    }
}
