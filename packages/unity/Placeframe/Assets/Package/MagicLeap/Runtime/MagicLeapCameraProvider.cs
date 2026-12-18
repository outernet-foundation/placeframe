#if OUTERNET_MAGIC_LEAP
using System;
using System.Threading;
using System.Threading.Tasks;
using Cysharp.Threading.Tasks;
using Placeframe.Core;
using PlaceframeApiClient.Model;
using R3;
using Unity.XR.CoreUtils;
using UnityEngine;
using Stopwatch = System.Diagnostics.Stopwatch;

namespace Placeframe.Core.MagicLeap
{
    public class MagicLeapCameraProvider : ICameraProvider
    {
        private static XROrigin xrOrigin;
        private static bool xrOriginMissingLogged;

        private TaskCompletionSource<PinholeCameraConfig> _configTaskCompletionSource =
            new TaskCompletionSource<PinholeCameraConfig>();

        public MagicLeapCameraProvider()
        {
            if (!MagicLeapCamera.initialized)
                MagicLeapCamera.Initialize();

            MagicLeapCamera
                .Start()
                .ContinueWith(() => MagicLeapCamera.onFrameReceived += CompleteCameraConfigTask)
                .Forget();
        }

        private void CompleteCameraConfigTask(MLFrameData data)
        {
            MagicLeapCamera.onFrameReceived -= CompleteCameraConfigTask;
            _configTaskCompletionSource.SetResult(
                new PinholeCameraConfig(
                    (int)data.intrinsics.Width,
                    (int)data.intrinsics.Height,
                    PinholeCameraConfig.OrientationEnum.BOTTOMLEFT,
                    data.intrinsics.FocalLength.X,
                    data.intrinsics.FocalLength.Y,
                    data.intrinsics.PrincipalPoint.X,
                    data.intrinsics.PrincipalPoint.Y
                )
            );
        }

        public Observable<PinholeCameraConfig> CameraConfig()
        {
            return Observable.FromAsync(async cancellationToken =>
            {
                cancellationToken.Register(() => _configTaskCompletionSource.TrySetCanceled(cancellationToken));
                return await _configTaskCompletionSource.Task;
            });
        }

        public Observable<CameraFrame> Frames(float intervalSeconds, bool useCameraPoseAnchoring = false)
        {
            MagicLeapCamera.EmitIntervalMilliseconds = (int)(intervalSeconds * 1000f);
            return Observable
                .FromEvent<MLFrameData>(
                    x => MagicLeapCamera.onFrameReceived += x,
                    x => MagicLeapCamera.onFrameReceived -= x
                )
                .SelectAwait(async (frame, cancellationToken) => await EncodeFrame(frame, cancellationToken))
                .WhereNotNull();
        }

        private static async UniTask<CameraFrame?> EncodeFrame(MLFrameData frame, CancellationToken cancellationToken)
        {
            await UniTask.SwitchToMainThread();

            if (xrOrigin == null)
                xrOrigin = UnityEngine.Object.FindFirstObjectByType<XROrigin>();

            if (xrOrigin == null)
            {
                if (!xrOriginMissingLogged)
                {
                    xrOriginMissingLogged = true;
                    Debug.LogError("MagicLeapCameraProvider: no XR Origin in the scene; the paired poses cannot reach Unity world");
                }
                return null;
            }

            UnityEngine.Transform rigTransform;
            if (xrOrigin.CameraFloorOffsetObject != null)
                rigTransform = xrOrigin.CameraFloorOffsetObject.transform;
            else if (xrOrigin.Origin != null)
                rigTransform = xrOrigin.Origin.transform;
            else
                rigTransform = xrOrigin.transform;

            var appSpaceFromMlWorld = frame.appSpaceFromMlWorld;
            var appSpacePosition =
                appSpaceFromMlWorld.position + appSpaceFromMlWorld.rotation * frame.cameraPoseMlWorld.position;
            var appSpaceRotation = appSpaceFromMlWorld.rotation * frame.cameraPoseMlWorld.rotation;

            byte[] jpgBytes;
            try
            {
                jpgBytes = await UniTask.RunOnThreadPool(
                    () =>
                        ImageConversion.EncodeArrayToJPG(
                            frame.imageBytes,
                            UnityEngine.Experimental.Rendering.GraphicsFormat.R8G8B8A8_UNorm,
                            frame.intrinsics.Width,
                            frame.intrinsics.Height,
                            0,
                            75
                        ),
                    cancellationToken: cancellationToken
                );
            }
            finally
            {
                MagicLeapCamera.ReleaseFrameBuffer();
            }

            if (jpgBytes == null || jpgBytes.Length == 0)
                throw new Exception("Image encoding failed");

            var millisecondsSincePairing =
                (Stopwatch.GetTimestamp() - frame.pairedAtStopwatchTicks) * 1000.0 / Stopwatch.Frequency;
            Debug.Log(
                "MagicLeapCameraProvider: encoded the pose-paired frame "
                    + millisecondsSincePairing.ToString("F1")
                    + " ms after pairing"
            );

            var rigRotation = rigTransform.rotation;
            return new CameraFrame()
            {
                ImageBytes = jpgBytes,
                CameraTranslationUnityWorldFromCamera = rigTransform.position + rigRotation * appSpacePosition,
                CameraRotationUnityWorldFromCamera = rigRotation * appSpaceRotation,
            };
        }
    }
}
#endif
