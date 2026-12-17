using System;
using R3;
using UnityEngine;
using CameraConfig = PlaceframeApiClient.Model.CameraConfig;

namespace Placeframe.Core
{
    public struct CameraFrame
    {
        public byte[] ImageBytes;
        public Vector3 CameraTranslationUnityWorldFromCamera;
        public Quaternion CameraRotationUnityWorldFromCamera;
    }

    public interface ICameraProvider
    {
        Observable<CameraConfig> CameraConfig();
        Observable<CameraFrame> Frames(float intervalSeconds, bool useCameraPoseAnchoring = false);
    }

    public class NoOpCameraProvider : ICameraProvider
    {
        public Observable<CameraConfig> CameraConfig() => Observable.Empty<CameraConfig>();

        public Observable<CameraFrame> Frames(float intervalSeconds, bool useCameraPoseAnchoring = false) => Observable.Empty<CameraFrame>();
    }
}
