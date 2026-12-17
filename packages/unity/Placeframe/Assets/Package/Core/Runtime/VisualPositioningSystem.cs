using System;
using System.Buffers;
using System.Buffers.Binary;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Net.Http;
using System.Runtime.InteropServices;
using System.Threading;
using Cysharp.Threading.Tasks;
using Newtonsoft.Json;
using PlaceframeApiClient.Api;
using PlaceframeApiClient.Client;
using PlaceframeApiClient.Model;
using R3;
using Unity.Mathematics;
using UnityEngine;
using Quaternion = UnityEngine.Quaternion;
using Transform = PlaceframeApiClient.Model.Transform;
using Vector3 = UnityEngine.Vector3;

namespace Placeframe.Core
{
    public struct FilterHealth
    {
        public bool LocalizationLost;
        public float SecondsSinceLastAccept;
        public bool LocalizerUnavailable;
        public int? RetryAfterSeconds;

        public static FilterHealth Snapshot() =>
            new FilterHealth
            {
                LocalizationLost = VisualPositioningSystem.IsLocalizationLost,
                SecondsSinceLastAccept = VisualPositioningSystem.SecondsSinceLastAccept,
                LocalizerUnavailable = VisualPositioningSystem.LocalizerUnavailable,
                RetryAfterSeconds = VisualPositioningSystem.RetryAfterSeconds,
            };
    }

    public static class VisualPositioningSystem
    {
        private static DefaultApi _api;
        private static Action<string> _logCallback;
        private static Action<string> _warnCallback;
        private static Action<string> _errorCallback;
        private static IDisposable _localizationSubscription;
        private static IDisposable _slewSubscription;
        private static HashSet<Guid> _maps = new HashSet<Guid>();
        private static ICameraProvider _cameraProvider;

        // Keep the alignment map-local (Unity from map) because an ECEF-frame alignment couples Earth-scale translation to arcsecond rotation
        private static double4x4 _alignmentCurrent = double4x4.identity;
        private static double4x4 _alignmentCurrentInverse = double4x4.identity;
        private static double4x4 _alignmentTarget = double4x4.identity;
        private static double4x4 _slewStart = double4x4.identity;
        private static float _slewProgress = 1f;
        private static bool _hasAcceptedMeasurement;
        private static int _consecutiveNullReplies;

        // Hold the opaque bytes the server round-trips, echo them on every localize, and discard them on restart
        private static string _heldStateBundle;

        // Persist the adopted estimate across restarts because a bundle drop loses history but not the estimate
        private static CalibrationEstimate _heldCalibrationEstimate;

        private static double4x4 _anchorEcefFromMap = double4x4.identity;
        private static double4x4 _anchorMapFromEcef = double4x4.identity;
        private static Guid? _anchorMapId;

        private const float LostAfterSecondsSinceLastAccept = 5f;
        private const int LostAfterConsecutiveNullReplies = 5;
        private const double SnapShiftMeters = 1.0;
        private const double SnapShiftRadians = 10.0 * math.PI_DBL / 180.0;
        private const float SlewDurationSeconds = 0.5f;
        private const int LocalizerUnavailableStatusCode = 503;
        private const string RetryAfterHeaderName = "Retry-After";
        private const int AdoptMinimumSampleCount = 500;
        private const double AdoptMaximumHeldOutResidualPixels = 1.5;
        private const string CalibrationEstimatePlayerPrefsKey = "placeframe.calibration-estimate";

        private static float _lastAcceptedTime = -1f;
        private static bool _localizerUnavailable;
        private static int? _retryAfterSeconds;

        public static DiagnosticLevel DiagnosticsLevel { get; set; } = DiagnosticLevel.None;

        public static bool Initialized { get; private set; }
        public static LocalizationMetrics MostRecentMetrics { get; private set; }
        public static LocalizationMetrics LastReceivedMetrics { get; private set; }
        public static CalibrationEstimate HeldCalibrationEstimate => _heldCalibrationEstimate;
        public static DefaultApi Api => _api;
        public static bool Localizing => _localizationSubscription != null;
        public static int LocalizationMapCount => _maps.Count;
        public static IEnumerable<Guid> LocalizationMaps => _maps;

        // Compose from the held alignment only because recomposing with the live camera pose would drag the world with the camera
        public static double4x4 EcefToUnityWorldTransform => math.mul(_alignmentCurrent, _anchorMapFromEcef);
        public static double4x4 UnityWorldToEcefTransform => math.mul(_anchorEcefFromMap, _alignmentCurrentInverse);
        public static event Action OnEcefToUnityWorldTransformUpdated;
        public static event Action OnMetricsReceived;
        public static event Action OnCalibrationEstimateReceived;

        public static int ConsecutiveNullReplies => _consecutiveNullReplies;
        public static bool LocalizerUnavailable => _localizerUnavailable;
        public static int? RetryAfterSeconds => _retryAfterSeconds;
        public static float SecondsSinceLastAccept => _lastAcceptedTime < 0f ? float.PositiveInfinity : Time.realtimeSinceStartup - _lastAcceptedTime;
        public static bool IsLocalizationLost =>
            Localizing && (ConsecutiveNullReplies > LostAfterConsecutiveNullReplies || SecondsSinceLastAccept > LostAfterSecondsSinceLastAccept);

        public static event Action<Guid> OnLocalizationMapAdded;
        public static event Action<Guid> OnLocalizationMapRemoved;

        internal static void LogDebug(string message) => _logCallback?.Invoke(message);

        internal static void LogWarn(string message) => _warnCallback?.Invoke(message);

        internal static void LogError(string message) => _errorCallback?.Invoke(message);

        public static void Initialize(
            string apiUrl,
            ICameraProvider cameraProvider,
            Action<string> logCallback = default,
            Action<string> warnCallback = default,
            Action<string> errorCallback = default,
            HttpMessageHandler httpMessageHandler = default
        )
        {
            if (_cameraProvider != null)
                throw new InvalidOperationException("VisualPositioningSystem is already initialized");

            _logCallback = logCallback;
            _warnCallback = warnCallback;
            _errorCallback = errorCallback;

            _cameraProvider = cameraProvider;

            _api = new DefaultApi(
                new HttpClient(httpMessageHandler ?? new HttpClientHandler()) { BaseAddress = new Uri(apiUrl), Timeout = Timeout.InfiniteTimeSpan },
                new Configuration() { BasePath = apiUrl, Timeout = Timeout.InfiniteTimeSpan }
            );

            _heldStateBundle = null;
            _heldCalibrationEstimate = LoadHeldCalibrationEstimate();

            _slewSubscription = Observable.EveryUpdate(UnityFrameProvider.Update).Subscribe(_ => TickSlew(Time.deltaTime));

            Initialized = true;
        }

        public static async UniTask SetLocalizationMaps(double3 ecefPosition, double radius, CancellationToken cancellationToken = default)
        {
            var maps = await GetLocalizationMaps(
                positionX: ecefPosition.x,
                positionY: ecefPosition.y,
                positionZ: ecefPosition.z,
                radius: radius,
                cancellationToken: cancellationToken
            );

            cancellationToken.ThrowIfCancellationRequested();

            SetLocalizationMaps(maps.Select(x => x.Id).ToArray());
        }

        public static void SetLocalizationMaps(Guid[] maps)
        {
            var currentMaps = _maps.ToArray();

            foreach (var toUnload in currentMaps.Except(maps))
                RemoveLocalizationMap(toUnload);

            foreach (var toLoad in maps.Except(currentMaps))
                AddLocalizationMap(toLoad);
        }

        public static void AddLocalizationMap(Guid mapId)
        {
            if (!_maps.Add(mapId))
                throw new InvalidOperationException($"Map {mapId} is already added");

            OnLocalizationMapAdded?.Invoke(mapId);
        }

        public static void RemoveLocalizationMap(Guid mapId)
        {
            if (!_maps.Remove(mapId))
                throw new InvalidOperationException($"Map {mapId} is not added or loading");

            OnLocalizationMapRemoved?.Invoke(mapId);
        }

        public static void StartLocalizing(float intervalSeconds)
        {
            if (_localizationSubscription != null)
                throw new InvalidOperationException("VisualPositioningSystem is already localizing");

            // Drop the bundle and accept history so a Stop→Start cycle re-acquires from fresh server state
            _heldStateBundle = null;
            _hasAcceptedMeasurement = false;
            _consecutiveNullReplies = 0;
            _lastAcceptedTime = -1f;
            _localizerUnavailable = false;
            _retryAfterSeconds = null;

            _localizationSubscription = _cameraProvider
                // Get camera configuration asynchronously
                .CameraConfig()
                // Observe CameraFrames and emit a (CameraConfig, CameraFrame) tuple for each new CameraFrame
                .SelectMany(cameraConfig => _cameraProvider.Frames(intervalSeconds).Select(frame => (cameraConfig, frame)))
                // Skip frames when there are no maps to localize against
                .SkipWhile(_ => _maps.Count == 0)
                // Localize this client using each new CameraFrame
                .SubscribeAwait(
                    async (data, cancellationToken) => await Localize(data.cameraConfig, data.frame, cancellationToken),
                    // Expect Localize to throw for empty server responses and for the in-flight race where the last map
                    // is removed mid-frame, because failed localizations arrive as null entries and a 422 is malformed only
                    onErrorResume: HandleLocalizeError,
                    onCompleted: _ => { },
                    // Skip frames if they pile up
                    awaitOperation: AwaitOperation.Drop
                );
        }

        public static void HandleLocalizeError(Exception exception)
        {
            LogDebug(exception.Message);
            if (exception is not ApiException apiException || apiException.ErrorCode != LocalizerUnavailableStatusCode)
            {
                _localizerUnavailable = false;
                _retryAfterSeconds = null;
                return;
            }

            _localizerUnavailable = true;
            _retryAfterSeconds = null;
            if (apiException.Headers == null)
                return;

            foreach (var header in apiException.Headers)
            {
                if (!string.Equals(header.Key, RetryAfterHeaderName, StringComparison.OrdinalIgnoreCase))
                    continue;
                if (int.TryParse(header.Value.FirstOrDefault(), out var retryAfterSeconds))
                    _retryAfterSeconds = retryAfterSeconds;
                return;
            }
        }

        public static void StopLocalizing()
        {
            if (_localizationSubscription == null)
                throw new InvalidOperationException("VisualPositioningSystem is not localizing");

            _localizationSubscription.Dispose();
            _localizationSubscription = null;
            _heldStateBundle = null;
        }

        public static (Vector3 position, Quaternion rotation) EcefToUnityWorld(double3 ecefPosition, quaternion ecefRotation)
        {
            var (position, rotation) = LocationUtilities.UnityFromEcef(EcefToUnityWorldTransform, ecefPosition, ecefRotation);
            return (
                new Vector3((float)position.x, (float)position.y, (float)position.z),
                new Quaternion(rotation.value.x, rotation.value.y, rotation.value.z, rotation.value.w)
            );
        }

        public static (double3 position, quaternion rotation) UnityWorldToEcef(Vector3 position, Quaternion rotation) =>
            LocationUtilities.EcefFromUnity(UnityWorldToEcefTransform, new double3(position.x, position.y, position.z), rotation);

        private static async UniTask<Unit> Localize(CameraConfig cameraConfig, CameraFrame frame, CancellationToken cancellationToken)
        {
            // Switch to main thread to read _maps
            await UniTask.SwitchToMainThread();

            if (_maps.Count == 0)
                throw new InvalidOperationException("No localization maps loaded");

            cameraConfig = CameraConfigWithHeldIntrinsics(cameraConfig);

            using var memoryStream = new MemoryStream(frame.ImageBytes);

            var localizationResults = await _api.LocalizeImageAsync(
                _maps.ToList(),
                cameraConfig,
                AxisConvention.UNITY,
                new FileParameter(memoryStream),
                vioPose: new Transform(
                    new Float3(frame.HeadTranslationUnityWorld.x, frame.HeadTranslationUnityWorld.y, frame.HeadTranslationUnityWorld.z),
                    new Float4(frame.HeadRotationUnityWorld.x, frame.HeadRotationUnityWorld.y, frame.HeadRotationUnityWorld.z, frame.HeadRotationUnityWorld.w)
                ),
                stateBundle: _heldStateBundle,
                calibrationEstimate: _heldCalibrationEstimate,
                diagnostics: DiagnosticsLevel,
                cancellationToken: cancellationToken
            );

            _localizerUnavailable = false;
            _retryAfterSeconds = null;

            if (localizationResults.Count == 0)
                throw new InvalidOperationException("Localization failed");

            // Take the first entry because this client localizes against a single map
            var localizationResult = localizationResults[0];

            await UniTask.SwitchToMainThread();

            _heldStateBundle = localizationResult.StateBundle;

            AdoptCalibrationEstimate(localizationResult.CalibrationEstimate);

            LastReceivedMetrics = localizationResult.Metrics;
            OnMetricsReceived?.Invoke();

            // If the entry carries no pose
            if (localizationResult.CameraFromMapTransform == null)
            {
                _consecutiveNullReplies++;
                LogDebug($"step=loc.measure result=null mapId={localizationResult.Id} consecutiveNulls={_consecutiveNullReplies}");
                return Unit.Default;
            }

            var measurement = ComputeAlignmentFromResult(localizationResult, frame);
            var newAlignment = Double4x4.FromTranslationRotation(measurement.translation, measurement.rotationUnityFromMap);

            if (_anchorMapId != localizationResult.Id)
            {
                _anchorEcefFromMap = MapTransformUnityBasis(localizationResult);
                _anchorMapFromEcef = math.inverse(_anchorEcefFromMap);
                _anchorMapId = localizationResult.Id;
                LogDebug($"step=alignment.anchor mapId={localizationResult.Id}");
                OnEcefToUnityWorldTransformUpdated?.Invoke();
            }

            _consecutiveNullReplies = 0;
            _lastAcceptedTime = Time.realtimeSinceStartup;
            MostRecentMetrics = localizationResult.Metrics;

            // Snap when this is the first accept or the alignment shift exceeds a snap threshold
            var shiftMeters = math.length(newAlignment.Position() - _alignmentCurrent.Position());
            var rotationDelta = math.mul(newAlignment.RotationMatrix(), math.transpose(_alignmentCurrent.RotationMatrix()));
            var rotationTrace = rotationDelta.c0.x + rotationDelta.c1.y + rotationDelta.c2.z;
            var shiftRadians = math.acos(math.clamp((rotationTrace - 1.0) * 0.5, -1.0, 1.0));
            var snapped = !_hasAcceptedMeasurement || shiftMeters > SnapShiftMeters || shiftRadians > SnapShiftRadians;

            _alignmentTarget = newAlignment;
            if (snapped)
            {
                _alignmentCurrent = newAlignment;
                _alignmentCurrentInverse = math.inverse(newAlignment);
                OnEcefToUnityWorldTransformUpdated?.Invoke();
            }
            _slewStart = _alignmentCurrent;
            _slewProgress = snapped ? 1f : 0f;
            _hasAcceptedMeasurement = true;

            LogDebug(
                $"step=loc.measure result=accept mapId={localizationResult.Id} snapped={snapped}"
                    + $" shiftMeters={shiftMeters:F3} shiftDegrees={shiftRadians * (180.0 / math.PI_DBL):F1}"
                    + $" tilt={measurement.tiltRadians:F4}"
                    + $" tx={measurement.translation.x:F3} ty={measurement.translation.y:F3} tz={measurement.translation.z:F3}"
            );

            return Unit.Default;
        }

        private static CameraConfig CameraConfigWithHeldIntrinsics(CameraConfig cameraConfig)
        {
            if (_heldCalibrationEstimate == null)
                return cameraConfig;

            // Keep the provider's tangential values because the fit emits zero tangential forever
            var intrinsics = _heldCalibrationEstimate.CameraConfig;
            return new CameraConfig(
                cameraConfig.Width,
                cameraConfig.Height,
                cameraConfig.Orientation,
                intrinsics.Fx,
                intrinsics.Fy,
                intrinsics.Cx,
                intrinsics.Cy
            )
            {
                K1 = intrinsics.K1,
                K2 = intrinsics.K2,
                P1 = cameraConfig.P1,
                P2 = cameraConfig.P2,
            };
        }

        private static void AdoptCalibrationEstimate(CalibrationEstimate estimate)
        {
            if (estimate == null)
                return;

            if (
                estimate.SampleCount < AdoptMinimumSampleCount
                || estimate.HeldOutResidual == null
                || estimate.HeldOutResidual > AdoptMaximumHeldOutResidualPixels
            )
                return;

            // Skip the server's echo of the estimate this client already holds
            if (_heldCalibrationEstimate != null && _heldCalibrationEstimate.ToJson() == estimate.ToJson())
                return;

            _heldCalibrationEstimate = estimate;
            PlayerPrefs.SetString(CalibrationEstimatePlayerPrefsKey, estimate.ToJson());
            OnCalibrationEstimateReceived?.Invoke();
            LogDebug($"step=calibration.adopt sampleCount={estimate.SampleCount} heldOutResidual={estimate.HeldOutResidual:F3}");
        }

        private static CalibrationEstimate LoadHeldCalibrationEstimate()
        {
            var json = PlayerPrefs.GetString(CalibrationEstimatePlayerPrefsKey);
            if (json.Length == 0)
                return null;

            try
            {
                var estimate = JsonConvert.DeserializeObject<CalibrationEstimate>(json);
                if (estimate?.CameraConfig == null || estimate.HeadFromCameraPose == null)
                    return null;
                return estimate;
            }
            catch (JsonException exception)
            {
                // Treat unparseable persisted JSON as no estimate because the model shape changes across client regenerations
                LogWarn($"step=calibration.load result=corrupt error={exception.Message}");
                return null;
            }
        }

        private static (double3x3 rotationUnityFromMap, double3 translation, double tiltRadians) ComputeAlignmentFromResult(
            MapLocalization localizationResult,
            CameraFrame frame
        )
        {
            var translationCameraFromMap = localizationResult.CameraFromMapTransform.Translation.ToDouble3();
            var rotationCameraFromMap = localizationResult.CameraFromMapTransform.Rotation.ToMathematicsQuaternion().ToDouble3x3();
            var translationUnityWorldFromCamera = (double3)(float3)frame.CameraTranslationUnityWorldFromCamera;
            var rotationUnityWorldFromCamera = ((quaternion)frame.CameraRotationUnityWorldFromCamera).ToDouble3x3();

            var rotationMapFromCamera = math.transpose(rotationCameraFromMap);
            var translationMapFromCamera = math.mul(-rotationMapFromCamera, translationCameraFromMap);

            var rotationUnityFromMap = math.mul(rotationUnityWorldFromCamera, rotationCameraFromMap);

            // Anchor the translation on the camera so rotation noise cannot lever-arm the camera away from its VIO-reported position
            var translationMeasurement = translationUnityWorldFromCamera - math.mul(rotationUnityFromMap, translationMapFromCamera);

            // Keep the tilt of the published ECEF alignment as a gravity-alignment diagnostic
            var rotationEcefFromMap = MapTransformUnityBasis(localizationResult).RotationMatrix();
            var rotationUnityFromEcef = math.mul(rotationUnityFromMap, math.transpose(rotationEcefFromMap));
            var rotatedUp = math.mul(rotationUnityFromEcef, new double3(0, 1, 0));
            var tiltRadians = math.acos(math.clamp(rotatedUp.y, -1.0, 1.0));

            return (rotationUnityFromMap, translationMeasurement, tiltRadians);
        }

        private static double4x4 MapTransformUnityBasis(MapLocalization localizationResult)
        {
            var translationEcefFromMap = localizationResult.MapTransform.Translation.ToDouble3();
            var rotationEcefFromMap = localizationResult.MapTransform.Rotation.ToMathematicsQuaternion().ToDouble3x3();
            (translationEcefFromMap, rotationEcefFromMap) = LocationUtilities.ChangeBasisUnityFromEcef(translationEcefFromMap, rotationEcefFromMap);
            return Double4x4.FromTranslationRotation(translationEcefFromMap, rotationEcefFromMap);
        }

        private static void TickSlew(float deltaSeconds)
        {
            if (_slewProgress >= 1f)
                return;

            _slewProgress = math.min(1f, _slewProgress + deltaSeconds / SlewDurationSeconds);
            var smoothT = _slewProgress * _slewProgress * (3f - 2f * _slewProgress);
            _alignmentCurrent = Double4x4.Interpolate(_slewStart, _alignmentTarget, smoothT);
            if (_slewProgress >= 1f)
                _alignmentCurrent = _alignmentTarget;
            _alignmentCurrentInverse = math.inverse(_alignmentCurrent);
            OnEcefToUnityWorldTransformUpdated?.Invoke();
        }

        public static void SetEcefToUnityTransform(double4x4 ecefToUnityTransform)
        {
            var alignment = math.mul(ecefToUnityTransform, _anchorEcefFromMap);
            _alignmentTarget = alignment;
            _alignmentCurrent = alignment;
            _alignmentCurrentInverse = math.inverse(alignment);
            _slewStart = alignment;
            _slewProgress = 1f;
            _hasAcceptedMeasurement = false;
            _consecutiveNullReplies = 0;
            OnEcefToUnityWorldTransformUpdated?.Invoke();
        }

        public static UniTask<List<LocalizationMapRead>> GetLocalizationMaps(
            List<Guid> ids = default,
            List<Guid> reconstructionIds = default,
            double? positionX = default,
            double? positionY = default,
            double? positionZ = default,
            double? radius = default,
            CancellationToken cancellationToken = default
        ) => _api.GetLocalizationMapsAsync(ids, reconstructionIds, positionX, positionY, positionZ, radius, cancellationToken).AsUniTask();

        public static UniTask<LocalizationMapRead> GetMapData(Guid mapID)
        {
            return _api.GetLocalizationMapAsync(mapID).AsUniTask();
        }

        public static async UniTask<ReconstructionPoint[]> GetReconstructionPoints(Guid reconstructionID, CancellationToken cancellationToken = default)
        {
            var pointPayload = await FetchPayloadAsync(
                _api.GetReconstructionPointsAsync(reconstructionID, AxisConvention.UNITY).AsUniTask(),
                bytesPerElement: (3 * sizeof(float)) + 3,
                cancellationToken
            );

            return ParseReconstructionPointPayload(pointPayload);
        }

        private static ReconstructionPoint[] ParseReconstructionPointPayload(byte[] pointPayload)
        {
            var pointCount = (int)BinaryPrimitives.ReadUInt32LittleEndian(pointPayload.AsSpan(0, 4));
            var positionsByteCount = pointCount * 3 * sizeof(float);
            var positions = MemoryMarshal.Cast<byte, float>(pointPayload.AsSpan(4, positionsByteCount));
            var colors = pointPayload.AsSpan(4 + positionsByteCount, pointCount * 3);
            var points = new ReconstructionPoint[pointCount];

            for (var i = 0; i < points.Length; i++)
            {
                var index = i * 3;
                points[i] = new()
                {
                    position = new Vector3(positions[index + 0], positions[index + 1], positions[index + 2]),
                    color = new Color32(colors[index + 0], colors[index + 1], colors[index + 2], 255),
                };
            }

            return points;
        }

        public static async UniTask<Vector3[]> GetReconstructionFramePoses(Guid reconstructionID, CancellationToken cancellationToken = default)
        {
            var framePayload = await FetchPayloadAsync(
                _api.GetReconstructionFramePosesAsync(reconstructionID, AxisConvention.UNITY).AsUniTask(),
                bytesPerElement: (3 * sizeof(float)) + (4 * sizeof(float)),
                cancellationToken
            );

            return ParseReconsructionFramePosesPayload(framePayload);
        }

        private static Vector3[] ParseReconsructionFramePosesPayload(byte[] framePayload)
        {
            var frameCount = (int)BinaryPrimitives.ReadUInt32LittleEndian(framePayload.AsSpan(0, 4));
            var positionsByteCount = frameCount * 3 * sizeof(float);
            var positions = MemoryMarshal.Cast<byte, float>(framePayload.AsSpan(4, positionsByteCount));
            var framePositions = new Vector3[frameCount];

            for (var i = 0; i < framePositions.Length; i++)
            {
                var index = i * 3;
                framePositions[i] = new Vector3(positions[index + 0], positions[index + 1], positions[index + 2]);
            }

            return framePositions;
        }

        public struct ReconstructionPoint
        {
            public Vector3 position;
            public Color32 color;
        }

        private static async UniTask<byte[]> FetchPayloadAsync(UniTask<FileParameter> responseTask, int bytesPerElement, CancellationToken cancellationToken)
        {
            var response = await responseTask;
            var stream = response.Content;
            try
            {
                var header = new byte[4];
                await stream.ReadExactlyAsync(header, 0, 4, cancellationToken);

                var count = (int)BinaryPrimitives.ReadUInt32LittleEndian(header);
                var payloadByteCount = 4 + (count * bytesPerElement);

                var payload = ArrayPool<byte>.Shared.Rent(payloadByteCount);
                Buffer.BlockCopy(header, 0, payload, 0, 4);
                await stream.ReadExactlyAsync(payload, 4, payloadByteCount - 4, cancellationToken);

                return payload;
            }
            finally
            {
                stream.Dispose();
            }
        }
    }

    internal static class StreamExtensions
    {
        public static async UniTask ReadExactlyAsync(this Stream stream, byte[] buffer, int offset, int count, CancellationToken cancellationToken)
        {
            while (count > 0)
            {
                var read = await stream.ReadAsync(buffer, offset, count, cancellationToken);
                if (read == 0)
                    throw new EndOfStreamException();
                offset += read;
                count -= read;
            }
        }
    }
}
