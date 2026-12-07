from __future__ import annotations

import tarfile
from dataclasses import dataclass, replace
from io import BytesIO
from pathlib import Path

from numpy import array, float64
from numpy.linalg import norm
from numpy.typing import NDArray  # noqa: TID251
from placeframe_core.axis_convention import AxisConvention, basis_change_opencv_from_unity
from placeframe_core.camera_config import PinholeCameraConfig
from placeframe_core.capture_session_manifest import CaptureSessionManifest, RigCameraConfig, RigConfig
from placeframe_core.image_preprocess import canonicalize_intrinsics
from placeframe_core.transform import Float3, Float4
from pycolmap import Camera as ColmapCamera
from pycolmap import RigConfig as ColmapRigConfig
from pycolmap import RigConfigCamera as ColmapRigConfigCamera
from pycolmap import Rigid3d, Rotation3d
from scipy.spatial.transform import Rotation

from reconstructor.job_context import JobContext
from reconstructor.options_builder import OptionsBuilder
from reconstructor.shards import get_object_bytes


@dataclass(frozen=True)
class Rig:
    id: str
    ref_camera_id: str
    is_multi_camera: bool
    cameras: dict[str, tuple[RigCameraConfig, ColmapCamera]]
    colmap_rig_config: ColmapRigConfig
    frame_poses: dict[str, FramePose]


@dataclass(frozen=True)
class FramePose:
    translation: NDArray[float64]
    rotation: Rotation3d
    gravity_in_rig_local: NDArray[float64]


@dataclass(frozen=True)
class PreparedCapture:
    capture_session_directory: Path
    rigs: dict[str, Rig]
    options: OptionsBuilder
    image_list: list[tuple[str, PinholeCameraConfig]]


def prepare_capture(context: JobContext) -> PreparedCapture:
    # Download the capture session archive from the captures bucket
    print(
        f"Downloading capture session archive for capture session ID: {context.capture_session_id} "
        f"from bucket {context.captures_bucket}"
    )
    bytes = get_object_bytes(context.s3_client, context.captures_bucket, f"{context.capture_session_id}.tar")
    print(f"Downloaded capture session archive, size: {len(bytes)} bytes")

    # Extract the capture session archive into the capture session directory
    capture_session_directory = context.work_dir / "capture_session"
    with tarfile.open(fileobj=BytesIO(bytes), mode="r:*") as tar:
        tar.extractall(path=capture_session_directory)

    # Read the capture session manifest
    with open(capture_session_directory / "manifest.json", "rb") as file:
        capture_session_manifest = CaptureSessionManifest.model_validate_json(file.read().decode("utf-8"))

    # Build each rig from its frames file and drop the held-out frames
    held_out = set(context.options.held_out_frame_timestamps) if context.options.held_out_frame_timestamps else None
    rigs = {
        rig.id: build_rig(
            rig,
            capture_session_manifest.axis_convention,
            (capture_session_directory / f"{rig.id}/frames.csv").read_text(),
            held_out_frame_timestamps=held_out,
        )
        for rig in capture_session_manifest.rigs
    }

    # Decide whether the capture session is multi-camera and build the options
    is_multi_camera_capture = any(rig.is_multi_camera for rig in rigs.values())
    options = OptionsBuilder(context.options, is_multi_camera_capture=is_multi_camera_capture)

    # Filter each rig's frame poses down to its keyframes: the first frame and each later frame
    # at least keyframe_min_distance_m from the last-kept keyframe
    min_distance_m = options.keyframe_min_distance_m()
    for rig_id, rig in rigs.items():
        ordered_frame_ids = sorted(rig.frame_poses.keys(), key=int)
        kept_frame_ids = ordered_frame_ids[:1]
        if kept_frame_ids:
            last_kept_translation = rig.frame_poses[kept_frame_ids[0]].translation
            for frame_id in ordered_frame_ids[1:]:
                translation = rig.frame_poses[frame_id].translation
                if float(norm(translation - last_kept_translation)) >= min_distance_m:
                    kept_frame_ids.append(frame_id)
                    last_kept_translation = translation
        kept_frame_poses = {frame_id: pose for frame_id, pose in rig.frame_poses.items() if frame_id in kept_frame_ids}
        print(f"Rig {rig.id}: kept {len(kept_frame_poses)} of {len(ordered_frame_ids)} frames as keyframes (distance)")
        rigs[rig_id] = replace(rig, frame_poses=kept_frame_poses)

    # List every camera's image for every keyframe
    image_list = [
        (f"{rig_id}/{camera[0].id}/{frame_id}.jpg", camera[0].camera_config)
        for rig_id, rig in rigs.items()
        for camera in rig.cameras.values()
        for frame_id in rig.frame_poses.keys()
    ]

    # Return the prepared capture
    return PreparedCapture(
        capture_session_directory=capture_session_directory,
        rigs=rigs,
        options=options,
        image_list=image_list,
    )


def build_rig(
    rig_config: RigConfig,
    axis_convention: AxisConvention,
    frames_csv: str,
    held_out_frame_timestamps: set[int] | None = None,
) -> Rig:
    # Require exactly one reference sensor at the identity pose
    ref_sensors = [camera for camera in rig_config.cameras if camera.ref_sensor]
    if len(ref_sensors) != 1:
        raise ValueError(f"Rig {rig_config.id} must have exactly one reference sensor")
    ref_sensor = ref_sensors[0]
    if ref_sensor.rotation != Float4(w=1.0, x=0.0, y=0.0, z=0.0):
        raise ValueError(f"Reference sensor {ref_sensor.id} in rig {rig_config.id} must have identity rotation")
    if ref_sensor.translation != Float3(x=0.0, y=0.0, z=0.0):
        raise ValueError(f"Reference sensor {ref_sensor.id} in rig {rig_config.id} must have zero translation")

    # Restrict multi-camera rigs to the OPENCV convention
    if len(rig_config.cameras) > 1 and axis_convention != AxisConvention.OPENCV:
        raise ValueError("Rigs with multiple cameras only support OPENCV axis convention")

    # Build each camera's COLMAP camera and rig-config entry from its intrinsics and rig-relative pose
    cameras: dict[str, tuple[RigCameraConfig, ColmapCamera]] = {}
    rig_camera_configs: list[ColmapRigConfigCamera] = []
    for camera in rig_config.cameras:
        width, height, *params = canonicalize_intrinsics(camera.camera_config)
        cameras[camera.id] = (camera, ColmapCamera(width=width, height=height, model="PINHOLE", params=params))
        rig_camera_configs.append(
            ColmapRigConfigCamera(
                image_prefix=f"{rig_config.id}/{camera.id}/",
                ref_sensor=camera.ref_sensor or False,
                cam_from_rig=Rigid3d(
                    rotation=Rotation3d(
                        matrix=Rotation.from_quat([
                            camera.rotation.x,
                            camera.rotation.y,
                            camera.rotation.z,
                            camera.rotation.w,
                        ]).as_matrix()
                    ),
                    translation=array(
                        [camera.translation.x, camera.translation.y, camera.translation.z], dtype=float64
                    ).reshape(3, 1),
                ),
            )
        )
    colmap_rig_config = ColmapRigConfig(cameras=rig_camera_configs)

    # Parse each frames_csv data row and skip frames with held-out timestamps
    frame_poses: dict[str, FramePose] = {}
    for frame in frames_csv.splitlines()[1:]:
        frame_id, tx, ty, tz, qx, qy, qz, qw = frame.strip().split(",")
        if held_out_frame_timestamps is not None and int(frame_id) in held_out_frame_timestamps:
            continue

        # Convert the row's position and quaternion into translation and rotation_matrix
        translation = array([float(tx), float(ty), float(tz)], dtype=float64)
        rotation_matrix = Rotation.from_quat([float(qx), float(qy), float(qz), float(qw)]).as_matrix()

        # Move translation and rotation_matrix into the OpenCV basis when the convention is Unity
        if axis_convention == AxisConvention.UNITY:
            translation = basis_change_opencv_from_unity @ translation
            rotation_matrix = basis_change_opencv_from_unity @ rotation_matrix @ basis_change_opencv_from_unity.T

        # Record the frame pose with its rig-local gravity in frame_poses
        gravity_in_rig_local = rotation_matrix[1, :].astype(float64, copy=True)
        frame_poses[frame_id] = FramePose(
            translation=translation,
            rotation=Rotation3d(matrix=rotation_matrix),
            gravity_in_rig_local=gravity_in_rig_local,
        )

    # Assemble the Rig and flag multi-camera rigs
    return Rig(
        id=rig_config.id,
        ref_camera_id=ref_sensor.id,
        is_multi_camera=len(rig_config.cameras) > 1,
        cameras=cameras,
        colmap_rig_config=colmap_rig_config,
        frame_poses=frame_poses,
    )
