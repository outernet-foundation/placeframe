#if OUTERNET_MAGIC_LEAP
using System;
using System.Threading;
using System.Threading.Tasks;
using Cysharp.Threading.Tasks;
using Placeframe.Core;
using PlaceframeApiClient.Model;
using R3;
using UnityEngine;

namespace Placeframe.Core.MagicLeap
{
    public class MagicLeapCameraProvider : ICameraProvider
    {
        private TaskCompletionSource<CameraConfig> _configTaskCompletionSource = new TaskCompletionSource<CameraConfig>();

        public MagicLeapCameraProvider()
        {
            if (!MagicLeapCamera.initialized)
                MagicLeapCamera.Initialize();

            MagicLeapCamera.Start().ContinueWith(() => MagicLeapCamera.onFrameReceived += CompleteCameraConfigTask).Forget();
        }

        private void CompleteCameraConfigTask(MLFrameData data)
        {
            MagicLeapCamera.onFrameReceived -= CompleteCameraConfigTask;
            _configTaskCompletionSource.SetResult(
                new CameraConfig(
                    (int)data.intrinsics.Width,
                    (int)data.intrinsics.Height,
                    CameraConfig.OrientationEnum.BOTTOMLEFT,
                    data.intrinsics.FocalLength.X,
                    data.intrinsics.FocalLength.Y,
                    data.intrinsics.PrincipalPoint.X,
                    data.intrinsics.PrincipalPoint.Y
                )
            );
        }

        public Observable<CameraConfig> CameraConfig()
        {
            return Observable.FromAsync(async cancellationToken =>
            {
                cancellationToken.Register(() => _configTaskCompletionSource.TrySetCanceled(cancellationToken));
                return await _configTaskCompletionSource.Task;
            });
        }

        public Observable<CameraFrame> Frames(float intervalSeconds, bool useCameraPoseAnchoring = false)
        {
            return Observable
                .FromEvent<MLFrameData>(x => MagicLeapCamera.onFrameReceived += x, x => MagicLeapCamera.onFrameReceived -= x)
                // Read the head pose at the frame event, because a pose read after the JPEG encode mispairs the image
                .Select(PairHeadPose)
                .ThrottleLast(TimeSpan.FromSeconds(intervalSeconds))
                .SelectAwait(async (pairing, cancellationToken) => await CreateCameraFrame(pairing, cancellationToken));
        }

        private static (MLFrameData frame, Pose headPose) PairHeadPose(MLFrameData frame)
        {
            var cameraTransform = Camera.main.transform;
            Debug.Log("MagicLeapCameraProvider: pairing the head pose at the frame event, and the frame's VcamTimestamp is " + frame.vcamTimestamp);
            return (frame, new Pose(cameraTransform.position, cameraTransform.rotation));
        }

        private static async UniTask<CameraFrame> CreateCameraFrame((MLFrameData frame, Pose headPose) pairing, CancellationToken cancellationToken)
        {
            var jpgBytes = await UniTask.RunOnThreadPool(
                () =>
                    ImageConversion.EncodeArrayToJPG(
                        pairing.frame.imageBytes,
                        UnityEngine.Experimental.Rendering.GraphicsFormat.R8G8B8A8_UNorm,
                        pairing.frame.intrinsics.Width,
                        pairing.frame.intrinsics.Height,
                        0,
                        75
                    ),
                cancellationToken: cancellationToken
            );

            return new CameraFrame()
            {
                ImageBytes = jpgBytes,
                CameraTranslationUnityWorldFromCamera = pairing.headPose.position,
                CameraRotationUnityWorldFromCamera = pairing.headPose.rotation,
                HeadTranslationUnityWorld = pairing.headPose.position,
                HeadRotationUnityWorld = pairing.headPose.rotation,
            };
        }
    }
}
#endif
