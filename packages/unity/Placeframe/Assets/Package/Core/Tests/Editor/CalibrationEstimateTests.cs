using System;
using System.IO;
using System.Reflection;
using NUnit.Framework;
using PlaceframeApiClient.Model;
using UnityEngine;

namespace Placeframe.Core.Tests
{
    public class CalibrationEstimateTests
    {
        private const string PlayerPrefsKey = "placeframe.calibration-estimate";

        [SetUp]
        public void ResetHeldEstimate()
        {
            PlayerPrefs.DeleteKey(PlayerPrefsKey);
            PlayerPrefs.Save();
            SetHeldCalibrationEstimate(null);
        }

        [TearDown]
        public void ClearHeldEstimate()
        {
            PlayerPrefs.DeleteKey(PlayerPrefsKey);
            PlayerPrefs.Save();
            SetHeldCalibrationEstimate(null);
        }

        [TestCase(499, 0.5, false)]
        [TestCase(500, 1.5, true)]
        [TestCase(500, 1.6, false)]
        [TestCase(500, null, false)]
        [TestCase(600, 0.25, true)]
        public void AdoptCalibrationEstimate_AppliesTheAdoptionGate(int sampleCount, double? heldOutResidual, bool adopted)
        {
            InvokeAdoptCalibrationEstimate(Estimate(sampleCount, heldOutResidual));

            Assert.That(
                VisualPositioningSystem.HeldCalibrationEstimate != null,
                Is.EqualTo(adopted),
                "Adoption must require the sample count and held-out residual gates"
            );
        }

        [Test]
        public void AdoptCalibrationEstimate_PersistsTheEstimateForALaterLoad()
        {
            var estimate = Estimate(600, 1.2);
            InvokeAdoptCalibrationEstimate(estimate);

            var loaded = InvokeLoadHeldCalibrationEstimate();

            Assert.That(loaded, Is.Not.Null, "An adopted estimate must round-trip through PlayerPrefs");
            Assert.That(loaded.SampleCount, Is.EqualTo(600), "The sample count must survive the round-trip");
            Assert.That(loaded.HeldOutResidual, Is.EqualTo(1.2).Within(0.000001), "The held-out residual must survive the round-trip");
            Assert.That(loaded.CameraConfig.Fx, Is.EqualTo(estimate.CameraConfig.Fx).Within(0.000001), "The intrinsics must survive the round-trip");
            Assert.That(loaded.CameraConfig.K1, Is.EqualTo(estimate.CameraConfig.K1).Within(0.000001), "The radial distortion must survive the round-trip");
            Assert.That(
                loaded.HeadFromCameraPose.Translation.X,
                Is.EqualTo(estimate.HeadFromCameraPose.Translation.X).Within(0.000001),
                "The head-from-camera pose must survive the round-trip"
            );
        }

        [Test]
        public void AdoptCalibrationEstimate_FiresTheReceivedEventOncePerAdoptedEstimate()
        {
            var fireCount = 0;
            Action handler = () => fireCount++;
            VisualPositioningSystem.OnCalibrationEstimateReceived += handler;
            try
            {
                InvokeAdoptCalibrationEstimate(Estimate(600, 1.2));
                InvokeAdoptCalibrationEstimate(Estimate(600, 1.2));
            }
            finally
            {
                VisualPositioningSystem.OnCalibrationEstimateReceived -= handler;
            }

            Assert.That(fireCount, Is.EqualTo(1), "An echo of the held estimate must not re-adopt or re-fire");
        }

        [Test]
        public void AdoptCalibrationEstimate_ReplacesTheHeldEstimateWhenALaterFitPassesTheGate()
        {
            InvokeAdoptCalibrationEstimate(Estimate(600, 1.2));

            InvokeAdoptCalibrationEstimate(Estimate(700, 0.8));

            Assert.That(
                VisualPositioningSystem.HeldCalibrationEstimate.SampleCount,
                Is.EqualTo(700),
                "A later gate-passing fit must supersede the held estimate"
            );
        }

        [Test]
        public void LoadHeldCalibrationEstimate_AbsentKeyYieldsNoEstimate()
        {
            Assert.That(InvokeLoadHeldCalibrationEstimate(), Is.Null, "No persisted estimate means no held estimate");
        }

        [Test]
        public void LoadHeldCalibrationEstimate_CorruptJsonYieldsNoEstimate()
        {
            PlayerPrefs.SetString(PlayerPrefsKey, "not json");
            PlayerPrefs.Save();

            Assert.That(InvokeLoadHeldCalibrationEstimate(), Is.Null, "Corrupt persisted JSON must become no estimate, never an exception");
        }

        [Test]
        public void CameraConfigWithHeldIntrinsics_MergesHeldIntrinsicsIntoTheProviderConfig()
        {
            SetHeldCalibrationEstimate(Estimate(600, 1.2));

            var providerConfig = new CameraConfig(640, 480, CameraConfig.OrientationEnum.BOTTOMLEFT, 1000.0, 1001.0, 320.0, 240.0) { P1 = 0.5, P2 = 0.25 };

            var merged = InvokeCameraConfigWithHeldIntrinsics(providerConfig);

            Assert.That(merged.Width, Is.EqualTo(640), "The provider keeps authority over width");
            Assert.That(merged.Height, Is.EqualTo(480), "The provider keeps authority over height");
            Assert.That(merged.Orientation, Is.EqualTo(CameraConfig.OrientationEnum.BOTTOMLEFT), "The provider keeps authority over orientation");
            Assert.That(merged.Fx, Is.EqualTo(1100.0).Within(0.000001), "The estimate owns the focal length and principal point");
            Assert.That(merged.Fy, Is.EqualTo(1101.0).Within(0.000001), "The estimate owns the focal length and principal point");
            Assert.That(merged.Cx, Is.EqualTo(320.5).Within(0.000001), "The estimate owns the focal length and principal point");
            Assert.That(merged.Cy, Is.EqualTo(240.5).Within(0.000001), "The estimate owns the focal length and principal point");
            Assert.That(merged.K1, Is.EqualTo(0.01).Within(0.000001), "The estimate owns the radial distortion");
            Assert.That(merged.K2, Is.EqualTo(-0.002).Within(0.000001), "The estimate owns the radial distortion");
            Assert.That(merged.P1, Is.EqualTo(0.5).Within(0.000001), "The provider keeps its own tangential values");
            Assert.That(merged.P2, Is.EqualTo(0.25).Within(0.000001), "The provider keeps its own tangential values");
        }

        [Test]
        public void CameraConfigWithHeldIntrinsics_WithoutAHeldEstimateReturnsTheProviderConfig()
        {
            SetHeldCalibrationEstimate(null);

            var providerConfig = new CameraConfig(640, 480, CameraConfig.OrientationEnum.LEFTTOP, 1000.0, 1001.0, 320.0, 240.0);

            var merged = InvokeCameraConfigWithHeldIntrinsics(providerConfig);

            Assert.That(merged, Is.SameAs(providerConfig), "Without a held estimate the provider config passes through unchanged");
        }

        [Test]
        public void DiagnosticsLevel_DefaultsToNoneAndTogglesAtRuntime()
        {
            Assert.That(VisualPositioningSystem.DiagnosticsLevel, Is.EqualTo(DiagnosticLevel.None), "Diagnostics default to none");

            VisualPositioningSystem.DiagnosticsLevel = DiagnosticLevel.Full;
            Assert.That(
                VisualPositioningSystem.DiagnosticsLevel,
                Is.EqualTo(DiagnosticLevel.Full),
                "The debug dialog can raise the diagnostics level at runtime"
            );

            VisualPositioningSystem.DiagnosticsLevel = DiagnosticLevel.None;
        }

        [Test]
        public void FacadeSource_LoadsTheEstimateOnInitializeAndEchoesItOnEveryRequest()
        {
            var sourcePath = Path.Combine(Application.dataPath, "Package", "Core", "Runtime", "VisualPositioningSystem.cs");
            Assert.That(File.Exists(sourcePath), Is.True, "The Core package folder must hold Runtime/VisualPositioningSystem.cs");
            var source = File.ReadAllText(sourcePath);

            Assert.That(source, Does.Contain("_heldCalibrationEstimate = LoadHeldCalibrationEstimate();"), "Initialize must load the persisted estimate");
            Assert.That(source, Does.Contain("calibrationEstimate: _heldCalibrationEstimate"), "Every request must echo the held estimate");
            Assert.That(source, Does.Contain("AdoptCalibrationEstimate(localizationResult.CalibrationEstimate);"), "Every entry must run the adoption gate");
        }

        private static CalibrationEstimate Estimate(int sampleCount, double? heldOutResidual)
        {
            return new CalibrationEstimate(
                new CameraConfig(640, 480, CameraConfig.OrientationEnum.BOTTOMLEFT, 1100.0, 1101.0, 320.5, 240.5) { K1 = 0.01, K2 = -0.002 },
                new Transform(new Float3(0.01, -0.02, 0.03), new Float4(0.0, 0.0, 0.0, 1.0))
            )
            {
                SampleCount = sampleCount,
                HeldOutResidual = heldOutResidual,
            };
        }

        private static void SetHeldCalibrationEstimate(CalibrationEstimate estimate)
        {
            var field = typeof(VisualPositioningSystem).GetField("_heldCalibrationEstimate", BindingFlags.NonPublic | BindingFlags.Static);
            Assert.That(field, Is.Not.Null, "VisualPositioningSystem must hold a _heldCalibrationEstimate field");
            field.SetValue(null, estimate);
        }

        private static void InvokeAdoptCalibrationEstimate(CalibrationEstimate estimate)
        {
            var method = typeof(VisualPositioningSystem).GetMethod("AdoptCalibrationEstimate", BindingFlags.NonPublic | BindingFlags.Static);
            Assert.That(method, Is.Not.Null, "VisualPositioningSystem must hold an AdoptCalibrationEstimate method");
            method.Invoke(null, new object[] { estimate });
        }

        private static CameraConfig InvokeCameraConfigWithHeldIntrinsics(CameraConfig cameraConfig)
        {
            var method = typeof(VisualPositioningSystem).GetMethod("CameraConfigWithHeldIntrinsics", BindingFlags.NonPublic | BindingFlags.Static);
            Assert.That(method, Is.Not.Null, "VisualPositioningSystem must hold a CameraConfigWithHeldIntrinsics method");
            return (CameraConfig)method.Invoke(null, new object[] { cameraConfig });
        }

        private static CalibrationEstimate InvokeLoadHeldCalibrationEstimate()
        {
            var method = typeof(VisualPositioningSystem).GetMethod("LoadHeldCalibrationEstimate", BindingFlags.NonPublic | BindingFlags.Static);
            Assert.That(method, Is.Not.Null, "VisualPositioningSystem must hold a LoadHeldCalibrationEstimate method");
            return (CalibrationEstimate)method.Invoke(null, null);
        }
    }
}
