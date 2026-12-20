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

            var pinholeCameraConfig = new PinholeCameraConfig(
                (int)data.intrinsics.Width,
                (int)data.intrinsics.Height,
                PinholeCameraConfig.OrientationEnum.BOTTOMLEFT,
                data.intrinsics.FocalLength.X,
                data.intrinsics.FocalLength.Y,
                data.intrinsics.PrincipalPoint.X,
                data.intrinsics.PrincipalPoint.Y
            );

            MagicLeapCamera.ReleaseFrameBuffer();

            Debug.Log(
                "MagicLeapCameraProvider: first paired frame arrived; camera config completed; width="
                    + data.intrinsics.Width
                    + " height="
                    + data.intrinsics.Height
                    + " focalX="
                    + data.intrinsics.FocalLength.X
                    + " focalY="
                    + data.intrinsics.FocalLength.Y
            );
            _configTaskCompletionSource.SetResult(pinholeCameraConfig);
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
                .FromEvent<MLFrameData>(subscriber => AddFrameSubscriber(subscriber), subscriber => RemoveFrameSubscriber(subscriber))
                .SelectAwait(async (frame, cancellationToken) => await EncodeFrame(frame, cancellationToken))
                .WhereNotNull();
        }

        private static void AddFrameSubscriber(Action<MLFrameData> subscriber)
        {
            Debug.Log("MagicLeapCameraProvider: frame pipeline subscribed");
            MagicLeapCamera.onFrameReceived += subscriber;
        }

        private static void RemoveFrameSubscriber(Action<MLFrameData> subscriber)
        {
            Debug.Log("MagicLeapCameraProvider: frame pipeline unsubscribed");
            MagicLeapCamera.onFrameReceived -= subscriber;
        }

        private static async UniTask<CameraFrame?> EncodeFrame(MLFrameData frame, CancellationToken cancellationToken)
        {
            // The rig read needs the main thread; everything after runs on the threadpool so the localize
            // chain (response handling, measurement logging, transform publish) never resumes on the main thread
            Pose rigPose;
            await UniTask.SwitchToMainThread();
            if (!TryReadRigPose(out rigPose))
                return null;
            await UniTask.SwitchToThreadPool();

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

            return new CameraFrame()
            {
                ImageBytes = jpgBytes,
                CameraTranslationUnityWorldFromCamera = rigPose.position + rigPose.rotation * appSpacePosition,
                CameraRotationUnityWorldFromCamera = rigPose.rotation * appSpaceRotation,
            };
        }

        private static bool TryReadRigPose(out Pose rigPose)
        {
            if (xrOrigin == null)
                xrOrigin = UnityEngine.Object.FindFirstObjectByType<XROrigin>();

            if (xrOrigin == null)
            {
                if (!xrOriginMissingLogged)
                {
                    xrOriginMissingLogged = true;
                    Debug.LogError("MagicLeapCameraProvider: no XR Origin in the scene; the paired poses cannot reach Unity world");
                }
                rigPose = default;
                return false;
            }

            UnityEngine.Transform rigTransform;
            if (xrOrigin.CameraFloorOffsetObject != null)
                rigTransform = xrOrigin.CameraFloorOffsetObject.transform;
            else if (xrOrigin.Origin != null)
                rigTransform = xrOrigin.Origin.transform;
            else
                rigTransform = xrOrigin.transform;

            rigPose = new Pose(rigTransform.position, rigTransform.rotation);
            return true;
        }
    }
}
#endif
