using System;
using NUnit.Framework;
using PlaceframeApiClient.Client;

namespace Placeframe.Core.Tests
{
    public class LocalizeExceptionClassificationTests
    {
        [Test]
        public void HandleLocalizeError_ServiceUnavailableWithRetryAfter_ReturnsUnavailableWithSeconds()
        {
            var headers = new Multimap<string, string>();
            headers.Add("Retry-After", "60");

            VisualPositioningSystem.HandleLocalizeError(new ApiException(503, "message", null, headers));

            Assert.That(VisualPositioningSystem.LocalizerUnavailable, Is.True);
            Assert.That(VisualPositioningSystem.RetryAfterSeconds, Is.EqualTo(60));
        }

        [Test]
        public void HandleLocalizeError_ServiceUnavailableWithoutHeaders_ReturnsUnavailableWithoutSeconds()
        {
            VisualPositioningSystem.HandleLocalizeError(new ApiException(503, "message"));

            Assert.That(VisualPositioningSystem.LocalizerUnavailable, Is.True);
            Assert.That(VisualPositioningSystem.RetryAfterSeconds, Is.Null);
        }

        [Test]
        public void HandleLocalizeError_ServiceUnavailableWithUnparseableRetryAfter_ReturnsUnavailableWithoutSeconds()
        {
            var headers = new Multimap<string, string>();
            headers.Add("Retry-After", "soon");

            VisualPositioningSystem.HandleLocalizeError(new ApiException(503, "message", null, headers));

            Assert.That(VisualPositioningSystem.LocalizerUnavailable, Is.True);
            Assert.That(VisualPositioningSystem.RetryAfterSeconds, Is.Null);
        }

        [Test]
        public void HandleLocalizeError_ClientError_ReturnsNotUnavailable()
        {
            VisualPositioningSystem.HandleLocalizeError(new ApiException(400, "message"));

            Assert.That(VisualPositioningSystem.LocalizerUnavailable, Is.False);
            Assert.That(VisualPositioningSystem.RetryAfterSeconds, Is.Null);
        }

        [Test]
        public void HandleLocalizeError_UnprocessableEntity_ReturnsNotUnavailable()
        {
            VisualPositioningSystem.HandleLocalizeError(new ApiException(422, "message"));

            Assert.That(VisualPositioningSystem.LocalizerUnavailable, Is.False);
            Assert.That(VisualPositioningSystem.RetryAfterSeconds, Is.Null);
        }

        [Test]
        public void HandleLocalizeError_NonTransportException_ReturnsNotUnavailable()
        {
            VisualPositioningSystem.HandleLocalizeError(new InvalidOperationException("message"));

            Assert.That(VisualPositioningSystem.LocalizerUnavailable, Is.False);
            Assert.That(VisualPositioningSystem.RetryAfterSeconds, Is.Null);
        }

        [Test]
        public void HandleLocalizeError_LowercaseRetryAfterHeaderName_ReturnsUnavailableWithSeconds()
        {
            var headers = new Multimap<string, string>();
            headers.Add("retry-after", "90");

            VisualPositioningSystem.HandleLocalizeError(new ApiException(503, "message", null, headers));

            Assert.That(VisualPositioningSystem.LocalizerUnavailable, Is.True);
            Assert.That(VisualPositioningSystem.RetryAfterSeconds, Is.EqualTo(90));
        }
    }
}
