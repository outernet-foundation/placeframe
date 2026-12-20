#if OUTERNET_MAGIC_LEAP
#pragma warning disable CS0618
using System;
using System.Collections.Generic;
using System.Runtime.InteropServices;
using System.Threading;
using AOT;
using Cysharp.Threading.Tasks;
using MagicLeap.OpenXR.Features;
using UnityEngine;
using UnityEngine.XR.MagicLeap;
using UnityEngine.XR.MagicLeap.Native;
using UnityEngine.XR.OpenXR;
using Stopwatch = System.Diagnostics.Stopwatch;
using static Placeframe.Core.MagicLeap.NativeBindings;

namespace Placeframe.Core.MagicLeap
{
    public struct MLFrameData
    {
        public byte[] imageBytes;
        public MLCameraIntrinsicCalibrationParameters intrinsics;
        public Pose cameraPoseMlWorld;
        public Pose appSpaceFromMlWorld;
        public long pairedAtStopwatchTicks;
    }

    public static class MagicLeapCamera
    {
        public static bool initialized { get; private set; }
        private static bool permissionGranted = false;
        private static readonly MLPermissions.Callbacks permissionCallbacks = new MLPermissions.Callbacks();
        private static ulong nativeHandle = ulong.MaxValue;
        private static ulong cvCameraHandle = MagicLeapNativeBindings.InvalidHandle;
        private static ulong headTrackingHandle = MagicLeapNativeBindings.InvalidHandle;
        private static byte[] pixelBuffer;
        public static volatile int EmitIntervalMilliseconds = 1000;
        private static volatile bool pixelBufferBusy;
        private static long lastEmissionTicks;
        private static long pixelBufferBusySinceTicks;
        private static string frameFlowReason = "";
        private static int frameFlowCount;
        private static long frameFlowNextLogTicks;

        private static MLCameraDeviceAvailabilityStatusCallbacks deviceAvailabilityStatusCallbacks = new()
        {
            Version = 1u,
            OnDeviceAvailable = OnDeviceAvailable,
            OnDeviceUnavailable = OnDeviceUnavailable,
        };

        private static MLCameraCaptureCallbacks captureCallbacks = new()
        {
            Version = 1u,
            OnCaptureFailed = OnCaptureFailedCallback,
            OnCaptureAborted = OnCaptureAbortedCallback,
            OnCaptureCompleted = OnCaptureCompletedCallback,
            OnImageBufferAvailable = OnImageBufferAvailableCallback,
            OnVideoBufferAvailable = OnVideoBufferAvailableCallback,
            OnPreviewBufferAvailable = OnPreviewBufferAvailableCallback,
        };

        private static MLCameraDeviceStatusCallbacks deviceStatusCallbacks = new()
        {
            Version = 1u,
            OnDeviceStreaming = OnDeviceStreamingCallback,
            OnDeviceIdle = OnDeviceIdleCallback,
            OnDeviceDisconnected = OnDeviceDisconnectedCallback,
            OnDeviceError = OnDeviceErrorCallback,
        };

        private static MLCameraConnectContext connectContext = new()
        {
            Version = 1u,
            CamId = Identifier.CV,
            Flags = ConnectFlag.CamOnly,

            // Stabilization warps frames away from the camera's true geometry, so no rigid pose can match them
            EnableVideoStab = false,

            // We don't use this, but omitting it will result in MLCameraPrepareCapture failing
            MrInfo = new()
            {
                MrQuality = MRQuality._1440x1080,
                MrBlendType = MRBlendType.Additive,
                FrameRate = CaptureFrameRate._15FPS,
            },
        };

        private static MLCameraCaptureConfig captureConfig = new()
        {
            Version = 1u,
            CaptureFrameRate = CaptureFrameRate._15FPS,
            NumStreams = 1,

            // The native API will return an "invalid param" error if there is only one element in this array
            StreamConfig = new MLCameraCaptureStreamConfig[2]
            {
                new()
                {
                    CaptureType = CaptureType.Video,
                    Width = 3840,
                    Height = 2160,
                    OutputFormat = OutputFormat.RGBA_8888,
                    MediaRecorderSurfaceHandle = ulong.MaxValue,
                },
                default,
            },
        };

        public static event Action<MLFrameData> onFrameReceived;

        public static void Initialize()
        {
            permissionCallbacks.OnPermissionGranted += (string permission) =>
            {
                if (permission != MLPermission.Camera)
                    return;

                if (MLPermissions.CheckPermission(MLPermission.Camera).IsOk)
                {
                    // Log.Info(LogGroup.Permissions, "Magic Leap Camera Permission Granted");
                    Debug.Log("Magic Leap Camera Permission Granted");
                    permissionGranted = true;
                }
                else
                {
                    // Log.Warn(LogGroup.Permissions, "Magic Leap Camera Permission Denied");
                    Debug.LogWarning("Magic Leap Camera Permission Denied");
                    permissionGranted = false;
                }
            };

            MLPermissions.RequestPermission(MLPermission.Camera, permissionCallbacks);
        }

        public static async UniTask Start()
        {
            var magicLeapFeature = OpenXRSettings.Instance.GetFeature<MagicLeapFeature>();
            if (magicLeapFeature?.EnablePerceptionSnapshots != true)
                throw new Exception(
                    "Enable the perception snapshots setting on the Magic Leap 2 Support OpenXR feature;"
                        + " the camera frame poses stay stale without it"
                );

            var waitDeadlineTicks = Stopwatch.GetTimestamp() + 10L * Stopwatch.Frequency;
            while (!MagicLeapWorldSpaceFeature.WorldOriginSpaceReady)
            {
                if (Stopwatch.GetTimestamp() > waitDeadlineTicks)
                    throw new Exception(
                        "The "
                            + MagicLeapWorldSpaceFeature.FeatureId
                            + " OpenXR feature did not locate the ML world origin; enable it in the OpenXR settings"
                    );
                await UniTask.Delay(100);
            }

            if (!permissionGranted)
            {
                Debug.LogWarning("Magic Leap Camera Permmission not granted yet?");
                // Log.Warn(LogGroup.MagicLeapCamera, "Magic Leap Camera Permission not granted yet?");
            }

            await UniTask.WaitUntil(() => permissionGranted);

            Check(MLCameraInit(ref deviceAvailabilityStatusCallbacks, IntPtr.Zero), "MLCameraInit");

            await UniTask.WaitUntil(() =>
            {
                MLResult.Code code = MLCameraGetDeviceAvailabilityStatus(Identifier.CV, out bool deviceAvailable);
                return code == 0 && deviceAvailable;
            });

            Check(MLCameraConnect(ref connectContext, out nativeHandle), "MLCameraConnect");
            Check(
                MLCameraSetCaptureCallbacks(nativeHandle, ref captureCallbacks, IntPtr.Zero),
                "MLCameraSetCaptureCallbacks"
            );
            Check(
                MLCameraSetDeviceStatusCallbacks(nativeHandle, ref deviceStatusCallbacks, IntPtr.Zero),
                "MLCameraSetDeviceStatusCallbacks"
            );
            Check(MLCVCameraTrackingCreate(out cvCameraHandle), "MLCVCameraTrackingCreate");
            Check(MLHeadTrackingCreate(out headTrackingHandle), "MLHeadTrackingCreate");
            Check(MLCameraPrepareCapture(nativeHandle, ref captureConfig, out var _), "MLCameraPrepareCapture");
            Check(MLCameraPreCaptureAEAWB(nativeHandle), "MLCameraPreCaptureAEAWB");

            await UniTask.NextFrame(); // Omitting this will result in a crash, couldn't figure out a callback to wait for instead

            Check(MLCameraCaptureVideoStart(nativeHandle), "MLCameraCaptureVideoStart");
        }

        public static void Stop()
        {
            Check(MLCameraCaptureVideoStop(nativeHandle), "MLCameraCaptureVideoStop");
            Check(MLCameraDisconnect(nativeHandle), "MLCameraDisconnect");
            MLCVCameraTrackingDestroy(cvCameraHandle);
            MLHeadTrackingDestroy(headTrackingHandle);
            cvCameraHandle = MagicLeapNativeBindings.InvalidHandle;
            headTrackingHandle = MagicLeapNativeBindings.InvalidHandle;
        }

        [MonoPInvokeCallback(typeof(MLCameraCaptureCallbacks.OnVideoBufferAvailableDelegate))]
        public static void OnVideoBufferAvailableCallback(
            ref MLCameraOutput output,
            ulong _,
            ref MLCameraResultExtras extra,
            IntPtr __
        )
        {
            if (extra.Intrinsics == IntPtr.Zero || onFrameReceived == null)
            {
                TraceFrameFlow(
                    extra.Intrinsics == IntPtr.Zero
                        ? "no intrinsics in the callback result"
                        : "no subscriber on the frame event",
                    ""
                );
                return;
            }

            // The tracker caches a bounded pose set, so the pose query must run inside this callback
            var framePose = MagicLeapNativeBindings.MLTransform.Identity();
            var poseResult = MLCVCameraGetFramePose(
                cvCameraHandle,
                headTrackingHandle,
                CVCameraID.ColorCamera,
                extra.VcamTimestamp,
                ref framePose
            );
            if (poseResult != MLResult.Code.Ok)
            {
                MLTime.ConvertMLTimeToSystemTime(extra.VcamTimestamp, out var frameSystemTimeNanos);
                TraceFrameFlow(
                    "pose query failed: " + MLResult.CodeToString(poseResult),
                    "vcamTimestamp="
                        + extra.VcamTimestamp
                        + " frameSystemTimeNanos="
                        + frameSystemTimeNanos
                        + " frameAgeMs="
                        + (Stopwatch.GetTimestamp() * 1000.0 / Stopwatch.Frequency - frameSystemTimeNanos / 1000000.0)
                            .ToString("F1")
                );
                return;
            }

            // The locate still keys on the frame's own MLTime; the feature converts it to XrTime before the query
            if (
                !MagicLeapWorldSpaceFeature.TryLocateWorldOriginInAppSpace(
                    extra.VcamTimestamp,
                    out var appSpaceFromMlWorld,
                    out var locateFailure
                )
            )
            {
                TraceFrameFlow("world origin locate failed: " + locateFailure, "vcamTimestamp=" + extra.VcamTimestamp);
                return;
            }

            if (pixelBufferBusy)
            {
                TraceFrameFlow(
                    "pixel buffer busy",
                    "busyMs="
                        + ((Stopwatch.GetTimestamp() - pixelBufferBusySinceTicks) * 1000.0 / Stopwatch.Frequency)
                            .ToString("F1")
                );
                return;
            }

            var nowTicks = Stopwatch.GetTimestamp();
            if ((nowTicks - lastEmissionTicks) * 1000L < (long)EmitIntervalMilliseconds * Stopwatch.Frequency)
                return;
            lastEmissionTicks = nowTicks;
            Debug.Log("MagicLeapCamera: emitting a frame; vcamTimestamp=" + extra.VcamTimestamp);

            var mLCameraIntrinsicCalibrationParameters = Marshal.PtrToStructure<MLCameraIntrinsicCalibrationParameters>(
                extra.Intrinsics
            );

            IntPtr data = output.Planes[0].Data;
            int width = (int)output.Planes[0].Width;
            int height = (int)output.Planes[0].Height;
            int pixelStride = (int)output.Planes[0].PixelsStride;
            int size = width * height * pixelStride;

            if (pixelBuffer is null || pixelBuffer.Length != size)
                pixelBuffer = new byte[size];

            Marshal.Copy(data, pixelBuffer, 0, size);

            pixelBufferBusy = true;
            pixelBufferBusySinceTicks = Stopwatch.GetTimestamp();

            onFrameReceived?.Invoke(
                new MLFrameData()
                {
                    imageBytes = pixelBuffer,
                    intrinsics = mLCameraIntrinsicCalibrationParameters,
                    cameraPoseMlWorld = new Pose(MLConvert.ToUnity(framePose.Position), MLConvert.ToUnity(framePose.Rotation)),
                    appSpaceFromMlWorld = appSpaceFromMlWorld,
                    pairedAtStopwatchTicks = Stopwatch.GetTimestamp(),
                }
            );
        }

        public static void ReleaseFrameBuffer()
        {
            pixelBufferBusy = false;
        }

        private static void TraceFrameFlow(string reason, string detail)
        {
            var nowTicks = Stopwatch.GetTimestamp();

            if (reason != frameFlowReason)
            {
                Debug.Log("MagicLeapCamera: frame flow: " + reason + (detail.Length == 0 ? "" : "; " + detail));
                frameFlowReason = reason;
                frameFlowCount = 0;
                frameFlowNextLogTicks = nowTicks + Stopwatch.Frequency;
                return;
            }

            frameFlowCount++;
            if (nowTicks < frameFlowNextLogTicks)
                return;

            Debug.Log(
                "MagicLeapCamera: frame flow: " + reason + " x" + frameFlowCount + (detail.Length == 0 ? "" : "; " + detail)
            );
            frameFlowCount = 0;
            frameFlowNextLogTicks = nowTicks + Stopwatch.Frequency;
        }

        static void Check(MLResult.Code code, string functionName)
        {
            if (code != 0)
                throw new Exception($"{functionName} errored: {MLResult.CodeToString(code)}");
        }

        [MonoPInvokeCallback(typeof(MLCameraDeviceAvailabilityStatusCallbacks.DeviceAvailabilityStatusDelegate))]
        public static void OnDeviceAvailable(ref MLCameraDeviceAvailabilityInfo _)
        {
            Debug.Log("Magic Leap Camera Device Available");
            // Log.Info(LogGroup.MagicLeapCamera, "Magic Leap Camera Device Available");
        }

        [MonoPInvokeCallback(typeof(MLCameraDeviceAvailabilityStatusCallbacks.DeviceAvailabilityStatusDelegate))]
        public static void OnDeviceUnavailable(ref MLCameraDeviceAvailabilityInfo _)
        {
            Debug.LogWarning("Magic Leap Camera Device Unavailable");
            // Log.Warn(LogGroup.MagicLeapCamera, "Magic Leap Camera Device Unavailable");
        }

        [MonoPInvokeCallback(typeof(MLCameraCaptureCallbacks.OnCaptureFailedDelegate))]
        public static void OnCaptureFailedCallback(ref MLCameraResultExtras _, IntPtr __)
        {
            Debug.LogError("Magic Leap Camera Capture Failed");
            // Log.Error(LogGroup.MagicLeapCamera, "Magic Leap Camera Capture Failed");
        }

        [MonoPInvokeCallback(typeof(MLCameraCaptureCallbacks.OnCaptureAbortedDelegate))]
        public static void OnCaptureAbortedCallback(IntPtr _)
        {
            Debug.LogError("Magic Leap Camera Capture Aborted");
            // Log.Error(LogGroup.MagicLeapCamera, "Magic Leap Camera Capture Aborted");
        }

        [MonoPInvokeCallback(typeof(MLCameraCaptureCallbacks.OnCaptureCompletedDelegate))]
        public static void OnCaptureCompletedCallback(ulong _, ref MLCameraResultExtras __, IntPtr ___)
        {
            // Log.Trace(LogGroup.MagicLeapCamera, "Magic Leap Camera Capture Completed");
        }

        [MonoPInvokeCallback(typeof(MLCameraCaptureCallbacks.OnImageBufferAvailableDelegate))]
        public static void OnImageBufferAvailableCallback(
            ref MLCameraOutput _,
            ulong __,
            ref MLCameraResultExtras ___,
            IntPtr ____
        )
        {
            Debug.LogError("Magic Leap Camera Image Buffer Available");
            // Log.Error(LogGroup.MagicLeapCamera, "Magic Leap Camera Image Buffer Available");
        }

        [MonoPInvokeCallback(typeof(MLCameraCaptureCallbacks.OnPreviewBufferAvailableDelegate))]
        public static void OnPreviewBufferAvailableCallback(
            ulong _,
            ulong __,
            ref MLCameraResultExtras ___,
            IntPtr ____
        )
        {
            Debug.LogError("Magic Leap Camera Preview Buffer Available");
            // Log.Error(LogGroup.MagicLeapCamera, "Magic Leap Camera Preview Buffer Available");
        }

        [MonoPInvokeCallback(typeof(MLCameraDeviceStatusCallbacks.OnDeviceStreamingDelegate))]
        public static void OnDeviceStreamingCallback(IntPtr _)
        {
            Debug.Log("Magic Leap Camera Device Streaming");
            // Log.Info(LogGroup.MagicLeapCamera, "Magic Leap Camera Device Streaming");
        }

        [MonoPInvokeCallback(typeof(MLCameraDeviceStatusCallbacks.OnDeviceIdleDelegate))]
        public static void OnDeviceIdleCallback(IntPtr _)
        {
            Debug.Log("Magic Leap Camera Device Idle");
            // Log.Info(LogGroup.MagicLeapCamera, "Magic Leap Camera Device Idle");
        }

        [MonoPInvokeCallback(typeof(MLCameraDeviceStatusCallbacks.OnDeviceDisconnectedDelegate))]
        public static void OnDeviceDisconnectedCallback(DisconnectReason disconnectReason, IntPtr __)
        {
            Debug.LogWarning($"Magic Leap Camera Device Disconnected: {disconnectReason}");
            // Log.Warn(LogGroup.MagicLeapCamera, $"Magic Leap Camera Device Disconnected: {disconnectReason}");

            // async UniTask Reconnect()
            // {
            //     await UniTask.SwitchToMainThread();
            //     await UniTask.WaitForSeconds(1);

            //     Log.Info(LogGroup.MagicLeapCamera, "Reconnecting Magic Leap Camera");
            //     await StartCameraCapture();
            // }

            // UniTask
            //     .Create(Reconnect)
            //     .Forget();
        }

        [MonoPInvokeCallback(typeof(MLCameraDeviceStatusCallbacks.OnDeviceErrorDelegate))]
        public static void OnDeviceErrorCallback(ErrorType errorType, IntPtr __)
        {
            Debug.LogWarning($"Magic Leap Camera Device Error: {errorType}");
            // Log.Warn(LogGroup.MagicLeapCamera, $"Magic Leap Camera Device Error: {errorType}");
        }
    }
}
#endif
