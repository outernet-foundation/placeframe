using System;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Threading;
using NUnit.Framework;
using Placeframe.Core;
using PlaceframeApiClient.Model;
using R3;
using UnityEngine;

namespace Placeframe.Core.Tests
{
    public class AndroidXRCameraProviderTests
    {
        [Test]
        public void AndroidXRCameraProvider_IsCompiledIntoTheHarnessAndImplementsICameraProvider()
        {
            var type = FindAndroidXRCameraProviderType();

            Assert.That(type, Is.Not.Null, "AndroidXRCameraProvider must be compiled into the harness together with the package");
            Assert.That(typeof(ICameraProvider).IsAssignableFrom(type), Is.True, "AndroidXRCameraProvider must implement Placeframe.Core.ICameraProvider");
        }

        [Test]
        public void CameraConfig_EmitsTheCameraConfigSuppliedAtConstruction()
        {
            var type = FindAndroidXRCameraProviderType();
            Assert.That(type, Is.Not.Null, "AndroidXRCameraProvider must be compiled into the harness together with the package");

            var supplied = new CameraConfig(3088, 2320, CameraConfig.OrientationEnum.BOTTOMLEFT, 1523.4, 1524.6, 1544.2, 1161.7);
            var provider = ConstructProvider(type, supplied);

            CameraConfig observed = null;
            Exception failure = null;
            var finished = new ManualResetEventSlim(false);

            void ObserveValue(CameraConfig value)
            {
                observed = value;
                finished.Set();
            }

            void ObserveError(Exception error)
            {
                failure = error;
                finished.Set();
            }

            void ObserveResult(Result result)
            {
                if (result.IsFailure && failure == null)
                    failure = result.Exception;
                finished.Set();
            }

            using (provider.CameraConfig().Subscribe(ObserveValue, ObserveError, ObserveResult))
            {
                Assert.That(
                    finished.Wait(TimeSpan.FromSeconds(10)),
                    Is.True,
                    "CameraConfig must emit without the Android camera: the intrinsics are supplied at construction"
                        + " because the Aura reports no LENS_INTRINSIC_CALIBRATION, and StartLocalizing subscribes"
                        + " Frames behind CameraConfig, so the config must be emitted before Frames serves the"
                        + " localization loop"
                );
            }

            Assert.That(failure, Is.Null, "CameraConfig failed: " + failure);
            Assert.That(observed, Is.Not.Null, "CameraConfig completed without emitting the supplied CameraConfig");
            AssertThatConfigsMatch(supplied, observed);
        }

        [Test]
        public void ProviderSource_CapturesTheWorldCameraThroughAndroidCamera2AsJpegWithCameraMainPose()
        {
            var sourcePath = Path.Combine(Application.dataPath, "Package", "AndroidXR", "Runtime", "AndroidXRCameraProvider.cs");
            Assert.That(File.Exists(sourcePath), Is.True, "The AndroidXR package folder must hold Runtime/AndroidXRCameraProvider.cs");
            var source = File.ReadAllText(sourcePath);

            Assert.That(source, Does.Contain("android.hardware.camera2"), "Frames must capture the Aura world camera through Android Camera2");
            Assert.That(source, Does.Contain("\"0\""), "Frames must open the Aura world camera by its Camera2 camera id \"0\"");
            var encodesJpeg = source.IndexOf("jpg", StringComparison.OrdinalIgnoreCase) >= 0 || source.IndexOf("jpeg", StringComparison.OrdinalIgnoreCase) >= 0;
            Assert.That(encodesJpeg, Is.True, "Frames must emit JPEG CameraFrame stills");
            Assert.That(source, Does.Contain("Camera.main"), "Frames must pair each still with the head pose from Camera.main");
        }

        [Test]
        public void ProviderSource_FillsTheHeadFieldsWithTheInterpolatedHeadPoseBeforeExtrinsicsComposition()
        {
            var sourcePath = Path.Combine(Application.dataPath, "Package", "AndroidXR", "Runtime", "AndroidXRCameraProvider.cs");
            Assert.That(File.Exists(sourcePath), Is.True, "The AndroidXR package folder must hold Runtime/AndroidXRCameraProvider.cs");
            var source = File.ReadAllText(sourcePath);

            Assert.That(
                source,
                Does.Contain("HeadTranslationUnityWorld = headPosition"),
                "The head fields must carry the interpolated buffer pose, not the camera pose composed with the head-from-camera extrinsics"
            );
            Assert.That(
                source,
                Does.Contain("HeadRotationUnityWorld = headRotation"),
                "The head fields must carry the interpolated buffer pose, not the camera pose composed with the head-from-camera extrinsics"
            );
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

        private static object CreateHeadPoseBuffer()
        {
            var providerType = FindAndroidXRCameraProviderType();
            Assert.That(providerType, Is.Not.Null, "AndroidXRCameraProvider must be compiled into the harness together with the package");
            var bufferType = providerType.GetNestedType("HeadPoseBuffer", BindingFlags.NonPublic | BindingFlags.Public);
            Assert.That(bufferType, Is.Not.Null, "AndroidXRCameraProvider must hold a nested HeadPoseBuffer for capture-instant head pose pairing");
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

        private static Type FindAndroidXRCameraProviderType()
        {
            Type[] LoadableTypes(Assembly assembly)
            {
                try
                {
                    return assembly.GetTypes();
                }
                catch (ReflectionTypeLoadException ex)
                {
                    return ex.Types.Where(t => t != null).ToArray();
                }
                catch
                {
                    return Type.EmptyTypes;
                }
            }

            var matches = AppDomain.CurrentDomain.GetAssemblies().SelectMany(LoadableTypes).Where(type => type.Name == "AndroidXRCameraProvider").ToList();

            Assert.That(matches.Count, Is.LessThanOrEqualTo(1), "Exactly one AndroidXRCameraProvider type must be compiled into the harness");
            return matches.FirstOrDefault();
        }

        private static ICameraProvider ConstructProvider(Type type, CameraConfig supplied)
        {
            var candidates = type.GetConstructors()
                .Select(ctor => new { ctor, parameters = ctor.GetParameters() })
                .Where(c => c.parameters.Count(p => p.ParameterType == typeof(CameraConfig)) == 1)
                .Where(c => c.parameters.All(p => p.ParameterType == typeof(CameraConfig) || p.HasDefaultValue))
                .OrderBy(c => c.parameters.Length)
                .ToList();

            Assert.That(
                candidates,
                Is.Not.Empty,
                "AndroidXRCameraProvider must take the CameraConfig of the out-of-band intrinsics source"
                    + " at construction because the Aura reports no LENS_INTRINSIC_CALIBRATION"
            );

            var best = candidates[0];
            var arguments = best.parameters.Select(p => p.ParameterType == typeof(CameraConfig) ? (object)supplied : Type.Missing).ToArray();
            return (ICameraProvider)best.ctor.Invoke(arguments);
        }

        private static void AssertThatConfigsMatch(CameraConfig expected, CameraConfig actual)
        {
            Assert.That(actual.Width, Is.EqualTo(expected.Width), "Width");
            Assert.That(actual.Height, Is.EqualTo(expected.Height), "Height");
            Assert.That(actual.Orientation, Is.EqualTo(expected.Orientation), "Orientation");
            Assert.That(actual.Fx, Is.EqualTo(expected.Fx), "Fx");
            Assert.That(actual.Fy, Is.EqualTo(expected.Fy), "Fy");
            Assert.That(actual.Cx, Is.EqualTo(expected.Cx), "Cx");
            Assert.That(actual.Cy, Is.EqualTo(expected.Cy), "Cy");
        }
    }
}
