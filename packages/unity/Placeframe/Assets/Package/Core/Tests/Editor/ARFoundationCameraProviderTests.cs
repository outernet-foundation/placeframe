using System.Collections.Generic;
using NUnit.Framework;
using Placeframe.Core.ARFoundation;
using PlaceframeApiClient.Model;
using UnityEngine;

namespace Placeframe.Core.Tests
{
    public class ARFoundationCameraProviderTests
    {
        [TestCase(ScreenOrientation.Portrait, PinholeCameraConfig.OrientationEnum.LEFTTOP)]
        [TestCase(ScreenOrientation.PortraitUpsideDown, PinholeCameraConfig.OrientationEnum.RIGHTBOTTOM)]
        [TestCase(ScreenOrientation.LandscapeLeft, PinholeCameraConfig.OrientationEnum.BOTTOMLEFT)]
        [TestCase(ScreenOrientation.LandscapeRight, PinholeCameraConfig.OrientationEnum.TOPRIGHT)]
        [TestCase(ScreenOrientation.AutoRotation, PinholeCameraConfig.OrientationEnum.LEFTTOP)]
        public void OrientationFor_MapsEachScreenOrientationToTheExifTagForTheDisplayFrame(
            ScreenOrientation screenOrientation,
            PinholeCameraConfig.OrientationEnum expected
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

            var tags = new HashSet<PinholeCameraConfig.OrientationEnum>();

            foreach (var screenOrientation in definiteOrientations)
                tags.Add(ARFoundationCameraProvider.OrientationFor(screenOrientation));

            Assert.That(tags, Has.Count.EqualTo(4), "Each definite screen orientation must carry its own EXIF tag");
        }
    }
}
