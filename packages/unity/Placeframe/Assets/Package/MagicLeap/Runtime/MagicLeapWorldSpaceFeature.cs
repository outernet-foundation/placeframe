#if OUTERNET_MAGIC_LEAP
using System;
using System.Runtime.InteropServices;
using UnityEngine;
using UnityEngine.XR.OpenXR;
using UnityEngine.XR.OpenXR.Features;
using UnityEngine.XR.OpenXR.NativeTypes;
#if UNITY_EDITOR
using UnityEditor;
using UnityEditor.XR.OpenXR.Features;
#endif

namespace Placeframe.Core.MagicLeap
{
    // Locates the ML C-API world origin (which aligns with XR_MSFT_unbounded_reference_space) in the app's own
    // reference space, without switching the app's tracking origin. See the package AGENTS.md for the composition.
#if UNITY_EDITOR
    [OpenXRFeature(
        UiName = "Placeframe Magic Leap World Space",
        Desc = "Locates the ML C-API world origin in the app's reference space. Required for Magic Leap localization.",
        Company = "Outernet Foundation",
        Version = "1.0.0",
        BuildTargetGroups = new[] { BuildTargetGroup.Android },
        FeatureId = FeatureId,
        OpenxrExtensionStrings = UnboundedExtensionName
    )]
#endif
    public sealed class MagicLeapWorldSpaceFeature : OpenXRFeature
    {
        public const string FeatureId = "org.outernet.placeframe.magicleap.worldspace";

        private const string UnboundedExtensionName = "XR_MSFT_unbounded_reference_space";

        private const ulong ReferenceSpaceCreateInfoStructType = 37;
        private const ulong SpaceLocationStructType = 42;

        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate XrResult CreateReferenceSpaceDelegate(ulong session, ref ReferenceSpaceCreateInfo createInfo, out ulong space);

        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate XrResult LocateSpaceDelegate(ulong space, ulong baseSpace, long time, out SpaceLocation location);

        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate XrResult DestroySpaceDelegate(ulong space);

        [UnmanagedFunctionPointer(CallingConvention.Cdecl)]
        private delegate XrResult GetInstanceProcAddrDelegate(ulong instance, [MarshalAs(UnmanagedType.LPStr)] string name, ref IntPtr function);

        // XrSpaceLocationFlags is XrFlags64 in the native struct
        private enum SpaceLocationFlags : ulong
        {
            OrientationValid = 0x1,
            PositionValid = 0x2,
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct ReferenceSpaceCreateInfo
        {
            public ulong Type;
            public IntPtr Next;
            public XrReferenceSpaceType ReferenceSpaceType;
            public XrPosef PoseInReferenceSpace;
        }

        [StructLayout(LayoutKind.Sequential)]
        private struct SpaceLocation
        {
            public ulong Type;
            public IntPtr Next;
            public SpaceLocationFlags Flags;
            public XrPosef Pose;
        }

        private static CreateReferenceSpaceDelegate createReferenceSpace;
        private static LocateSpaceDelegate locateSpace;
        private static DestroySpaceDelegate destroySpace;

        private static ulong sessionHandle;
        private static ulong appSpaceHandle;
        private static ulong worldOriginSpaceHandle;

        // Written last on the main thread and read first on the camera callback thread, ordering the handle reads
        private static volatile bool worldOriginSpaceReady;

        protected override bool OnInstanceCreate(ulong xrInstance)
        {
            if (!base.OnInstanceCreate(xrInstance))
                return false;

            if (!OpenXRRuntime.IsExtensionEnabled(UnboundedExtensionName))
            {
                Debug.LogError(
                    "MagicLeapWorldSpaceFeature: "
                        + UnboundedExtensionName
                        + " is not enabled; the Magic Leap camera poses cannot reach Unity coordinates"
                );
                return false;
            }

            var instanceProcAddr = (GetInstanceProcAddrDelegate)Marshal.GetDelegateForFunctionPointer(
                xrGetInstanceProcAddr,
                typeof(GetInstanceProcAddrDelegate)
            );
            createReferenceSpace = Resolve<CreateReferenceSpaceDelegate>(instanceProcAddr, xrInstance, "xrCreateReferenceSpace");
            locateSpace = Resolve<LocateSpaceDelegate>(instanceProcAddr, xrInstance, "xrLocateSpace");
            destroySpace = Resolve<DestroySpaceDelegate>(instanceProcAddr, xrInstance, "xrDestroySpace");
            return true;
        }

        protected override void OnSessionCreate(ulong xrSession)
        {
            sessionHandle = xrSession;

            if (createReferenceSpace == null || worldOriginSpaceHandle != 0)
                return;

            var createInfo = new ReferenceSpaceCreateInfo
            {
                Type = ReferenceSpaceCreateInfoStructType,
                ReferenceSpaceType = XrReferenceSpaceType.UnboundedMsft,
                PoseInReferenceSpace = new XrPosef(Vector3.zero, Quaternion.identity),
            };

            if (createReferenceSpace(sessionHandle, ref createInfo, out worldOriginSpaceHandle) != XrResult.Success)
            {
                Debug.LogError("MagicLeapWorldSpaceFeature: creating the unbounded reference space failed");
                worldOriginSpaceHandle = 0;
                return;
            }

            UpdateReadiness();
        }

        protected override void OnAppSpaceChange(ulong xrSpace)
        {
            appSpaceHandle = xrSpace;
            UpdateReadiness();
        }

        protected override void OnSessionDestroy(ulong xrSession)
        {
            if (worldOriginSpaceHandle != 0 && destroySpace != null)
                destroySpace(worldOriginSpaceHandle);

            worldOriginSpaceHandle = 0;
            worldOriginSpaceReady = false;
            sessionHandle = 0;
            appSpaceHandle = 0;
        }

        // Read by the camera start path, which fails loudly when the spaces never appear
        public static bool WorldOriginSpaceReady => worldOriginSpaceReady;

        // MLTime is XrTime under the OpenXR loader, so the time must be the frame's own timestamp
        public static bool TryLocateWorldOriginInAppSpace(long time, out Pose appSpaceFromWorldOrigin)
        {
            appSpaceFromWorldOrigin = default;

            if (!worldOriginSpaceReady)
                return false;

            var location = new SpaceLocation { Type = SpaceLocationStructType };
            if (locateSpace(worldOriginSpaceHandle, appSpaceHandle, time, out location) != XrResult.Success)
                return false;

            if (!location.Flags.HasFlag(SpaceLocationFlags.PositionValid)
                || !location.Flags.HasFlag(SpaceLocationFlags.OrientationValid))
                return false;

            // The same reflection MLConvert applies to ML C-API poses, so the two converted poses compose
            var position = location.Pose.Position;
            var rotation = location.Pose.Orientation;
            appSpaceFromWorldOrigin = new Pose(
                new Vector3(position.X, position.Y, -position.Z),
                new Quaternion(rotation.X, rotation.Y, -rotation.Z, -rotation.W)
            );
            return true;
        }

        private static T Resolve<T>(GetInstanceProcAddrDelegate instanceProcAddr, ulong xrInstance, string functionName)
            where T : class
        {
            var functionPointer = IntPtr.Zero;
            instanceProcAddr(xrInstance, functionName, ref functionPointer);
            if (functionPointer == IntPtr.Zero)
            {
                Debug.LogError("MagicLeapWorldSpaceFeature: " + functionName + " could not be resolved");
                return null;
            }

            return Marshal.GetDelegateForFunctionPointer(functionPointer, typeof(T)) as T;
        }

        private void UpdateReadiness()
        {
            worldOriginSpaceReady = worldOriginSpaceHandle != 0 && appSpaceHandle != 0;
        }
    }
}
#endif
