from __future__ import annotations

import tarfile
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path

from numpy import float64
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from placeframe_core.camera_config import PinholeCameraConfig
from placeframe_core.capture_session_manifest import CaptureSessionManifest

from .job_context import JobContext
from .keyframes import select_keyframes_by_distance
from .options_builder import OptionsBuilder
from .rig import Rig
from .shards import get_object_bytes


@dataclass(frozen=True)
class PreparedCapture:
    capture_session_directory: Path
    rigs: dict[str, Rig]
    options: OptionsBuilder
    image_list: list[tuple[str, PinholeCameraConfig]]


def prepare_capture(context: JobContext) -> PreparedCapture:
    print(
        f"Downloading capture session archive for capture session ID: {context.capture_session_id} "
        f"from bucket {context.captures_bucket}"
    )
    bytes = get_object_bytes(context.s3_client, context.captures_bucket, f"{context.capture_session_id}.tar")
    print(f"Downloaded capture session archive, size: {len(bytes)} bytes")
    capture_session_directory = context.work_dir / "capture_session"
    with tarfile.open(fileobj=BytesIO(bytes), mode="r:*") as tar:
        tar.extractall(path=capture_session_directory)

    with open(capture_session_directory / "manifest.json", "rb") as file:
        capture_session_manifest = CaptureSessionManifest.model_validate_json(file.read().decode("utf-8"))

    held_out = set(context.options.held_out_frame_timestamps) if context.options.held_out_frame_timestamps else None

    # Load rigs (applying axis convention transformations as needed)
    rigs = {
        rig.id: Rig(
            rig,
            capture_session_manifest.axis_convention,
            (capture_session_directory / f"{rig.id}/frames.csv").read_text(),
            held_out_frame_timestamps=held_out,
        )
        for rig in capture_session_manifest.rigs
    }

    is_multi_camera_capture = any(rig.is_multi_camera for rig in rigs.values())
    options = OptionsBuilder(context.options, is_multi_camera_capture=is_multi_camera_capture)

    for rig in rigs.values():
        ordered_frame_ids = sorted(rig.frame_poses.keys(), key=int)
        translations_by_frame_id: dict[str, NDArray[float64]] = {
            frame_id: rig.frame_poses[frame_id].translation for frame_id in ordered_frame_ids
        }
        kept_frame_ids = set(
            select_keyframes_by_distance(
                ordered_frame_ids,
                translations_by_frame_id,
                min_distance_m=options.keyframe_min_distance_m(),
            )
        )
        rig.frame_poses = {frame_id: pose for frame_id, pose in rig.frame_poses.items() if frame_id in kept_frame_ids}
        print(f"Rig {rig.id}: kept {len(rig.frame_poses)} of {len(ordered_frame_ids)} frames as keyframes (distance)")

    image_list = [
        (f"{rig_id}/{camera[0].id}/{frame_id}.jpg", camera[0].camera_config)
        for rig_id, rig in rigs.items()
        for camera in rig.cameras.values()
        for frame_id in rig.frame_poses.keys()
    ]

    return PreparedCapture(
        capture_session_directory=capture_session_directory,
        rigs=rigs,
        options=options,
        image_list=image_list,
    )
