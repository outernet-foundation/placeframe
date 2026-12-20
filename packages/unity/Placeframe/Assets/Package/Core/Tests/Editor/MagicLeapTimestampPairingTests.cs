using System;
using System.IO;
using NUnit.Framework;
using UnityEngine;

namespace Placeframe.Core.Tests
{
    public class MagicLeapTimestampPairingTests
    {
        [Test]
        public void NativeBindings_DeclareTheCVCameraFramePoseImports()
        {
            var source = ReadRuntimeSource("MagicLeapCameraNative.cs");

            Assert.That(
                source,
                Does.Contain("MLCVCameraTrackingCreate"),
                "The native bindings must create the CV camera tracker the frame-pose query needs"
            );
            Assert.That(
                source,
                Does.Contain("MLCVCameraTrackingDestroy"),
                "The native bindings must destroy the CV camera tracker on stop"
            );
            Assert.That(
                source,
                Does.Contain("MLHeadTrackingCreate"),
                "The native bindings must create the head tracker MLCVCameraGetFramePose takes as a handle"
            );
            Assert.That(
                source,
                Does.Contain("MLHeadTrackingDestroy"),
                "The native bindings must destroy the head tracker on stop"
            );
            Assert.That(
                source,
                Does.Contain("MLCVCameraGetFramePose"),
                "The native bindings must import MLCVCameraGetFramePose, the ML tracker's camera pose at a frame's own timestamp"
            );
        }

        [Test]
        public void WorldSpaceFeature_LocatesTheUnboundedSpaceAgainstTheAppSpace()
        {
            var source = ReadRuntimeSource("MagicLeapWorldSpaceFeature.cs");

            Assert.That(
                source,
                Does.Contain("XrReferenceSpaceType.UnboundedMsft"),
                "The feature must create the secondary unbounded reference space, because the ML C-API world origin aligns with it"
            );
            Assert.That(
                source,
                Does.Contain("xrLocateSpace"),
                "The feature must resolve xrLocateSpace to query the world-origin space"
            );
            Assert.That(
                source,
                Does.Contain("OnAppSpaceChange"),
                "The feature must capture the app's own reference space as the locate base space"
            );
            Assert.That(
                source,
                Does.Contain("ConvertMLTimeToSystemTime"),
                "The conversion chain must start from MLTime through the system monotonic clock"
            );
            Assert.That(
                source,
                Does.Contain("xrConvertTimespecTimeToTimeKHR"),
                "The locate must convert the frame MLTime to XrTime before querying; the ML2 runtime's two time domains differ by ~8.16 s"
            );
            Assert.That(
                source,
                Does.Contain("PositionValid"),
                "The locate must check the location validity flags before delivering a transform"
            );
            Assert.That(
                source,
                Does.Not.Contain("TrySetTrackingOriginMode"),
                "The feature must never switch the app's tracking origin; the operator banned the Unbounded origin"
            );
        }

        [Test]
        public void CaptureStart_FailsLoudlyWhenTheConfigurationIsMissing()
        {
            var source = ReadRuntimeSource("MagicLeapCameraCapture.cs");

            Assert.That(
                source,
                Does.Contain("EnablePerceptionSnapshots"),
                "Start must reject a missing perception snapshots setting instead of dropping frames in the callback"
            );
            Assert.That(
                source,
                Does.Contain("WorldOriginSpaceReady"),
                "Start must wait for the world-origin space and throw when the feature never comes up"
            );
        }

        [Test]
        public void CaptureCallback_PairsThePoseQueriesWithTheVcamTimestampInsideTheCallback()
        {
            var source = ReadRuntimeSource("MagicLeapCameraCapture.cs");

            var callbackIndex = source.IndexOf("OnVideoBufferAvailableCallback", StringComparison.Ordinal);
            var poseQueryIndex = source.IndexOf("MLCVCameraGetFramePose", StringComparison.Ordinal);
            var locateIndex = source.IndexOf("TryLocateWorldOriginInAppSpace", StringComparison.Ordinal);
            var copyIndex = source.IndexOf("Marshal.Copy", StringComparison.Ordinal);

            Assert.That(
                callbackIndex >= 0 && poseQueryIndex > callbackIndex && locateIndex > callbackIndex,
                Is.True,
                "The frame-pose query and the world-origin locate must run inside the video-buffer callback: the tracker caches a bounded set of poses and returns MLResult_PoseNotFound when queried late"
            );
            Assert.That(
                copyIndex < 0 || (poseQueryIndex < copyIndex && locateIndex < copyIndex),
                Is.True,
                "The pose query and the locate must run before the pixel copy so a failed pairing skips the copy"
            );
            Assert.That(
                source,
                Does.Contain("extra.VcamTimestamp"),
                "Both pairing queries must key on the frame's own VcamTimestamp, not on the polling instant"
            );
        }

        [Test]
        public void Provider_ComposesTheFramePoseThroughTheRigTransformAndNeverReadsTheHeadCamera()
        {
            var source = ReadRuntimeSource("MagicLeapCameraProvider.cs");

            Assert.That(
                source,
                Does.Contain("frame.cameraPoseMlWorld"),
                "The provider must build the CameraFrame pose from the pose paired in the capture callback, not from a pose read after encoding"
            );
            Assert.That(
                source,
                Does.Contain("CameraFloorOffsetObject"),
                "The provider must compose the app-space pose into Unity world through the XR Origin rig transform"
            );
            Assert.That(
                source,
                Does.Contain("SwitchToMainThread"),
                "The event fires on the camera callback thread, so the rig read must switch to the main thread first"
            );
            Assert.That(
                source,
                Does.Contain("SwitchToThreadPool"),
                "The encode and the localize chain must resume off the main thread after the rig read; main-thread residency drops render frames at the localize cadence"
            );
            Assert.That(
                source,
                Does.Not.Contain("Camera.main"),
                "Reading Camera.main after the encode reintroduces the pose-at-poll error the pairing exists to remove"
            );
        }

        [Test]
        public void Capture_GuardsThePixelBufferUntilTheEncodeReleasesIt()
        {
            var captureSource = ReadRuntimeSource("MagicLeapCameraCapture.cs");
            var providerSource = ReadRuntimeSource("MagicLeapCameraProvider.cs");

            Assert.That(
                captureSource,
                Does.Contain("pixelBufferBusy"),
                "The capture callback must hold the pixel buffer with a busy flag; a later callback overwriting it mid-encode tears the image"
            );
            Assert.That(
                captureSource,
                Does.Contain("public static void ReleaseFrameBuffer"),
                "The capture class must expose the release the encoder calls when it finished reading the buffer"
            );
            Assert.That(
                providerSource,
                Does.Contain("MagicLeapCamera.ReleaseFrameBuffer()"),
                "The encoder must release the pixel buffer after the encode, including on encode failure"
            );
            var releaseCallCount = providerSource
                .Split(new[] { "MagicLeapCamera.ReleaseFrameBuffer()" }, StringSplitOptions.None)
                .Length - 1;
            Assert.That(
                releaseCallCount,
                Is.GreaterThanOrEqualTo(2),
                "Every frame consumer must release the pixel buffer; the camera-config consumer reads only intrinsics and must release immediately, or the busy flag latches and no frame ever reaches the pipeline"
            );
        }

        [Test]
        public void Capture_LeavesVideoStabilizationDisabled()
        {
            var source = ReadRuntimeSource("MagicLeapCameraCapture.cs");

            Assert.That(
                source,
                Does.Contain("EnableVideoStab = false"),
                "Stabilization warps frames away from the camera's true geometry, so no rigid pose can match them"
            );
        }

        private static string ReadRuntimeSource(string fileName)
        {
            return File.ReadAllText(
                Path.Combine(Application.dataPath, "Package", "MagicLeap", "Runtime", fileName)
            );
        }
    }
}
