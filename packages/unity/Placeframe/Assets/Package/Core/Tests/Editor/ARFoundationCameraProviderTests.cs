using System.Collections.Generic;
using System.IO;
using System.Reflection;
using NUnit.Framework;
using Placeframe.Core;
using Placeframe.Core.ARFoundation;
using PlaceframeApiClient.Model;
using UnityEngine;

namespace Placeframe.Core.Tests
{
    public class ARFoundationCameraProviderTests
    {
        [TestCase(ScreenOrientation.Portrait, CameraConfig.OrientationEnum.LEFTTOP)]
        [TestCase(ScreenOrientation.PortraitUpsideDown, CameraConfig.OrientationEnum.RIGHTBOTTOM)]
        [TestCase(ScreenOrientation.LandscapeLeft, CameraConfig.OrientationEnum.BOTTOMLEFT)]
        [TestCase(ScreenOrientation.LandscapeRight, CameraConfig.OrientationEnum.TOPRIGHT)]
        [TestCase(ScreenOrientation.AutoRotation, CameraConfig.OrientationEnum.LEFTTOP)]
        public void OrientationFor_MapsEachScreenOrientationToTheExifTagForTheDisplayFrame(
            ScreenOrientation screenOrientation,
            CameraConfig.OrientationEnum expected
        )
        {
            Assert.That(
                ARFoundationCameraProvider.OrientationFor(screenOrientation),
                Is.EqualTo(expected),
                "The reported orientation tag must follow the logical screen orientation"
            );
        }

        [Test]
        public void OrientationFor_CoversTheFourDefiniteOrientationsWithoutRepeatingATag()
        {
            var definiteOrientations = new[]
            {
                ScreenOrientation.Portrait,
                ScreenOrientation.PortraitUpsideDown,
                ScreenOrientation.LandscapeLeft,
                ScreenOrientation.LandscapeRight,
            };

            var tags = new HashSet<CameraConfig.OrientationEnum>();

            foreach (var screenOrientation in definiteOrientations)
                tags.Add(ARFoundationCameraProvider.OrientationFor(screenOrientation));

            Assert.That(tags, Has.Count.EqualTo(4), "Each definite screen orientation must carry its own EXIF tag");
        }

        [Test]
        public void CameraFrame_CarriesTheHeadPoseInUnityWorld()
        {
            var headTranslation = typeof(CameraFrame).GetField("HeadTranslationUnityWorld");
            var headRotation = typeof(CameraFrame).GetField("HeadRotationUnityWorld");

            Assert.That(headTranslation, Is.Not.Null, "CameraFrame must carry the head translation in Unity world at the image's capture instant");
            Assert.That(headTranslation.FieldType, Is.EqualTo(typeof(Vector3)), "The head translation field must be a Vector3 in Unity world");
            Assert.That(headRotation, Is.Not.Null, "CameraFrame must carry the head rotation in Unity world at the image's capture instant");
            Assert.That(headRotation.FieldType, Is.EqualTo(typeof(Quaternion)), "The head rotation field must be a Quaternion in Unity world");
        }

        [Test]
        public void HeadPoseBuffer_InterpolatesTheHeadPoseBetweenBracketingSamples()
        {
            var buffer = CreateHeadPoseBuffer();

            SampleHeadPose(buffer, 0, new Vector3(0f, 0f, 0f), Quaternion.identity);
            SampleHeadPose(buffer, 100000000L, new Vector3(10f, 0f, 0f), Quaternion.Euler(0f, 90f, 0f));

            Assert.That(
                TryGetHeadPoseAt(buffer, 50000000L, out var position, out var rotation),
                Is.True,
                "The buffer must bracket an instant between its two samples"
            );
            Assert.That(position.x, Is.EqualTo(5f).Within(0.0001f), "The interpolated position must sit halfway between the bracketing samples");
            Assert.That(
                Quaternion.Angle(rotation, Quaternion.Euler(0f, 45f, 0f)),
                Is.LessThan(0.1f),
                "The interpolated rotation must sit halfway between the bracketing samples"
            );
        }

        [Test]
        public void HeadPoseBuffer_ReturnsNoPoseOutsideTheBracketedRange()
        {
            var buffer = CreateHeadPoseBuffer();

            SampleHeadPose(buffer, 0, new Vector3(0f, 0f, 0f), Quaternion.identity);
            SampleHeadPose(buffer, 100000000L, new Vector3(10f, 0f, 0f), Quaternion.identity);

            Assert.That(TryGetHeadPoseAt(buffer, -1000L, out _, out _), Is.False, "No sample sits at or before an instant older than the oldest sample");
            Assert.That(TryGetHeadPoseAt(buffer, 100000000L, out _, out _), Is.False, "No sample sits after an instant at the newest sample");
            Assert.That(TryGetHeadPoseAt(buffer, 200000000L, out _, out _), Is.False, "No sample sits after an instant newer than the newest sample");
        }

        [Test]
        public void HeadPoseBuffer_ClearsHistoryWhenTheHeadPositionJumpsBeyondHeadMotion()
        {
            var buffer = CreateHeadPoseBuffer();

            SampleHeadPose(buffer, 0, new Vector3(0f, 0f, 0f), Quaternion.identity);
            SampleHeadPose(buffer, 100000000L, new Vector3(1f, 0f, 0f), Quaternion.identity);
            SampleHeadPose(buffer, 200000000L, new Vector3(1.001f, 0f, 0f), Quaternion.identity);
            SampleHeadPose(buffer, 300000000L, new Vector3(1.002f, 0f, 0f), Quaternion.identity);

            Assert.That(TryGetHeadPoseAt(buffer, 50000000L, out _, out _), Is.False, "The samples spanning the jump must never be interpolated across");
            Assert.That(
                TryGetHeadPoseAt(buffer, 250000000L, out var position, out _),
                Is.True,
                "The history refilled after the jump must bracket later instants"
            );
            Assert.That(position.x, Is.EqualTo(1.0015f).Within(0.0001f), "The post-jump interpolation must use only the post-jump samples");
        }

        [Test]
        public void HeadPoseBuffer_ClearsHistoryWhenTheHeadRotationJumpsBeyondHeadMotion()
        {
            var buffer = CreateHeadPoseBuffer();

            SampleHeadPose(buffer, 0, new Vector3(0f, 0f, 0f), Quaternion.identity);
            SampleHeadPose(buffer, 100000000L, new Vector3(0f, 0f, 0f), Quaternion.Euler(0f, 40f, 0f));
            SampleHeadPose(buffer, 200000000L, new Vector3(0f, 0f, 0f), Quaternion.Euler(0f, 42f, 0f));
            SampleHeadPose(buffer, 300000000L, new Vector3(0f, 0f, 0f), Quaternion.Euler(0f, 44f, 0f));

            Assert.That(
                TryGetHeadPoseAt(buffer, 50000000L, out _, out _),
                Is.False,
                "The samples spanning the rotation jump must never be interpolated across"
            );
            Assert.That(
                TryGetHeadPoseAt(buffer, 250000000L, out _, out var rotation),
                Is.True,
                "The history refilled after the jump must bracket later instants"
            );
            Assert.That(
                Quaternion.Angle(rotation, Quaternion.Euler(0f, 43f, 0f)),
                Is.LessThan(0.5f),
                "The post-jump interpolation must use only the post-jump samples"
            );
        }

        [Test]
        public void HeadPoseBuffer_RetainsOnlyTheLast512Samples()
        {
            var buffer = CreateHeadPoseBuffer();

            for (var sample = 0; sample < 600; sample++)
                SampleHeadPose(buffer, sample * 1000000L, new Vector3(sample * 0.001f, 0f, 0f), Quaternion.identity);

            Assert.That(TryGetHeadPoseAt(buffer, 87500000L, out _, out _), Is.False, "A sample evicted by the 512 capacity must no longer bracket any instant");
            Assert.That(TryGetHeadPoseAt(buffer, 88000000L, out var position, out _), Is.True, "The oldest sample the 512 capacity retains must still bracket");
            Assert.That(position.x, Is.EqualTo(0.088f).Within(0.0001f), "The retained sample must hold its own position at its own instant");
        }

        [Test]
        public void ProviderSource_PairsEachFrameWithTheHeadPoseAtTheFrameCaptureTimestamp()
        {
            var sourcePath = Path.Combine(Application.dataPath, "Package", "ARFoundation", "Runtime", "ARFoundationCameraProvider.cs");
            Assert.That(File.Exists(sourcePath), Is.True, "The ARFoundation package folder must hold Runtime/ARFoundationCameraProvider.cs");
            var source = File.ReadAllText(sourcePath);

            Assert.That(source, Does.Contain("timestampNs"), "The pairing must query the head pose history at the frame's own capture timestamp");
            Assert.That(source, Does.Contain("elapsedRealtimeNanos"), "The head pose samples must be stamped on the Android clock the frame timestamps share");
            Assert.That(
                source,
                Does.Contain("RuntimePlatform.Android"),
                "Only Android pairs at the frame capture timestamp, and the other platforms pair at event receipt"
            );
            Assert.That(source, Does.Contain("HeadTranslationUnityWorld"), "The frame must carry the paired head pose in its head fields");
            Assert.That(source, Does.Contain("HeadRotationUnityWorld"), "The frame must carry the paired head pose in its head fields");
        }

        private static object CreateHeadPoseBuffer()
        {
            var bufferType = typeof(ARFoundationCameraProvider).GetNestedType("HeadPoseBuffer", BindingFlags.NonPublic | BindingFlags.Public);
            Assert.That(bufferType, Is.Not.Null, "ARFoundationCameraProvider must hold a nested HeadPoseBuffer for capture-instant head pose pairing");
            var constructor = bufferType.GetConstructors(BindingFlags.Instance | BindingFlags.Public | BindingFlags.NonPublic)[0];
            return constructor.Invoke(new object[] { 512 });
        }

        private static void SampleHeadPose(object buffer, long timestampNanos, Vector3 position, Quaternion rotation)
        {
            buffer.GetType().GetMethod("Sample").Invoke(buffer, new object[] { timestampNanos, position, rotation });
        }

        private static bool TryGetHeadPoseAt(object buffer, long timestampNanos, out Vector3 position, out Quaternion rotation)
        {
            var arguments = new object[] { timestampNanos, default(Vector3), default(Quaternion) };
            var paired = (bool)buffer.GetType().GetMethod("TryGetPoseAt").Invoke(buffer, arguments);
            position = (Vector3)arguments[1];
            rotation = (Quaternion)arguments[2];
            return paired;
        }
    }
}
