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

            Assert.That(
                type,
                Is.Not.Null,
                "AndroidXRCameraProvider must be compiled into the harness together with the package"
            );
            Assert.That(
                typeof(ICameraProvider).IsAssignableFrom(type),
                Is.True,
                "AndroidXRCameraProvider must implement Placeframe.Core.ICameraProvider"
            );
        }

        [Test]
        public void CameraConfig_EmitsThePinholeCameraConfigSuppliedAtConstruction()
        {
            var type = FindAndroidXRCameraProviderType();
            Assert.That(
                type,
                Is.Not.Null,
                "AndroidXRCameraProvider must be compiled into the harness together with the package"
            );

            var supplied = new PinholeCameraConfig(
                3088,
                2320,
                PinholeCameraConfig.OrientationEnum.BOTTOMLEFT,
                1523.4,
                1524.6,
                1544.2,
                1161.7
            );
            var provider = ConstructProvider(type, supplied);

            PinholeCameraConfig observed = null;
            Exception failure = null;
            var finished = new ManualResetEventSlim(false);

            void ObserveValue(PinholeCameraConfig value)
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
            Assert.That(
                observed,
                Is.Not.Null,
                "CameraConfig completed without emitting the supplied PinholeCameraConfig"
            );
            AssertThatConfigsMatch(supplied, observed);
        }

        [Test]
        public void ProviderSource_CapturesTheWorldCameraThroughAndroidCamera2AsJpegWithCameraMainPose()
        {
            var sourcePath = Path.Combine(
                Application.dataPath,
                "Package",
                "AndroidXR",
                "Runtime",
                "AndroidXRCameraProvider.cs"
            );
            Assert.That(
                File.Exists(sourcePath),
                Is.True,
                "The AndroidXR package folder must hold Runtime/AndroidXRCameraProvider.cs"
            );
            var source = File.ReadAllText(sourcePath);

            Assert.That(
                source,
                Does.Contain("android.hardware.camera2"),
                "Frames must capture the Aura world camera through Android Camera2"
            );
            Assert.That(
                source,
                Does.Contain("\"0\""),
                "Frames must open the Aura world camera by its Camera2 camera id \"0\""
            );
            var encodesJpeg =
                source.IndexOf("jpg", StringComparison.OrdinalIgnoreCase) >= 0
                || source.IndexOf("jpeg", StringComparison.OrdinalIgnoreCase) >= 0;
            Assert.That(
                encodesJpeg,
                Is.True,
                "Frames must emit JPEG CameraFrame stills"
            );
            Assert.That(
                source,
                Does.Contain("Camera.main"),
                "Frames must pair each still with the head pose from Camera.main"
            );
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

            var matches = AppDomain
                .CurrentDomain.GetAssemblies()
                .SelectMany(LoadableTypes)
                .Where(type => type.Name == "AndroidXRCameraProvider")
                .ToList();

            Assert.That(
                matches.Count,
                Is.LessThanOrEqualTo(1),
                "Exactly one AndroidXRCameraProvider type must be compiled into the harness"
            );
            return matches.FirstOrDefault();
        }

        private static ICameraProvider ConstructProvider(Type type, PinholeCameraConfig supplied)
        {
            var candidates = type
                .GetConstructors()
                .Select(ctor => new { ctor, parameters = ctor.GetParameters() })
                .Where(c => c.parameters.Count(p => p.ParameterType == typeof(PinholeCameraConfig)) == 1)
                .Where(c =>
                    c.parameters.All(p =>
                        p.ParameterType == typeof(PinholeCameraConfig) || p.HasDefaultValue
                    )
                )
                .OrderBy(c => c.parameters.Length)
                .ToList();

            Assert.That(
                candidates,
                Is.Not.Empty,
                "AndroidXRCameraProvider must take the PinholeCameraConfig of the out-of-band intrinsics source"
                    + " at construction because the Aura reports no LENS_INTRINSIC_CALIBRATION"
            );

            var best = candidates[0];
            var arguments = best
                .parameters.Select(p =>
                    p.ParameterType == typeof(PinholeCameraConfig) ? (object)supplied : Type.Missing
                )
                .ToArray();
            return (ICameraProvider)best.ctor.Invoke(arguments);
        }

        private static void AssertThatConfigsMatch(PinholeCameraConfig expected, PinholeCameraConfig actual)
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
