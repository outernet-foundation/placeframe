from __future__ import annotations

import base64
import csv
import re
import subprocess
from math import ceil, radians, tan
import sys
import tarfile
import zipfile
from asyncio import gather, run, sleep, to_thread
from collections.abc import Callable, Mapping
from datetime import datetime, timezone
from dataclasses import asdict, dataclass, replace
from io import BytesIO, TextIOWrapper
from json import dumps, loads
from shutil import rmtree
from pathlib import Path
from struct import pack, unpack
from typing import Annotated, Any, NoReturn, cast
from uuid import UUID, uuid4

import matplotlib as mpl
import numpy as np
import typer
from common.limits import REQUEST_MAX_BODY_SIZE
from core.camera_config import SphericalCameraConfig
from core.capture_session_manifest import CaptureSessionManifest
from core.localization_metrics import RANSAC_THRESHOLD_DEFAULT, RETRIEVAL_TOP_K_DEFAULT
from core.camera_config import PinholeCameraConfig as CorePinholeCameraConfig
from core.image_preprocess import canonicalize_image, canonicalize_intrinsics
from panorama.projection import LAYOUTS, View as ViewT, ViewMap as ViewMapT, camera_params
from panorama.projection import layout as panorama_layout
from panorama.projection import pano_from_cam
from panorama.projection import render as panorama_render
from panorama.projection import view_map as panorama_view_map
from panorama.projection import views_by_name as panorama_views_by_name
from panorama import accel_calibration, fiducials, imu_scale, insv, tag_bundle
from panorama.accel_calibration import AccelCalibration
from panorama.insv_correction import StitchCorrection, calibration_id
from panorama.insv_selfcal import self_calibrate
from panorama.levelling import frame_turns, tilt_deg
from panorama.motion import MOTION_MEMBER, Motion, motion_bytes
from panorama.video import frames as video_frames
from panorama.video import frames_at as video_frames_at
from panorama.video import sample_frames
from panorama.video import inspect as inspect_video
from core.reconstruction_options import ReconstructionOptions as CoreReconstructionOptions
from numpy.typing import NDArray  # noqa: TID251 -- one-off visualizer, not worth shape-branding
from PIL import Image, ImageDraw, ImageFont
from scipy.spatial.transform import Rotation

mpl.use("Agg")
from matplotlib import pyplot as plt  # noqa: E402 -- backend must be selected before pyplot import

from placeframe_api_client import (
    ApiException,
    AxisConvention,
    CaptureSessionCreate,
    CaptureSessionRead,
    CaptureSessionUpdate,
    DefaultApi,
    DeviceType,
    LocalizationMapCreate,
    PinholeCameraConfig,
    ReconstructionCreate,
    ReconstructionCreateWithOptions,
    ReconstructionOptions,
    ReconstructionReadWithQueue,
    ReconstructionStatus,
)

from . import icp_align, offline_fusion
from .api_auth import authenticated_api_client

app = typer.Typer(add_completion=False, no_args_is_help=True)

# Capture tars can run into the hundreds of MB; the upload is a single request.
REQUEST_TIMEOUT = 600.0
RECONSTRUCTION_POLL_S = 5.0
RECONSTRUCTION_TIMEOUT_S = 1800.0

# The reconstructor writes the sparse point cloud as a flattened NPZ (positions + colors, no point
# IDs/tracks) at this path inside the tar, separate from the full COLMAP text model — see
# docker/reconstructor/src/reconstructor/colmap.py.
POINT_CLOUD_TAR_MEMBER = "sfm_model/points3D.npz"

# Sibling NPZ, same directory: one world_from_rig pose per registered *rig frame* (not per camera
# image — a multi-camera rig like the stereo ZED contributes one pose per synchronized frame, not
# one per image). `orientations` is xyzw (scipy Rotation.as_quat() default), matching core's
# "quaternion order is xyzw everywhere" convention — see colmap.py's write_reconstruction.
FRAME_POSES_TAR_MEMBER = "sfm_model/frame_poses.npz"

# Local cache for reconstruction exports and their rendered point clouds, keyed by reconstruction
# id. Populated once a reconstruction succeeds (see _ensure_cached_tar) so the dashboard's
# Visualize tab doesn't re-download a multi-hundred-MB tar on every "Create PNG" click.
REPO_ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = REPO_ROOT / "data"
RECONSTRUCTIONS_DIR = DATA_DIR / "reconstructions"
LOCALIZATIONS_DIR = DATA_DIR / "localizations"
# Per-image diagnostic payloads live beside a run rather than inside results.json: the
# correspondence arrays for one query outweigh every pose in the run put together.
LOCALIZATION_DETAILS_DIRNAME = "details"
# Capture tars, cached the same way and for the same reason: export-views re-renders a spherical
# capture's views from the spheres it holds, and re-downloading those for every export would be a
# multi-GB fetch per click.
CAPTURES_DIR = DATA_DIR / "captures"
# Each IMU-scaled copy's fit report, by the copy's id; also recorded in the copy's manifest.
IMU_SCALE_DIR = DATA_DIR / "imu_scale"
TAG_SCALE_DIR = DATA_DIR / "tag_scale"

# A spherical capture's spheres, as build_spherical_capture_tar writes them: one per instant, named
# by capture timestamp. The views rendered from them are what an export writes.
_SPHERE_MEMBER = re.compile(r"^rig0/camera0/\d+\.jpg$")

LOCALIZATION_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}
LOCALIZATION_THUMBNAIL_SIZE = (200, 150)
# A reconstruction frame's preview, the image the dashboard's frame scrubber shows at most of the
# page's width: wide enough to stay sharp there, small enough to fetch while scrubbing.
FRAME_PREVIEW_SIZE = (1600, 1200)

# docker/api/src/routers/reconstructions.py's METADATA_MEMBER: the tar entry naming the
# reconstruction (and so its id, which the API refuses to import twice).
TAR_METADATA_MEMBER = "metadata.json"

# "Poseless" captures: a plain sequentially-ordered folder of images with no known camera pose
# (e.g. frames extracted from a video), packaged into a monocular capture with a synthetic
# straight-line trajectory. Rig.__init__ (docker/reconstructor/src/reconstructor/rig.py) parses
# frames.csv as a fixed 7-column `timestamp_ms,tx,ty,tz,qx,qy,qz,qw` layout — there is no 3/6-column
# dispatch despite docker/reconstructor/AGENTS.md's "frames.csv schema is column-count-dispatched"
# claim, which describes an aspirational/stale schema, not the code as it stands. An identity
# quaternion keeps rotation a no-op (rig.py only uses it to derive gravity_in_rig_local, which comes
# out as OPENCV down [0, 1, 0] regardless — exactly what a stationary-gravity assumption wants).
POSELESS_IMAGE_EXTENSIONS = {".jpg", ".jpeg", ".png"}

# Metres between one synthetic frame and the next. Arbitrary in absolute terms — nothing here
# measures the scene — but deliberately a constant per frame rather than a total path length
# divided among however many frames arrived: supplying more frames should lengthen the trajectory,
# not pack it more densely. The density of the reconstruction is then whatever the caller asked for
# (a video's --stride, or the contents of an image folder) instead of a number chosen here.
POSELESS_STEP_M = 1.0
# Default milliseconds between synthetic frame timestamps; arbitrary since no real capture rate
# exists, but must be nonzero and monotonically increasing per frame for frame_id uniqueness.
POSELESS_FRAME_INTERVAL_MS = 200
# Bundle adjustment treats position priors as a quadratic PosePrior loss (docker/reconstructor's
# "priors-on vs priors-off" constraint) — with a synthetic trajectory this would inject fabricated
# geometry into BA. Inflating the prior's assumed uncertainty this far makes that loss term
# negligible, so COLMAP's own feature-matched geometry dominates instead, approximating the
# multi-camera priors-off path without touching the reconstructor itself.
POSELESS_POSE_PRIOR_SIGMA_M = 1000.0

# A spherical video is dense in time (30 fps); every fifth frame at walking pace
# leaves enough baseline between frames without uploading the whole video.
SPHERICAL_FRAME_STRIDE = 5
# Quality the capture's frames are encoded at; shared with estimate_capture_size so a
# predicted size and the real one cannot drift apart.
JPEG_QUALITY = 95
# The views a spherical capture is reconstructed through. Named because the useful panorama
# width is derived from them, so inspect-video prices exactly what reconstruct-spherical builds.
# Progress is reported on stderr, one JSON object per line behind this marker, so a caller that
# drives the CLI as a subprocess can follow a long extraction without parsing prose. stdout stays
# reserved for the command's own --json result.
PROGRESS_MARKER = "@progress "
SPHERICAL_VIEW_SIZE = 1600
SPHERICAL_VIEW_FOV_DEG = 150.0
# Mirrors ReconstructionOptions.spherical_layout's own default, used only as the fallback when
# a reconstruction's manifest predates the field.
SPHERICAL_LAYOUT = "tetrahedron"
# What a spherical capture is reconstructed with unless the caller says otherwise; a camera capture
# keeps ReconstructionOptions' own defaults. Twelve narrow views, sequential pairs only between
# neighbouring views, twice the keypoints, and the pose-consistency checks off (180 degrees),
# because an imported video's poses are a made-up straight line that never turns. For the same
# reason the position prior is made negligible: a spherical capture has one camera, so the
# reconstructor treats it as monocular and would otherwise pull bundle adjustment towards that line
# at the server's 5 cm. The dashboard's reconstruct dialog (ActionDialogs.tsx) holds the same values.
SPHERICAL_RECONSTRUCTION_DEFAULTS: dict[str, Any] = {
    "spherical_layout": "dodecahedron",
    "spherical_sequential_views": "neighbouring",
    "max_keypoints_per_image": 5000,
    "pair_vio_em_max_rotation_disagreement_deg": 180.0,
    "pair_vio_em_max_translation_direction_deg": 180.0,
    "pose_prior_position_sigma_m": POSELESS_POSE_PRIOR_SIGMA_M,
}
# The field of view each layout gets by default: a little over the narrowest that covers the sphere.
SPHERICAL_LAYOUT_FOV_DEG: dict[str, float] = {
    "tetrahedron": 150.0,
    "hexring": 150.0,
    "cube": 120.0,
    "dodecahedron": 80.0,
}


def with_spherical_defaults(overrides: dict[str, Any]) -> dict[str, Any]:
    """`overrides` filled in with the spherical defaults, the field of view following the layout."""
    merged = {**SPHERICAL_RECONSTRUCTION_DEFAULTS, **overrides}
    merged.setdefault("spherical_view_fov_deg", SPHERICAL_LAYOUT_FOV_DEG.get(merged["spherical_layout"], 150.0))
    return merged


# Where a capture goes when it is too large to pass through the API in one request body. The API
# holds a whole upload in memory, which is what REQUEST_MAX_BODY_SIZE bounds; storage itself has no
# such limit. The development stack's MinIO listens only on the Docker network, so the bytes are
# streamed through the stack's own MinIO client container, whose `local` alias compose.yml sets up.
# The capture row is then created through the API without a body (POST /capture_sessions/bulk), and
# the reconstructor fetches `<id>.tar` from this bucket exactly as it does for an uploaded capture.
# Development stack only: it needs those containers on this machine. The bucket mirrors the API's
# BUCKET (docker/api/src/routers/capture_sessions.py) and the reconstructor's CAPTURES_BUCKET.
DIRECT_STORE_CONTAINER = "placeframe-minio-logger-1"
DIRECT_STORE_BUCKET = "dev-captures"
DIRECT_STORE_RECONSTRUCTIONS_BUCKET = "dev-reconstructions"
# What a multipart body adds around the tar: boundaries and part headers, a few hundred bytes, with
# room to spare. A tar within this of the limit goes around the API rather than risk a 413.
MULTIPART_OVERHEAD_BYTES = 1024 * 1024
# The API's MIN_TEMPORAL_COVERAGE, applied here because a direct store skips the API's checks.
MIN_TEMPORAL_COVERAGE = 0.5

_NATURAL_SORT_SPLIT_RE = re.compile(r"(\d+)")


def _natural_sort_key(name: str) -> list[int | str]:
    return [int(part) if part.isdigit() else part.lower() for part in _NATURAL_SORT_SPLIT_RE.split(name)]


_TERMINAL_STATUSES = (ReconstructionStatus.SUCCEEDED, ReconstructionStatus.FAILED, ReconstructionStatus.CANCELLED)


def _cached_tar_path(reconstruction_id: UUID) -> Path:
    return RECONSTRUCTIONS_DIR / f"{reconstruction_id}.tar"


def _cached_png_path(reconstruction_id: UUID) -> Path:
    return RECONSTRUCTIONS_DIR / f"{reconstruction_id}.png"


def _cached_capture_tar_path(capture_session_id: UUID) -> Path:
    return CAPTURES_DIR / f"{capture_session_id}.tar"


async def _ensure_cached_capture_tar(api: DefaultApi, capture_session_id: UUID) -> Path:
    path = _cached_capture_tar_path(capture_session_id)
    if not path.exists():
        tar_bytes = await api.download_capture_session_tar(id=capture_session_id, _request_timeout=REQUEST_TIMEOUT)
        CAPTURES_DIR.mkdir(parents=True, exist_ok=True)
        path.write_bytes(tar_bytes)
    return path


async def _ensure_cached_tar(api: DefaultApi, reconstruction_id: UUID) -> Path:
    path = _cached_tar_path(reconstruction_id)
    if not path.exists():
        tar_bytes = await api.export_reconstruction_tar(id=reconstruction_id, _request_timeout=REQUEST_TIMEOUT)
        RECONSTRUCTIONS_DIR.mkdir(parents=True, exist_ok=True)
        path.write_bytes(tar_bytes)
    return path


async def upload_capture_session(
    api: DefaultApi,
    tar_name: str,
    tar_bytes: bytes,
    device_type: DeviceType,
    name: str,
    id: UUID | None = None,
) -> CaptureSessionRead:
    return await api.create_capture_session(
        device_type=device_type,
        data=(tar_name, tar_bytes),
        name=name,
        id=id,
        _request_timeout=REQUEST_TIMEOUT,
    )


def _validate_temporal_coverage(tar: tarfile.TarFile, capture_interval_seconds: float) -> None:
    try:
        frames_file = tar.extractfile(tar.getmember("rig0/frames.csv"))
    except KeyError:
        return
    if frames_file is None:
        return
    reader = csv.reader(TextIOWrapper(frames_file, encoding="utf-8"))
    next(reader, None)
    timestamps = [float(row[0]) for row in reader if row]
    if len(timestamps) < 2:
        return
    duration_s = (max(timestamps) - min(timestamps)) / 1000
    expected_frames = duration_s / capture_interval_seconds
    if expected_frames <= 0:
        return
    coverage = len(timestamps) / expected_frames
    if coverage < MIN_TEMPORAL_COVERAGE:
        raise ValueError(
            f"insufficient temporal coverage: {len(timestamps)} frames but {expected_frames:.0f} expected over "
            f"{duration_s:.1f}s ({coverage:.1%}); minimum is {MIN_TEMPORAL_COVERAGE:.0%}"
        )


def validate_capture_tar(tar_bytes: bytes) -> None:
    """The checks the API applies to an uploaded capture, for one that will not pass through it.

    Mirrors docker/api/src/routers/capture_sessions.py's _validate_capture_session_tar: a readable
    manifest.json that parses, and enough frames for the interval it declares.
    """
    try:
        with tarfile.open(fileobj=BytesIO(tar_bytes), mode="r:*") as tar:
            try:
                member = tar.getmember("manifest.json")
            except KeyError:
                raise ValueError("capture tar is missing manifest.json") from None
            manifest_file = tar.extractfile(member) if member.isfile() else None
            if manifest_file is None:
                raise ValueError("manifest.json is not a readable file")
            try:
                manifest = CaptureSessionManifest.model_validate_json(manifest_file.read().decode("utf-8"))
            except Exception as exception:
                raise ValueError(f"manifest.json is invalid: {exception}") from exception
            if manifest.capture_interval_seconds is not None:
                _validate_temporal_coverage(tar, manifest.capture_interval_seconds)
    except tarfile.ReadError as exception:
        raise ValueError(f"invalid tar: {exception}") from exception


def _direct_store_client(*arguments: str, stdin: bytes | None = None) -> None:
    command = ["docker", "exec", "-i", DIRECT_STORE_CONTAINER, "mc", *arguments]
    try:
        completed = subprocess.run(command, input=stdin, capture_output=True, check=False)  # noqa: S603
    except FileNotFoundError as exception:
        raise RuntimeError(
            "docker is not on PATH; a direct store needs the development stack on this machine"
        ) from exception
    if completed.returncode != 0:
        detail = completed.stderr.decode(errors="replace").strip() or f"exit status {completed.returncode}"
        raise RuntimeError(f"mc {arguments[0]} failed: {detail}")


def store_capture_directly(tar_bytes: bytes, capture_id: UUID) -> None:
    """Stream a capture tar into the stack's captures bucket, around the API's request body."""
    _direct_store_client("pipe", f"local/{DIRECT_STORE_BUCKET}/{capture_id}.tar", stdin=tar_bytes)


def remove_directly_stored_capture(capture_id: UUID) -> None:
    _direct_store_client("rm", f"local/{DIRECT_STORE_BUCKET}/{capture_id}.tar")


def store_reconstruction_directly(tar_bytes: bytes, reconstruction_id: UUID) -> int:
    """Stream every artifact of a reconstruction tar into the reconstructions bucket, where the API
    would have put it (`<id>/<member name>`), around the API's request body. Returns how many."""
    with tarfile.open(fileobj=BytesIO(tar_bytes), mode="r:*") as tar:
        members = [m for m in tar.getmembers() if m.isfile() and m.name != TAR_METADATA_MEMBER]
        for index, member in enumerate(members):
            emit_progress("uploading", index, len(members), member.name)
            handle = tar.extractfile(member)
            if handle is None:
                continue
            _direct_store_client(
                "pipe",
                f"local/{DIRECT_STORE_RECONSTRUCTIONS_BUCKET}/{reconstruction_id}/{member.name}",
                stdin=handle.read(),
            )
        emit_progress("uploading", len(members), len(members))
    return len(members)


def remove_directly_stored_reconstruction(reconstruction_id: UUID) -> None:
    _direct_store_client(
        "rm", "--recursive", "--force", f"local/{DIRECT_STORE_RECONSTRUCTIONS_BUCKET}/{reconstruction_id}/"
    )


def metadata_only_tar(tar_bytes: bytes) -> bytes:
    """The tar's metadata.json alone: an import of it inserts the rows and uploads nothing."""
    out = BytesIO()
    with (
        tarfile.open(fileobj=BytesIO(tar_bytes), mode="r:*") as source,
        tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as target,
    ):
        member = source.getmember(TAR_METADATA_MEMBER)
        target.addfile(member, source.extractfile(member))
    return out.getvalue()


async def submit_reconstruction_tar(api: DefaultApi, tar_name: str, tar_bytes: bytes) -> ReconstructionReadWithQueue:
    """Import a reconstruction tar: through the API when it fits, around it when it does not.

    A large map does not fit: the COLMAP text model of a 12-view spherical map with 5000 keypoints a
    view runs to a gigabyte on its own. The direct path stores the artifacts first and then imports
    a tar holding only metadata.json, which the API turns into the same rows without reading any
    artifact for a copy of a reconstruction here (and only frame_poses.npz, by then stored, for a
    foreign one). A failure between the two removes what was stored before the error propagates.
    """
    if len(tar_bytes) + MULTIPART_OVERHEAD_BYTES <= REQUEST_MAX_BODY_SIZE:
        return await api.import_reconstruction_tar(data=(tar_name, tar_bytes), _request_timeout=REQUEST_TIMEOUT)
    reconstruction_id = _tar_metadata_id(tar_bytes)
    if reconstruction_id is None:
        raise ValueError(f"{tar_name} has no readable {TAR_METADATA_MEMBER}")
    typer.echo(
        f"{tar_name} is {_format_size(len(tar_bytes))}, over the {_format_size(REQUEST_MAX_BODY_SIZE)} upload limit; "
        "storing its artifacts directly (development stack only)",
        err=True,
    )
    await to_thread(store_reconstruction_directly, tar_bytes, reconstruction_id)
    try:
        return await api.import_reconstruction_tar(
            data=(tar_name, metadata_only_tar(tar_bytes)), _request_timeout=REQUEST_TIMEOUT
        )
    except Exception:
        await to_thread(remove_directly_stored_reconstruction, reconstruction_id)
        raise


def direct_store_wanted(direct: bool | None, size_bytes: int) -> bool:
    """Whether a capture of this size goes around the API: asked for, or needed because it would not fit."""
    return size_bytes > REQUEST_MAX_BODY_SIZE if direct is None else direct


def _announce_direct_store(estimate: CaptureSizeEstimate, direct: bool | None) -> None:
    """Say up front how an estimated capture will reach the stack, or refuse one that cannot.

    Decided from the estimate so a build that cannot land is never started; the final decision is
    made again on the real size in submit_capture, which only matters at the boundary.
    """
    if not estimate.over_limit:
        return
    if direct is False:
        raise typer.BadParameter(
            f"a capture of {estimate.describe()} exceeds the {_format_size(REQUEST_MAX_BODY_SIZE)} upload limit "
            "and --no-direct forbids storing it directly; raise --stride or lower --max-width"
        )
    typer.echo(
        f"over the {_format_size(REQUEST_MAX_BODY_SIZE)} upload limit, so the capture will be stored directly "
        "in the stack's storage (development stack only)",
        err=True,
    )


async def submit_capture(api: DefaultApi, name: str, tar_bytes: bytes, direct: bool) -> CaptureSessionRead:
    """Get a capture tar into the stack: through the API when it fits, around it when it does not.

    The direct path stores the bytes first and creates the row second, so a failure between the
    two leaves an object with no row; it is removed before the error propagates.
    """
    if not direct:
        return await upload_capture_session(api, f"{name}.tar", tar_bytes, DeviceType.ARFOUNDATION, name)
    validate_capture_tar(tar_bytes)
    capture_id = uuid4()
    await to_thread(store_capture_directly, tar_bytes, capture_id)
    try:
        created = await api.create_capture_sessions(
            [
                CaptureSessionCreate(
                    id=capture_id, device_type=DeviceType.ARFOUNDATION, name=name, size_bytes=len(tar_bytes)
                )
            ],
            _request_timeout=REQUEST_TIMEOUT,
        )
    except Exception:
        await to_thread(remove_directly_stored_capture, capture_id)
        raise
    return created[0]


# Frames sampled to size a capture. JPEG size depends on what is in the picture, so this measures
# the real thing rather than assuming bytes per pixel. The samples are spread across the whole
# video: the opening frames of a walk-through are not representative of it, and sizing from them
# alone underestimates -- the wrong direction to err next to a hard limit.
SIZE_SAMPLE_FRAMES = 8
# A tar member costs a 512-byte header and pads its data to the next 512-byte block.
TAR_BLOCK = 512


@dataclass(frozen=True)
class CaptureSizeEstimate:
    """What a capture built with these settings would weigh, against what the API accepts."""

    frames: int
    width: int
    height: int
    bytes_per_frame: int

    @property
    def total_bytes(self) -> int:
        per_member = self.bytes_per_frame + TAR_BLOCK + (-self.bytes_per_frame % TAR_BLOCK)
        return self.frames * per_member

    @property
    def over_limit(self) -> bool:
        return self.total_bytes > REQUEST_MAX_BODY_SIZE

    def describe(self) -> str:
        arithmetic = (
            f"{self.frames} frames x {_format_size(self.bytes_per_frame)} at {self.width}x{self.height}"
            f" = {_format_size(self.total_bytes)}"
        )
        limit = f"limit {_format_size(REQUEST_MAX_BODY_SIZE)}"
        return f"{arithmetic} ({limit}{'; OVER' if self.over_limit else ''})"


def emit_progress(phase: str, current: int | None = None, total: int | None = None, detail: str | None = None) -> None:
    """Report where a long command has got to, for whoever is driving it."""
    payload: dict[str, Any] = {"phase": phase}
    if current is not None:
        payload["current"] = current
    if total is not None:
        payload["total"] = total
    if detail is not None:
        payload["detail"] = detail
    typer.echo(f"{PROGRESS_MARKER}{dumps(payload)}", err=True)


def useful_pano_width(view_size: int, view_fov_deg: float) -> int:
    """Panorama width whose detail a view of this size and field of view can actually use.

    A view samples view_size pixels across view_fov_deg degrees; an equirectangular
    frame spans 360. Supplying more than this is detail render() throws away, paid
    for in every byte uploaded and every frame decoded.
    """
    return round(360 * view_size / view_fov_deg)


def estimate_capture_size(video_path: Path, stride: int, max_width: int) -> CaptureSizeEstimate:
    """Measure a few frames at the requested settings and extrapolate the capture.

    Cheap enough to run before every build, and before a caller commits to one:
    the API rejects an oversized body outright, and a capture that only reveals
    its size once uploaded wastes the whole extraction.
    """
    info = inspect_video(video_path)
    width = min(max_width, info.width) if max_width else info.width
    height = width // 2
    sizes: list[int] = []
    for frame in sample_frames(video_path, SIZE_SAMPLE_FRAMES, width):
        image = Image.fromarray(frame[:, :, ::-1])
        if image.width != width:
            image = image.resize((width, height), Image.Resampling.LANCZOS)
        encoded = BytesIO()
        image.save(encoded, format="JPEG", quality=JPEG_QUALITY)
        sizes.append(encoded.tell())
    if not sizes:
        raise ValueError(f"No frames decoded from {video_path}")
    return CaptureSizeEstimate(
        frames=-(-info.frame_count // stride),
        width=width,
        height=height,
        bytes_per_frame=sum(sizes) // len(sizes),
    )


def default_tag_dense_stride(stride: int) -> int:
    """Around a tag, sample four times as often as elsewhere."""
    return max(1, stride // 4)


def build_spherical_capture_tar(
    video_path: Path,
    stride: int,
    max_width: int,
    on_frame: Callable[[int, int], None] | None = None,
    insv_width: int | None = None,
    tag_dense_stride: int | None = None,
    on_tag_frame: Callable[[int, int], None] | None = None,
    metres_per_map_unit: float | None = None,
    insv_correction: StitchCorrection | None = None,
    accel: AccelCalibration | None = None,
    level: bool = False,
    workers: int = 1,
) -> tuple[bytes, int, str]:
    """Package a spherical video as a capture: one equirectangular frame per instant.

    The frames are uploaded as the camera recorded them; the views a
    reconstructor can model are rendered from them at reconstruction time, so
    the layout stays a per-reconstruction choice (ReconstructionOptions'
    spherical_* fields) rather than something baked into the capture.

    With `tag_dense_stride`, every sampled frame is searched for AprilTags, and around each
    frame one is found in the video is sampled again every `tag_dense_stride` frames (see
    fiducials.dense_frame_indices). Each spherical frame is a keyframe (the placeholder path steps
    one keyframe spacing per frame), so the added frames all reach the map. The frames near tags are
    searched once more on the sphere at full resolution, and those sightings, in the sphere's own
    axes, go into the capture as rig0/<fiducials.SIGHTINGS_MEMBER> for `tag-scale` to fit.

    An .insv also gets rig0/<insv.LENS_GEOMETRY_MEMBER>: where its lens 1 looks and sits relative to
    lens 0. The reconstructor models the offset only with `metres_per_map_unit`, the map's units.
    `insv_correction` stitches its frames with the camera's rolling shutter and lens errors removed,
    over `workers` processes. `accel` corrects the IMU the capture carries. `level` turns each frame
    upright as it is stitched and stores the turns with the IMU, for the reconstructor to undo when it
    fits the scale; the lens geometry is then left out, being fixed to the camera and not the frame.
    """
    if insv_correction is not None and not insv.is_insv(video_path):
        raise ValueError(f"--insv-correction applies only to an Insta360 .insv; {video_path.name} is not one")
    if level and insv_correction is None:
        raise ValueError("--level needs --insv-correction: the frames are turned in its stitch")
    turns = frame_turns(video_path, insv_correction.gyro_offset_s, accel) if level and insv_correction else None
    info = inspect_video(video_path)
    if not info.is_spherical:
        raise ValueError(
            f"{video_path.name} declares no spherical projection (no sv3d box), so it is an ordinary video; "
            "only spherical captures are supported here"
        )
    if not info.is_equirectangular:
        raise ValueError(f"{video_path.name} is {info.projection}; only EQUIRECTANGULAR frames are supported")

    frame_interval_ms = 1000.0 * stride / info.fps
    width = min(max_width, info.width) if max_width else info.width
    if insv_width:
        # An .insv is stitched here, sampling each lens once at whatever width is asked for, so
        # unlike a decoded mp4 it can be made wider than its native width without a second resample.
        if not insv.is_insv(video_path):
            raise ValueError(f"--insv-width applies only to an Insta360 .insv; {video_path.name} is not one")
        width = insv_width
    height = width // 2

    manifest = {
        "axis_convention": "OPENCV",
        "rigs": [
            {
                "id": "rig0",
                "cameras": [
                    {
                        "id": "camera0",
                        "ref_sensor": True,
                        "rotation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
                        "translation": {"x": 0.0, "y": 0.0, "z": 0.0},
                        # No focal length: a sphere is not a perspective image.
                        "camera_config": {
                            "orientation": "TOP_LEFT",
                            "width": width,
                            "height": height,
                            "projection": "EQUIRECTANGULAR",
                        },
                    }
                ],
            }
        ],
        "capture_interval_seconds": frame_interval_ms / 1000.0,
    }

    buffer = BytesIO()
    timestamps: list[int] = []
    timestamps_by_index: dict[int, int] = {}
    coarse_detector: fiducials.TagDetector | None = None
    tag_hits: list[int] = []
    with tarfile.open(fileobj=buffer, mode="w") as tar:

        def add_bytes(name: str, data: bytes) -> None:
            info_member = tarfile.TarInfo(name=name)
            info_member.size = len(data)
            tar.addfile(info_member, BytesIO(data))

        def add_frame(timestamp_ms: int, frame: NDArray[np.uint8]) -> None:
            image = Image.fromarray(frame[:, :, ::-1])  # decoded BGR; PIL wants RGB
            if image.width != width:  # an .insv is already stitched at `width`
                image = image.resize((width, height), Image.Resampling.LANCZOS)
            encoded = BytesIO()
            image.save(encoded, format="JPEG", quality=JPEG_QUALITY)
            add_bytes(f"rig0/camera0/{timestamp_ms}.jpg", encoded.getvalue())

        expected = -(-info.frame_count // stride)
        for index, frame in video_frames(video_path, stride, width, insv_correction, turns, workers):
            if on_frame is not None:
                on_frame(len(timestamps), expected)
            timestamp_ms = round(index * 1000 / info.fps)
            timestamps.append(timestamp_ms)
            timestamps_by_index[index] = timestamp_ms
            if tag_dense_stride is not None:
                grey = _grey_from_bgr(frame)
                if coarse_detector is None or coarse_detector.pano_width != grey.shape[1]:
                    coarse_detector = fiducials.TagDetector(grey.shape[1], grey.shape[0], reference=None)
                if coarse_detector.detect(grey, timestamp_ms):
                    tag_hits.append(index)
            add_frame(timestamp_ms, frame)

        if not timestamps:
            raise ValueError(f"No frames decoded from {video_path}")

        tag_summary = ""
        if tag_dense_stride is not None:
            added, sightings, record = _sample_around_tags(
                video_path,
                info.fps,
                info.frame_count,
                stride,
                tag_dense_stride,
                tag_hits,
                set(timestamps_by_index),
                add_frame,
                on_tag_frame,
                insv_correction,
                turns,
            )
            for index in added:
                timestamp_ms = round(index * 1000 / info.fps)
                timestamps_by_index[index] = timestamp_ms
                timestamps.append(timestamp_ms)
            timestamps.sort()
            if record is not None:
                add_bytes(f"rig0/{fiducials.SIGHTINGS_MEMBER}", dumps(record).encode())
            tag_ids = sorted({s.tag_id for s in sightings})
            tag_summary = (
                f"; tags {tag_ids} seen in {len(tag_hits)} sampled frames, {len(added)} frames added around them, "
                f"{len(sightings)} full-resolution sightings"
                if tag_hits
                else "; no tags seen"
            )

        # Same synthetic straight-line trajectory as an image folder, for the same
        # reason: a video carries no poses, and keyframe selection needs translations.
        frame_lines = ["timestamp_ms,tx,ty,tz,qx,qy,qz,qw"]
        frame_lines += [
            f"{timestamp},{index * POSELESS_STEP_M:.6f},0,0,0,0,0,1" for index, timestamp in enumerate(timestamps)
        ]
        add_bytes("rig0/frames.csv", ("\n".join(frame_lines) + "\n").encode())
        # An .insv's own IMU and frame times, which the reconstructor fits the map's metric scale
        # from (panorama.imu_scale). A Studio export carries neither, and its stabilised frames
        # could not be synced to them anyway.
        if insv.is_insv(video_path):
            motion = _insv_motion(video_path, timestamps_by_index, accel, turns)
            add_bytes(f"rig0/{MOTION_MEMBER}", motion_bytes(motion))
            # Its two lenses, which the reconstructor can model as separate centres (lens 1 sits
            # ~31 mm behind lens 0) once it knows the map's units.
            if turns is None:
                add_bytes(
                    f"rig0/{insv.LENS_GEOMETRY_MEMBER}",
                    dumps(insv.lens_geometry(video_path, metres_per_map_unit)).encode(),
                )
        add_bytes("manifest.json", dumps(manifest).encode())

    summary = (
        f"{len(timestamps)} frames at {width}x{height} (every {stride} of {info.frame_count}, {info.fps:g} fps)"
        + ("; rolling shutter and lens errors corrected" if insv_correction is not None else "")
        + ("; accelerometer corrected" if accel is not None else "")
        + (
            f"; levelled (turned {float(np.median(tilt)):.0f} deg median, {float(tilt.max()):.0f} deg at most)"
            if (tilt := None if turns is None else tilt_deg(turns[list(timestamps_by_index)])) is not None
            else ""
        )
        + tag_summary
    )
    return buffer.getvalue(), len(timestamps), summary


def _insv_motion(
    video: Path,
    timestamps_by_index: dict[int, int],
    accel: AccelCalibration | None,
    turns: NDArray[np.float64] | None,
) -> Motion:
    """The .insv's motion as a capture carries it: `turns` has one entry per frame of the video."""
    motion = insv.read_motion(video, timestamps_by_index)
    return replace(
        motion,
        imu=motion.imu if accel is None else accel.apply(motion.imu),
        frame_turns=None if turns is None else turns[sorted(timestamps_by_index)],
    )


def _grey_from_bgr(frame: NDArray[np.uint8]) -> NDArray[np.uint8]:
    weights = np.array([0.114, 0.587, 0.299])  # BGR, as OpenCV's own conversion weighs them
    return np.asarray(np.clip(frame.astype(np.float32) @ weights, 0, 255).round(), dtype=np.uint8)


def _sample_around_tags(
    video_path: Path,
    fps: float,
    frame_count: int,
    stride: int,
    dense_stride: int,
    tag_hits: list[int],
    sampled: set[int],
    add_frame: Callable[[int, NDArray[np.uint8]], None],
    on_tag_frame: Callable[[int, int], None] | None,
    insv_correction: StitchCorrection | None = None,
    turns: NDArray[np.float64] | None = None,
) -> tuple[list[int], list[fiducials.TagSighting], dict[str, Any] | None]:
    """Add frames around the sampled frames a tag was seen in, and measure every frame near a tag.

    Returns the video frame indices added, the full-resolution sightings, and the record stored in
    the capture (None when no tag was seen).
    """
    if not tag_hits:
        return [], [], None
    added = fiducials.dense_frame_indices(tag_hits, stride, dense_stride, frame_count)
    near = sorted(set(added) | {index for index in sampled if any(abs(index - hit) <= stride for hit in tag_hits)})
    detector: fiducials.TagDetector | None = None
    sightings: list[fiducials.TagSighting] = []
    added_set = set(added)
    # No width hint: an .insv is stitched at its native width, other videos come at their own, so
    # the tags are measured on every pixel the camera has; the stored copy is scaled to the capture's.
    for done, (index, frame) in enumerate(video_frames_at(video_path, near, correction=insv_correction, turns=turns)):
        timestamp_ms = round(index * 1000 / fps)
        grey = _grey_from_bgr(frame)
        if detector is None:
            detector = fiducials.TagDetector(grey.shape[1], grey.shape[0], reference=None)
        sightings += detector.detect(grey, timestamp_ms)
        if index in added_set:
            add_frame(timestamp_ms, frame)
        if on_tag_frame is not None:
            on_tag_frame(done + 1, len(near))
    record: dict[str, Any] = {
        "family": fiducials.TAG_FAMILY,
        "axes": "sphere",
        "sphere_width": None if detector is None else detector.pano_width,
        "base_stride": stride,
        "dense_stride": dense_stride,
        "frames_added": len(added),
        "sightings": fiducials.sightings_record(sightings),
    }
    return added, sightings, record


def poseless_image_paths(image_dir: Path) -> list[Path]:
    """The folder's images, in the order they are taken to have been captured."""
    images = sorted(
        (p for p in image_dir.iterdir() if p.is_file() and p.suffix.lower() in POSELESS_IMAGE_EXTENSIONS),
        key=lambda p: _natural_sort_key(p.name),
    )
    if not images:
        raise ValueError(f"No images (.jpg/.jpeg/.png) found in {image_dir}")
    return images


def build_poseless_capture_tar(
    image_dir: Path,
    focal_length: float,
    frame_interval_ms: int = POSELESS_FRAME_INTERVAL_MS,
) -> tuple[bytes, int]:
    images = poseless_image_paths(image_dir)

    with Image.open(images[0]) as first_image:
        width, height = first_image.size

    manifest = {
        "axis_convention": "OPENCV",
        "rigs": [
            {
                "id": "rig0",
                "cameras": [
                    {
                        "id": "camera0",
                        "ref_sensor": True,
                        "rotation": {"x": 0.0, "y": 0.0, "z": 0.0, "w": 1.0},
                        "translation": {"x": 0.0, "y": 0.0, "z": 0.0},
                        "camera_config": {
                            "orientation": "TOP_LEFT",
                            "width": width,
                            "height": height,
                            # No calibration exists for an arbitrary image folder, so the caller
                            # supplies a real (or best-estimated, e.g. from a known FOV) focal
                            # length in pixels rather than the tool guessing one — a wrong fx/fy
                            # distorts scale/geometry, and unit-aspect-ratio guesses (fx=fy=width)
                            # are frequently far off for wide/fisheye-ish lenses.
                            "fx": focal_length,
                            "fy": focal_length,
                            "cx": width / 2.0,
                            "cy": height / 2.0,
                        },
                    }
                ],
            }
        ],
        "capture_interval_seconds": frame_interval_ms / 1000.0,
    }

    # Straight-line synthetic trajectory, one POSELESS_STEP_M step per image. How many of these
    # frames survive keyframe selection is set by the reconstruction's keyframe_min_distance_m,
    # which keyframe_min_distance_m derives from the caller's --target-keyframes.
    frame_lines = ["timestamp_ms,tx,ty,tz,qx,qy,qz,qw"]
    for index in range(len(images)):
        timestamp_ms = index * frame_interval_ms
        frame_lines.append(f"{timestamp_ms},{index * POSELESS_STEP_M:.6f},0,0,0,0,0,1")
    frames_csv = "\n".join(frame_lines) + "\n"

    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as tar:

        def add_bytes(name: str, data: bytes) -> None:
            info = tarfile.TarInfo(name=name)
            info.size = len(data)
            tar.addfile(info, BytesIO(data))

        add_bytes("manifest.json", dumps(manifest).encode())
        add_bytes("rig0/frames.csv", frames_csv.encode())
        for index, image_path in enumerate(images):
            timestamp_ms = index * frame_interval_ms
            tar.add(image_path, arcname=f"rig0/camera0/{timestamp_ms}.jpg")

    return buffer.getvalue(), len(images)


async def create_reconstruction(
    api: DefaultApi,
    capture_session_id: UUID,
    options: ReconstructionOptions,
    wait: bool,
    timeout_s: float = RECONSTRUCTION_TIMEOUT_S,
) -> ReconstructionReadWithQueue:
    # create_reconstruction both creates the row and queues it for the reconstructor to pick up
    # over the lease-server poll (worker-pull architecture — see docker/AGENTS.md); there is no
    # separate "start" call.
    reconstruction = await api.create_reconstruction(
        ReconstructionCreateWithOptions(
            create=ReconstructionCreate(capture_session_id=capture_session_id),
            options=options,
        )
    )
    if not wait:
        return reconstruction

    elapsed = 0.0
    while reconstruction.status not in _TERMINAL_STATUSES:
        if elapsed >= timeout_s:
            raise TimeoutError(f"Reconstruction {reconstruction.id} did not finish within {timeout_s}s")
        await sleep(RECONSTRUCTION_POLL_S)
        elapsed += RECONSTRUCTION_POLL_S
        reconstruction = await api.get_reconstruction(id=reconstruction.id)
    if reconstruction.status == ReconstructionStatus.SUCCEEDED:
        await _ensure_cached_tar(api, reconstruction.id)
    return reconstruction


def _parse_options(options_json: str | None) -> ReconstructionOptions:
    return ReconstructionOptions.model_validate(loads(options_json)) if options_json else ReconstructionOptions()


def keyframe_min_distance_m(frame_count: int, target_keyframes: int | None) -> float:
    """Threshold that keeps every supplied frame, or thins them towards `target_keyframes`.

    select_keyframes_by_distance (docker/reconstructor/src/reconstructor/keyframes.py) keeps a frame
    iff its distance from the last kept one is >= this. Every frame of the synthetic trajectory sits
    POSELESS_STEP_M from its predecessor, so a threshold of k steps keeps exactly every k-th frame;
    the half-step slack keeps the comparison clear of float equality.

    Only whole values of k are reachable, so a target is approached rather than hit: 73 frames
    towards 30 keeps every 2nd, giving 37. Thinning is the caller's explicit request, so landing on
    the nearest achievable count beats silently quantising the count they asked for.
    """
    if target_keyframes is None or frame_count <= target_keyframes:
        return POSELESS_STEP_M / 2
    every = max(1, round((frame_count - 1) / (target_keyframes - 1)))
    return (every - 0.5) * POSELESS_STEP_M


def _poseless_options(
    options_json: str | None, frame_count: int, target_keyframes: int | None
) -> ReconstructionOptions:
    overrides: dict[str, Any] = loads(options_json) if options_json else {}
    overrides.setdefault("pose_prior_position_sigma_m", POSELESS_POSE_PRIOR_SIGMA_M)
    overrides.setdefault("keyframe_min_distance_m", keyframe_min_distance_m(frame_count, target_keyframes))
    return ReconstructionOptions.model_validate(overrides)


def _metrics(reconstruction: ReconstructionReadWithQueue) -> dict[str, Any]:
    metrics: dict[str, Any] = reconstruction.manifest.get("metrics") or {}
    return metrics


def _capture_to_dict(session: CaptureSessionRead) -> dict[str, Any]:
    return {
        "id": str(session.id),
        "name": session.name,
        "device_type": session.device_type.value,
        "size_bytes": session.size_bytes,
        "recorded_at": session.recorded_at.isoformat(),
    }


# Server defaults for every ReconstructionOptions field (core's model: the generated client's omits
# fields whose default is None). Reconstructions of one capture differ only by their options, so
# the dashboard shows each one's departures from these.
_DEFAULT_OPTIONS: dict[str, Any] = CoreReconstructionOptions().model_dump(mode="json")


def _options_diff(options: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in options.items() if k not in _DEFAULT_OPTIONS or _DEFAULT_OPTIONS[k] != v}


def _reconstruction_to_dict(reconstruction: ReconstructionReadWithQueue) -> dict[str, Any]:
    metrics = _metrics(reconstruction)
    options: dict[str, Any] = reconstruction.manifest.get("options") or {}
    tar_path = _cached_tar_path(reconstruction.id)
    png_path = _cached_png_path(reconstruction.id)
    return {
        "id": str(reconstruction.id),
        "capture_session_id": (str(reconstruction.capture_session_id) if reconstruction.capture_session_id else None),
        "status": reconstruction.status.value,
        "created_at": reconstruction.created_at.isoformat(),
        "error": reconstruction.error,
        "progress_current": reconstruction.progress_current,
        "progress_total": reconstruction.progress_total,
        "queue_position": reconstruction.queue_position,
        "queue_depth": reconstruction.queue_depth,
        "map_point_count": metrics.get("map_point_count"),
        "map_image_count": metrics.get("map_image_count"),
        "options": options,
        "options_diff": _options_diff(options),
        # A copy made by transform-reconstruction carries what it was aligned to; the dashboard
        # shows the label in place of the bare id so the copy and its source can be told apart.
        "label": reconstruction.manifest.get("label"),
        "alignment": reconstruction.manifest.get("alignment"),
        # Set by the reconstructor on a capture that carries its IMU: whether the map came out in
        # metres, and if not, why (docker/reconstructor's imu_scaling).
        "imu_scale": (
            {
                "applied": metrics["imu_scale_applied"],
                "rejected_because": metrics.get("imu_scale_rejected_because"),
                "m_per_unit": metrics.get("imu_scale_m_per_unit"),
                "sigma_m_per_unit": metrics.get("imu_scale_sigma_m_per_unit"),
            }
            if metrics.get("imu_scale_applied") is not None
            else None
        ),
        # Frame ids where the map's path jumps (the reconstructor's rough_path.path_jumps): [] when
        # none was found, None on a map built before the check.
        "path_jump_frames": metrics.get("path_jump_frames"),
        "imu_scale_variation": metrics.get("imu_scale_variation"),
        "cached_tar_path": str(tar_path) if tar_path.exists() else None,
        "cached_png_path": str(png_path) if png_path.exists() else None,
    }


# Best-effort: a failure fetching either the manifest or frames.csv for a capture shouldn't abort
# listing every reconstruction, so both halves degrade to None independently rather than raising.
async def _fetch_capture_frame_stats(api: DefaultApi, capture_session_id: UUID) -> tuple[bool | None, int | None]:
    is_stereo: bool | None = None
    total_frame_count: int | None = None
    try:
        manifest_bytes = await api.get_capture_session_manifest_file(id=capture_session_id)
        manifest = CaptureSessionManifest.model_validate_json(manifest_bytes)
        if manifest.rigs:
            is_stereo = len(manifest.rigs[0].cameras) > 1
    except ApiException:
        pass
    try:
        # One row per captured *rig* frame (not per camera image) — see docker/AGENTS.md's
        # frames.csv schema note. This is the total-captured-frames denominator; map_image_count
        # (already on every row) is registered *images*, so dividing the two would double-count
        # for a stereo rig. registered_frame_count (below) is the matching rig-frame numerator.
        csv_bytes = await api.get_capture_session_frames_csv(id=capture_session_id)
        lines = csv_bytes.decode().strip().splitlines()
        total_frame_count = max(0, len(lines) - 1)
    except ApiException:
        pass
    return is_stereo, total_frame_count


# Only populated when the reconstruction's tar is already cached locally — reading frame_poses.npz
# out of a not-yet-downloaded multi-hundred-MB reconstruction tar just to report a count would be a
# surprise download triggered by a dashboard page load. Reconstructions created via the dashboard's
# Reconstruct tab already get their tar cached automatically once they succeed (see
# dashboard/backend's _run_reconstruct_job), so this is populated for those without extra action.
def _registered_frame_count(reconstruction_id: UUID) -> int | None:
    cached = _cached_tar_path(reconstruction_id)
    if not cached.exists():
        return None
    try:
        with tarfile.open(cached, "r") as tar:
            pose_member = tar.extractfile(FRAME_POSES_TAR_MEMBER)
            if pose_member is None:
                return None
            pose_data = np.load(BytesIO(pose_member.read()))
            return int(pose_data["positions"].shape[0])
    except (tarfile.TarError, OSError):
        return None


async def _enrich_reconstruction_rows(
    rows: list[ReconstructionReadWithQueue], frame_stats: bool = True
) -> list[dict[str, Any]]:
    capture_ids = {r.capture_session_id for r in rows if r.capture_session_id is not None}
    stats: dict[UUID, tuple[bool | None, int | None]] = {}
    capture_names: dict[UUID, str] = {}
    published: dict[UUID, UUID] = {}
    async with authenticated_api_client() as api:
        # Which reconstructions are published to devices. One unfiltered call rather than one per
        # row, and best-effort: a listing that fails leaves every row looking unpublished, which
        # shows the publish action rather than hiding it.
        try:
            published = {m.reconstruction_id: m.id for m in await api.get_localization_maps()}
        except ApiException:
            pass
        for capture_id in capture_ids if frame_stats else ():
            stats[capture_id] = await _fetch_capture_frame_stats(api, capture_id)
        # Names label reconstructions in the dashboard's pickers — an imported reconstruction's
        # stand-in capture session is named after its tar. One call; best-effort like the stats.
        try:
            capture_names = {s.id: s.name for s in await api.get_capture_sessions(_request_timeout=REQUEST_TIMEOUT)}
        except ApiException:
            pass

    entries: list[dict[str, Any]] = []
    for r in rows:
        entry = _reconstruction_to_dict(r)
        entry["capture_name"] = capture_names.get(r.capture_session_id) if r.capture_session_id else None
        is_stereo, total_frame_count = (
            stats.get(r.capture_session_id, (None, None))
            if r.capture_session_id
            else (
                None,
                None,
            )
        )
        entry["is_stereo"] = is_stereo
        entry["total_frame_count"] = total_frame_count
        entry["registered_frame_count"] = _registered_frame_count(r.id)
        entry["localization_map_id"] = str(published[r.id]) if r.id in published else None
        entries.append(entry)
    return entries


@app.command()
def captures(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of a table")] = False,
    spherical_check: Annotated[
        bool,
        typer.Option(
            "--spherical-check/--no-spherical-check",
            help="With --json, also report whether each capture is spherical (one manifest fetch per capture)",
        ),
    ] = True,
) -> None:
    sessions = sorted(run(_list_captures()), key=lambda s: s.recorded_at, reverse=True)
    if json_output:
        flags = run(spherical_flags(sessions)) if spherical_check else [None] * len(sessions)
        typer.echo(dumps([{**_capture_to_dict(s), "is_spherical": f} for s, f in zip(sessions, flags, strict=True)]))
        return
    _print_table(
        ["ID", "Name", "Device", "Size", "Recorded"],
        [
            [str(s.id), s.name, s.device_type.value, _format_size(s.size_bytes), s.recorded_at.date().isoformat()]
            for s in sessions
        ],
    )


async def _capture_info(capture_session_id: UUID) -> dict[str, Any]:
    async with authenticated_api_client() as api:
        try:
            manifest_bytes = await api.get_capture_session_manifest_file(id=capture_session_id)
        except ApiException as exception:
            _fail(exception)
    manifest = CaptureSessionManifest.model_validate_json(manifest_bytes)
    cameras = [camera for rig in manifest.rigs for camera in rig.cameras]
    spherical = [c for c in cameras if isinstance(c.camera_config, SphericalCameraConfig)]
    config = spherical[0].camera_config if spherical else None
    return {
        "id": str(capture_session_id),
        # Whether a capture is spherical is recorded nowhere but its manifest -- there is no column
        # for it and a 360 capture uploads as ARFoundation like any other -- so the camera config's
        # own type is the answer.
        "is_spherical": bool(spherical),
        "projection": getattr(config, "projection", None),
        # The frames as stored, which is what --max-width settled on at import: it cannot be
        # changed now without extracting the source video again.
        "frame_width": getattr(config, "width", None),
        "frame_height": getattr(config, "height", None),
        "capture_interval_seconds": manifest.capture_interval_seconds,
        "camera_count": len(cameras),
    }


@app.command(name="capture-info")
def capture_info(
    capture_session_id: Annotated[UUID, typer.Argument(help="Capture session to inspect")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """What kind of capture this is, from its manifest: spherical or not, and its frame geometry."""
    result = run(_capture_info(capture_session_id))
    if json_output:
        typer.echo(dumps(result))
        return
    kind = f"spherical ({result['projection']})" if result["is_spherical"] else "not spherical"
    typer.echo(f"{capture_session_id}: {kind}, frames {result['frame_width']}x{result['frame_height']}")


@app.command()
def reconstructions(
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of a table")] = False,
    frame_stats: Annotated[
        bool,
        typer.Option(
            "--frame-stats/--no-frame-stats",
            help="With --json, also fetch each capture's mono/stereo and frame count (slow: the API streams "
            "through each capture tar to find them)",
        ),
    ] = True,
) -> None:
    rows = sorted(run(_list_reconstructions()), key=lambda r: r.created_at, reverse=True)
    if json_output:
        # Stereo/mono + frame-usage stats are only fetched for --json (the dashboard's consumption
        # path) — they cost extra API round trips (capture manifest, frames.csv) per unique capture
        # that the plain-text table below has no use for.
        typer.echo(dumps(run(_enrich_reconstruction_rows(rows, frame_stats))))
        return
    _print_table(
        ["ID", "Capture ID", "Status", "Created", "Map points"],
        [
            [
                str(r.id),
                str(r.capture_session_id) if r.capture_session_id else "—",
                r.status.value,
                r.created_at.date().isoformat(),
                str(_metrics(r).get("map_point_count") or "—"),
            ]
            for r in rows
        ],
    )


@app.command()
def maps(json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of a table")] = False) -> None:
    """List the maps published to devices -- what a capture tool's map picker can offer."""
    rows = run(_list_maps())
    if json_output:
        typer.echo(dumps(rows))
        return
    _print_table(
        ["ID", "Name", "Reconstruction", "Capture", "Placed"],
        [
            [
                r["id"],
                r["name"] or "—",
                r["reconstruction_id"][:8],
                r["capture_name"] or "—",
                "identity" if r["is_identity_placement"] else "moved",
            ]
            for r in rows
        ],
    )


@app.command(name="publish-map")
def publish_map(
    reconstruction_id: Annotated[UUID, typer.Argument(help="Succeeded reconstruction to publish to devices")],
    name: Annotated[str | None, typer.Option(help="Name for the map; defaults to the capture's name")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """Publish a reconstruction as a localization map, making it selectable on a device.

    Publishing builds nothing: the artifacts a device localizes against were written when the
    reconstruction succeeded. It records that this map is one to offer, and where its frame sits.
    """
    row = run(_publish_map(reconstruction_id, name))
    if json_output:
        typer.echo(dumps(row))
        return
    typer.echo(f"Published reconstruction {reconstruction_id} as map {row['id']} ({row['name'] or 'unnamed'})")


@app.command(name="unpublish-map")
def unpublish_map(
    map_id: Annotated[UUID, typer.Argument(help="Localization map to withdraw from devices")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """Withdraw a map from devices. The reconstruction and its stored artifacts are untouched."""
    run(_unpublish_map(map_id))
    if json_output:
        typer.echo(dumps({"id": str(map_id), "unpublished": True}))
        return
    typer.echo(f"Unpublished map {map_id}; its reconstruction is untouched")


@app.command(name="delete-reconstruction")
def delete_reconstruction(
    reconstruction_id: Annotated[UUID, typer.Argument(help="Reconstruction to permanently delete")],
    cascade: Annotated[
        bool,
        typer.Option(
            "--cascade",
            help="Also delete what depends on it: its localization map (the API refuses the delete while one "
            "exists), this machine's cached tar/PNG, and its local localization runs",
        ),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    # The API refuses to delete a reconstruction with an associated LocalizationMap (a 404-shaped
    # error, oddly — see docker/api/src/routers/reconstructions.py's delete_reconstruction), which
    # in practice only ever exists once someone has run `localize` against this reconstruction.
    removed = run(_delete_reconstruction(reconstruction_id, cascade))
    if json_output:
        typer.echo(dumps({"id": str(reconstruction_id), "deleted": True, **removed}))
        return
    typer.echo(f"Deleted reconstruction {reconstruction_id} and its stored map data")
    if cascade:
        typer.echo(f"  localization map: {'deleted' if removed['localization_map'] else 'none'}")
        typer.echo(f"  local runs deleted: {len(removed['localization_runs'])}")
        typer.echo(f"  local cache files deleted: {removed['cached_files']}")


# The worker container of the development stack. Cancelling marks the row; the worker only notices
# at its next progress write, which during bundle adjustment can be an hour away. Restarting the
# container takes the eviction path (requeue, which is a no-op for a cancelled row, then exit), so
# the GPU is free at once. Development stack only, like DIRECT_STORE_CONTAINER.
RECONSTRUCTOR_CONTAINER_PREFIX = "placeframe-reconstructor-"


def _restart_reconstructor_container() -> str | None:
    """Restart the stack's reconstructor container; returns its name, or None if there is none."""
    listed = subprocess.run(  # noqa: S603
        ["docker", "ps", "--filter", f"name={RECONSTRUCTOR_CONTAINER_PREFIX}", "--format", "{{.Names}}"],
        capture_output=True,
        text=True,
        check=False,
    )
    names = [n for n in listed.stdout.split() if n.startswith(RECONSTRUCTOR_CONTAINER_PREFIX)]
    if listed.returncode != 0 or not names:
        return None
    subprocess.run(["docker", "restart", names[0]], capture_output=True, check=True)  # noqa: S603
    return names[0]


async def _cancel_reconstruction(
    reconstruction_id: UUID, stop_worker: bool | None
) -> tuple[dict[str, Any], str | None]:
    async with authenticated_api_client() as api:
        try:
            before = await api.get_reconstruction(reconstruction_id)
            reconstruction = await api.cancel_reconstruction(reconstruction_id)
        except ApiException as exception:
            _fail(exception)
    was_running = before.status not in (ReconstructionStatus.QUEUED, *_TERMINAL_STATUSES)
    restarted = _restart_reconstructor_container() if (was_running if stop_worker is None else stop_worker) else None
    return _reconstruction_to_dict(reconstruction), restarted


@app.command(name="cancel-reconstruction")
def cancel_reconstruction(
    reconstruction_id: Annotated[UUID, typer.Argument(help="Queued or running reconstruction to cancel")],
    stop_worker: Annotated[
        bool | None,
        typer.Option(
            "--stop-worker/--no-stop-worker",
            help="Restart the development stack's reconstructor container so a running job releases the GPU "
            "now rather than at its next progress write. Omitted, done exactly when the job was running",
        ),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """Cancel a queued or running reconstruction; whatever it computed is discarded."""
    reconstruction, restarted = run(_cancel_reconstruction(reconstruction_id, stop_worker))
    if json_output:
        typer.echo(dumps({**reconstruction, "worker_restarted": restarted}))
        return
    typer.echo(f"Cancelled reconstruction {reconstruction_id}")
    if restarted:
        typer.echo(f"  restarted {restarted} so the job stops now")


@app.command(name="rename-capture")
def rename_capture(
    capture_id: Annotated[UUID, typer.Argument(help="Capture session to rename")],
    name: Annotated[str, typer.Argument(help="New name")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    session = run(_rename_capture(capture_id, name))
    if json_output:
        typer.echo(dumps(_capture_to_dict(session)))
        return
    typer.echo(f"Renamed capture session {capture_id} to {session.name}")


@app.command(name="delete-capture")
def delete_capture(
    capture_id: Annotated[UUID, typer.Argument(help="Capture session to permanently delete, with its tar")],
    cascade: Annotated[
        bool,
        typer.Option(
            "--cascade",
            help="Also delete the capture's reconstructions first (each with its localization map, stored map "
            "data and local runs); without this the API refuses while any exist",
        ),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    removed = run(_delete_capture(capture_id, cascade))
    if json_output:
        typer.echo(dumps({"id": str(capture_id), "deleted": True, **removed}))
        return
    typer.echo(f"Deleted capture session {capture_id} and its tar")
    typer.echo(f"  reconstructions deleted: {len(removed['reconstructions'])}")


@app.command()
def upload(
    tar_path: Annotated[Path, typer.Argument(help="Path to the capture session .tar")],
    device_type: Annotated[DeviceType, typer.Option(help="Device that produced the capture")] = DeviceType.ZED,
    name: Annotated[str | None, typer.Option(help="Capture session name; defaults to the tar's filename stem")] = None,
    id: Annotated[UUID | None, typer.Option(help="Capture session id; server assigns one if omitted")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    session = run(_upload(tar_path.name, tar_path.read_bytes(), device_type, name or tar_path.stem, id))
    if json_output:
        typer.echo(
            dumps({
                "id": str(session.id),
                "name": session.name,
                "device_type": session.device_type.value,
                "size_bytes": session.size_bytes,
            })
        )
        return
    typer.echo(f"Uploaded capture session {session.id} ({session.name}, {session.size_bytes} bytes)")


@app.command(name="import-reconstruction")
def import_reconstruction(
    tar_path: Annotated[
        Path, typer.Argument(help="Reconstruction tar (metadata.json + artifacts); its stem names the map")
    ],
    new_id: Annotated[
        bool,
        typer.Option(
            "--new-id",
            help="Import as a separate copy: give the reconstruction a fresh id instead of the one in the tar "
            "(which can only be imported once)",
        ),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    reconstruction = run(_import_reconstruction(tar_path.name, tar_path.read_bytes(), new_id))
    if json_output:
        typer.echo(dumps(_reconstruction_to_dict(reconstruction)))
        return
    typer.echo(f"Imported reconstruction {reconstruction.id} (capture session {reconstruction.capture_session_id})")


@app.command(name="transform-reconstruction")
def transform_reconstruction(
    reconstruction_id: Annotated[UUID, typer.Argument(help="Reconstruction to copy under a similarity transform")],
    sim3_path: Annotated[
        Path,
        typer.Option(
            "--sim3",
            help="JSON with the transform X' = scale * R @ X + translation: keys scale (float), R (3x3), "
            "translation (3); any other keys (yaw_deg, source, ...) are recorded with the copy",
        ),
    ],
    label: Annotated[str, typer.Option("--label", help="Shown in the dashboard in place of the bare id")],
    aligned_to: Annotated[
        UUID | None,
        typer.Option("--aligned-to", help="The reconstruction whose frame the transform maps into, for the record"),
    ] = None,
    viewer_only: Annotated[
        bool,
        typer.Option(
            "--viewer-only",
            help="Keep only what the dashboard viewer reads (the point cloud and camera poses, a few MB) and "
            "drop the matching artifacts and the COLMAP text model. The copy then cannot be published as a "
            "localization map, and the dashboard says so. The way past the API's request-body limit for a "
            "large map (a 5000-keypoint tar runs over 1 GB).",
        ),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """Import a transformed copy of a reconstruction, under the same capture, with a fresh id.

    Every pose and point of the model is moved by the transform -- the npz files the viewer reads
    and the COLMAP text model the localizer reads -- so the copy is a valid model in the target
    frame. The use: a single-walk Insta360 map has no metric scale, and a Sim(3) fitted against a
    Zed map (see data/visualizations/usq_quality_compare/icp) puts it in the Zed's frame and metres.
    """
    sim3 = loads(sim3_path.read_text())
    transform = (
        float(sim3["scale"]),
        np.asarray(sim3["R"], dtype=np.float64),
        np.asarray(sim3["translation"], dtype=np.float64),
    )
    record = {k: v for k, v in sim3.items() if k != "R"}
    record["R"] = transform[1].tolist()
    record["source_reconstruction_id"] = str(reconstruction_id)
    if aligned_to is not None:
        record["aligned_to_reconstruction_id"] = str(aligned_to)
    record["viewer_only"] = viewer_only
    reconstruction = run(_transform_reconstruction(reconstruction_id, transform, label, record, viewer_only))
    if json_output:
        typer.echo(dumps(_reconstruction_to_dict(reconstruction)))
        return
    typer.echo(f"Imported transformed copy {reconstruction.id} ({label}) of {reconstruction_id}")


@app.command(name="icp-align")
def icp_align_command(
    candidate_id: Annotated[UUID, typer.Argument(help="Reconstruction to move onto the reference")],
    reference_id: Annotated[UUID, typer.Option("--reference", help="Reconstruction whose frame the copy lands in")],
    placement_json: Annotated[
        str,
        typer.Option(
            "--placement",
            help="Starting placement of the candidate, as the align page saves it: JSON with yaw_deg, "
            "translation [x, y, z] and scale, meaning p' = yaw(scale * p) + translation",
        ),
    ],
    fit_scale: Annotated[
        bool,
        typer.Option(
            "--fit-scale/--fixed-scale",
            help="Let ICP adjust the scale (a map with no metric scale, e.g. an Insta360 one), or keep the "
            "placement's (a stereo map, metric already)",
        ),
    ] = True,
    label: Annotated[str | None, typer.Option(help="Shown in the dashboard in place of the bare id")] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """Refine a placement by ICP and import the candidate, so moved, as a new reconstruction.

    The copy lands in the reference's frame and units, under the candidate's capture, with the
    transform and how well it fits recorded in its manifest. The candidate itself is untouched.
    """
    placement = loads(placement_json)
    initial: Sim3 = (
        float(placement["scale"]),
        icp_align.yaw_matrix(float(placement["yaw_deg"])),
        np.asarray(placement["translation"], dtype=np.float64),
    )
    reconstruction, record = run(_icp_align(candidate_id, reference_id, initial, fit_scale, label, placement))
    if json_output:
        typer.echo(dumps({**_reconstruction_to_dict(reconstruction), "icp": record}))
        return
    typer.echo(
        f"ICP-aligned copy {reconstruction.id} of {candidate_id} onto {reference_id}: scale {record['scale']:.4f}, "
        f"yaw {record['yaw_deg']:.2f} deg, tilt {record['tilt_deg']:.2f} deg"
    )


async def _icp_align(
    candidate_id: UUID,
    reference_id: UUID,
    initial: Sim3,
    fit_scale: bool,
    label: str | None,
    placement: dict[str, Any],
) -> tuple[ReconstructionReadWithQueue, dict[str, Any]]:
    async with authenticated_api_client() as api:
        try:
            tars: dict[UUID, Path] = {}
            for role, reconstruction_id in (("reference", reference_id), ("candidate", candidate_id)):
                emit_progress("downloading", detail=f"{role} map")
                tars[reconstruction_id] = await _ensure_cached_tar(api, reconstruction_id)
            names = {s.id: s.name for s in await api.get_capture_sessions(_request_timeout=REQUEST_TIMEOUT)}
            reference = await api.get_reconstruction(id=reference_id)
        except ApiException as exception:
            _fail(exception)
    emit_progress("fitting", 0, icp_align.steps_total())
    candidate_cloud = await to_thread(icp_align.read_cloud, tars[candidate_id])
    reference_cloud = await to_thread(icp_align.read_cloud, tars[reference_id])
    result = await to_thread(
        icp_align.icp_align,
        candidate_cloud,
        reference_cloud,
        initial,
        fit_scale,
        lambda done, total: emit_progress("fitting", done, total),
    )
    record = result.record()
    record["source"] = "align page placement refined by ICP" + ("" if fit_scale else " (scale held)")
    record["placement"] = placement
    reference_name = names.get(reference.capture_session_id) if reference.capture_session_id else None
    name = label or f"ICP match to {reference_name or str(reference_id)[:8]}"
    reconstruction = await _transform_reconstruction(
        candidate_id,
        result.transform,
        name,
        {
            **record,
            "source_reconstruction_id": str(candidate_id),
            "aligned_to_reconstruction_id": str(reference_id),
            "viewer_only": False,
        },
    )
    return reconstruction, record


@app.command(name="imu-scale")
def imu_scale_command(
    reconstruction_id: Annotated[
        UUID, typer.Argument(help="Reconstruction of a spherical capture imported from an .insv")
    ],
    video: Annotated[
        Path | None,
        typer.Option(
            "--insv",
            help="The .insv the capture was imported from. Omitted, it is the one recorded when the capture was "
            "imported on this machine",
        ),
    ] = None,
    window_s: Annotated[
        float, typer.Option("--window-s", help="Length of the windows the scale is refitted over, for the drift test")
    ] = imu_scale.DRIFT_WINDOW_S,
    accel_calibration_file: Annotated[
        Path | None,
        typer.Option(
            "--accel-calibration",
            help="Correct the accelerometer with this camera's calibrate-accelerometer file first",
        ),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """Scale a spherical map to metres from its .insv's IMU, and import it as a new reconstruction.

    The fit syncs the gyro to the map's rotations and solves the accelerometer against the
    keyframes' displacements (see imu_scale). The copy is scaled about the map's origin and turned
    so gravity is +y; it lands under the same capture, with the fit's report recorded in its
    manifest and written to data/imu_scale/<copy id>.json. The map itself is untouched.
    """
    reconstruction, report = run(_imu_scale(reconstruction_id, video, window_s, accel_calibration_file))
    if json_output:
        typer.echo(dumps({**_reconstruction_to_dict(reconstruction), "imu_scale": report}))
        return
    typer.echo(
        f"Metric copy {reconstruction.id} of {reconstruction_id}: {report['scale']:.4f} ± {report['scale_sigma']:.4f} "
        f"m per unit, path {report['path_length_m']:.1f} m, |g| free fit {report['free_gravity_norm_mps2']:.2f}, "
        f"drift p = {report['drift_p_value']:.2f}"
    )


FRAME_POSES_MEMBER = "sfm_model/frame_poses.npz"


def _calibrate_insv(tar_path: Path, video: Path, metres_per_map_unit: float | None) -> tuple[StitchCorrection, Any]:
    """insv_selfcal on a cached map of the video's uncorrected stitch."""
    with tarfile.open(tar_path) as tar:
        members = [tar.extractfile(name) for name in (FRAME_POSES_MEMBER, "metadata.json")]
        if members[0] is None or members[1] is None:
            raise ValueError(f"{tar_path.name} is not a reconstruction with frame poses")
        poses = np.load(BytesIO(members[0].read()))
        options = loads(members[1].read())["reconstruction"]["manifest"]["options"]
    order = np.argsort(poses["frame_ids"])
    frame_ids = poses["frame_ids"][order].astype(np.int64)
    fps = inspect_video(video).fps
    indices = [round(int(frame_id) * fps / 1000) for frame_id in frame_ids]
    if metres_per_map_unit is None:
        emit_progress("fitting_imu")
        report, _sim3 = _fit_imu_scale(tar_path, video, imu_scale.DRIFT_WINDOW_S)
        metres_per_map_unit = float(report["scale"])
        typer.echo(f"The IMU puts the map at {metres_per_map_unit:.3f} m per unit", err=True)
    # A map's rig frame is its layout's first view; its poses take that camera (OpenCV axes) to the world.
    lens0_from_rig = np.diag([1.0, -1.0, 1.0]) @ pano_from_cam(panorama_layout(options["spherical_layout"])[0])
    world_from_lens0 = (
        Rotation.from_quat(poses["orientations"][order].astype(np.float64)).as_matrix() @ lens0_from_rig.T
    )
    return self_calibrate(
        video,
        indices,
        world_from_lens0,
        poses["positions"][order].astype(np.float64),
        metres_per_map_unit,
        log=lambda text: emit_progress("calibrating", detail=text),
    )


@app.command(name="calibrate-insv")
def calibrate_insv(
    video: Annotated[Path, typer.Argument(help="The Insta360 .insv the map was built from")],
    reconstruction_id: Annotated[
        UUID, typer.Option("--reconstruction", help="A map of this .insv imported without --insv-correction")
    ],
    output: Annotated[Path, typer.Option("--output", help="Where to write the correction, for --insv-correction")],
    metres_per_map_unit: Annotated[
        float | None,
        typer.Option("--metres-per-map-unit", help="The map's units. Omitted, they are fitted from the .insv's IMU"),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """Find a camera's lens correction from a recording of its own, with no Insta360 Studio export.

    Once per camera: later recordings import with the file this writes. Nothing is written when the
    recording's two halves disagree about the lenses, or saw too little to tell.
    """
    video = video.expanduser()
    if not insv.is_insv(video):
        _fail_message(f"{video.name} is not an Insta360 .insv")

    async def fetch() -> Path:
        async with authenticated_api_client() as api:
            try:
                return await _ensure_cached_tar(api, reconstruction_id)
            except ApiException as exception:
                _fail(exception)

    try:
        correction, report = _calibrate_insv(run(fetch()), video, metres_per_map_unit)
    except ValueError as error:
        _fail_message(str(error))
    if json_output:
        typer.echo(dumps(report))
    else:
        for name, value in report.items():
            typer.echo(f"  {name}: {value}")
    if report["rejected_because"] is not None:
        _fail_message(f"No correction written: {report['rejected_because']}")
    source = {"source": f"calibrate-insv: {video.name}, map {reconstruction_id}", "report": report}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(dumps({**source, **correction.record()}, indent=1))
    typer.echo(f"Wrote {output}", err=json_output)


def _fit_imu_scale(
    tar_path: Path, video: Path, window_s: float, accel: AccelCalibration | None = None
) -> tuple[dict[str, Any], dict[str, Any]]:
    """imu_scale's fit of a cached map against the .insv itself, for a capture imported before
    captures carried their motion."""
    with tarfile.open(tar_path) as tar:
        member = tar.extractfile(FRAME_POSES_MEMBER)
        if member is None:
            raise ValueError(f"{tar_path.name} has no {FRAME_POSES_MEMBER}")
        poses = np.load(BytesIO(member.read()))
    frame_ids = poses["frame_ids"].astype(np.int64)
    # a video import names each frame by its timestamp, round(index * 1000 / fps) ms
    fps = inspect_video(video).fps
    motion: Motion = insv.read_motion(
        video, {round(int(frame_id) * fps / 1000): int(frame_id) for frame_id in frame_ids}
    )
    keys = imu_scale.keyframes(
        motion,
        frame_ids,
        poses["positions"].astype(np.float64),
        Rotation.from_quat(poses["orientations"].astype(np.float64)),
    )
    imu = motion.imu if accel is None else accel.apply(motion.imu)
    report, sim3 = imu_scale.fit(keys, imu, window_s)
    return {"video": str(video), **report, "rejected_because": imu_scale.rejection(report)}, sim3


async def _imu_scale(
    reconstruction_id: UUID, video: Path | None, window_s: float, accel_calibration_file: Path | None = None
) -> tuple[ReconstructionReadWithQueue, dict[str, Any]]:
    async with authenticated_api_client() as api:
        try:
            source = await api.get_reconstruction(id=reconstruction_id)
            emit_progress("downloading", detail="map")
            tar_path = await _ensure_cached_tar(api, reconstruction_id)
        except ApiException as exception:
            _fail(exception)
    recorded = read_capture_sources().get(str(source.capture_session_id))
    # An .insv passed for a capture imported from a Studio export would still sync against a
    # stabilised map, and fail quietly: refuse it on the capture's recorded source, not just the file.
    if recorded is not None and not insv.is_insv(Path(recorded)):
        _fail_message(
            f"Capture {source.capture_session_id} was imported from {Path(recorded).name}, not an .insv: its map's "
            "rotations are stabilised and no IMU can be synced to them. Reconstruct the .insv itself, or transfer "
            "the scale from a metric map of it."
        )
    if video is None:
        if recorded is None:
            _fail_message(
                f"No source video is recorded for capture {source.capture_session_id}: it was imported elsewhere or "
                "before sources were recorded. Pass the .insv it came from with --insv."
            )
        video = Path(recorded)
    video = video.expanduser()
    if not video.is_file():
        _fail_message(f"{video} does not exist")
    if not insv.is_insv(video):
        _fail_message(
            f"{video.name} is not an Insta360 .insv; only an .insv carries the IMU, and an Insta360 Studio export "
            "is stabilised, so its map's rotations no longer follow the camera"
        )
    accel: AccelCalibration | None = None
    if accel_calibration_file is not None:
        try:
            accel = _load_accel_calibration(accel_calibration_file, video)
        except (OSError, ValueError) as error:
            _fail_message(str(error))
    emit_progress("fitting_imu")
    report, sim3 = await to_thread(_fit_imu_scale, tar_path, video, window_s, accel)
    transform: Sim3 = (
        float(sim3["scale"]),
        np.asarray(sim3["R"], dtype=np.float64),
        np.asarray(sim3["translation"], dtype=np.float64),
    )
    record = {
        **sim3,
        "imu_scale": report,
        "source_reconstruction_id": str(reconstruction_id),
        "viewer_only": False,
    }
    label = f"Metric from IMU (×{report['scale']:.3f})"
    reconstruction = await _transform_reconstruction(reconstruction_id, transform, label, record)
    IMU_SCALE_DIR.mkdir(parents=True, exist_ok=True)
    (IMU_SCALE_DIR / f"{reconstruction.id}.json").write_text(
        dumps({**record, "reconstruction_id": str(reconstruction.id)}, indent=2)
    )
    return reconstruction, report


@app.command(name="tag-scale")
def tag_scale_command(
    reconstruction_id: Annotated[UUID, typer.Argument(help="Reconstruction of a capture with AprilTags in view")],
    size_m: Annotated[
        float | None,
        typer.Option(
            "--size-m",
            help="Measured edge of the tags' outer black square, in metres, for every tag --size does not name",
        ),
    ] = None,
    sizes: Annotated[
        list[str] | None,
        typer.Option("--size", help="One tag's measured edge, as ID:metres (the outer black square); repeatable"),
    ] = None,
    size_sigma_mm: Annotated[
        float,
        typer.Option("--size-sigma-mm", help="How well the tags' edges were measured, in millimetres (one sigma)"),
    ] = 1000 * fiducials.DEFAULT_SIZE_SIGMA_M,
    distances: Annotated[
        list[str] | None,
        typer.Option(
            "--distance",
            help="A measured distance between two tags' centres, as A:B:metres[:sigma_m]; repeatable",
        ),
    ] = None,
    corner_sigma_px: Annotated[
        float,
        typer.Option("--corner-sigma-px", help="Tag corner noise the bundle adjustment weights corners by, in pixels"),
    ] = tag_bundle.DEFAULT_CORNER_SIGMA_PX,
    apply: Annotated[
        bool,
        typer.Option("--apply", help="Import a copy bundle-adjusted with the tags, in metres, when the result passes"),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """Put a map into metres with AprilTags (tag36h11) of measured size seen in its capture.

    A spherical capture imported with tag sampling carries full-resolution sightings, which are used
    as they are; otherwise every registered frame is searched (a sphere's stored frames, or a pinhole
    rig's reference camera, such as a Zed's left camera).

    First each tag is fitted on its own as a square of its measured size against the map's poses,
    which says what scale each tag sees and whether they agree: tags that disagree are the map's
    drift. Then the tags go into one global bundle adjustment with every image observation: each
    tag a square held to its measured size, each measured distance between tags a constraint, and
    the map's scale left free for them to set, so the map is stretched where it drifted rather than
    scaled by one factor. The report is written to data/tag_scale/<reconstruction id>.json. With
    --apply, the adjusted map is imported as a copy when it passes; the map itself is untouched.
    """
    measured = [_parse_distance(text) for text in distances or []]
    tag_sizes = dict(_parse_size(text) for text in sizes or [])
    if size_m is None and not tag_sizes:
        _fail_message("Give the tags' measured size: --size-m for all of them, or --size ID:metres for each")
    report, reconstruction = run(
        _tag_scale(
            reconstruction_id,
            tag_bundle.TagSizes(tag_sizes, size_m, size_sigma_mm / 1000),
            measured,
            corner_sigma_px,
            apply,
        )
    )
    if json_output:
        typer.echo(dumps({"tag_scale": report, "copy": None if reconstruction is None else str(reconstruction.id)}))
        return
    initial = report["initial_scale"]
    typer.echo("Each tag on its own, against the map as it was:")
    for estimate in initial.get("estimates", []):
        typer.echo(
            f"  {estimate['source']:>16}: {estimate['metres_per_unit']:.4f} m/unit "
            f"± {100 * estimate['relative_sigma']:.2f}%"
        )
    for tag_id, reason in report["unfitted"].items():
        typer.echo(f"  tag {tag_id}: not fitted ({reason})")
    if initial.get("drift_p_value") is not None:
        typer.echo(f"  agree on one scale: p = {initial['drift_p_value']:.3g}")
    if "tags" not in report:
        typer.echo("No adjustment: " + report["rejected_because"])
        return
    reprojection = report["reprojection_error_px"]
    along = report["scale_change_along_walk"]
    typer.echo(
        f"Bundle adjustment with the tags: started from {report['initial_metres_per_unit']:.4f} m/unit; "
        f"image reprojection {reprojection['before']:.3f} -> {reprojection['after']:.3f} px; "
        f"tag corners {report['tag_rms_px']:.2f} px RMS"
    )
    if along["min"] is not None:
        typer.echo(
            f"  map stretched along the walk by {along['min']:.4f}-{along['max']:.4f} "
            f"(per {along['window_frames']} frames), {along['overall']:.4f} overall"
        )
    for tag in report["tags"]:
        refit = "" if tag["refit_scale"] is None else f", refitted alone {tag['refit_scale']:.4f}"
        typer.echo(
            f"  tag {tag['tag_id']}: {tag['sightings']} sightings, {tag['rms_px']:.2f} px RMS, "
            f"size {1000 * tag['adjusted_size_m']:.1f} mm (measured {1000 * tag['measured_size_m']:.1f}){refit}"
        )
    for distance in report["distances"]:
        typer.echo(
            f"  distance {distance['tag_a']}-{distance['tag_b']}: {distance['adjusted_m']:.3f} m "
            f"(measured {distance['measured_m']:.3f})"
        )
    if report["rejected_because"]:
        typer.echo("Not applied: " + report["rejected_because"])
    if reconstruction is not None:
        typer.echo(f"Metric copy {reconstruction.id}")


def _parse_size(text: str) -> tuple[int, float]:
    parts = text.split(":")
    if len(parts) != 2:
        _fail_message(f"--size {text!r}: expected ID:metres")
    return int(parts[0]), float(parts[1])


def _parse_distance(text: str) -> fiducials.MeasuredDistance:
    parts = text.split(":")
    if len(parts) not in (3, 4):
        _fail_message(f"--distance {text!r}: expected A:B:metres or A:B:metres:sigma_m")
    sigma = float(parts[3]) if len(parts) == 4 else fiducials.DEFAULT_DISTANCE_SIGMA_M
    return fiducials.MeasuredDistance(int(parts[0]), int(parts[1]), float(parts[2]), sigma)


def _reconstruction_reference(reconstruction_tar: Path) -> ViewT:
    """The reference view of the layout a single-rig reconstruction was built with (its rig frame)."""
    with tarfile.open(reconstruction_tar) as tar:
        member = tar.extractfile(FRAME_POSES_MEMBER)
        if member is None:
            _fail_message(f"{reconstruction_tar.name} has no {FRAME_POSES_MEMBER}")
        poses_npz = np.load(BytesIO(member.read()))
        metadata_member = tar.extractfile(TAR_METADATA_MEMBER)
        metadata: dict[str, Any] = loads(metadata_member.read()) if metadata_member is not None else {}
    if len(set(poses_npz["rig_indices"].tolist())) != 1:
        _fail_message("tag-scale handles a single-rig capture only")
    reconstruction_record: dict[str, Any] = metadata.get("reconstruction") or {}
    manifest: dict[str, Any] = reconstruction_record.get("manifest") or {}
    options: dict[str, Any] = manifest.get("options") or {}
    return panorama_layout(options.get("spherical_layout") or "dodecahedron")[0]


SFM_TEXT_MEMBERS = tuple(f"sfm_model/{name}.txt" for name in ("cameras", "frames", "images", "points3D", "rigs"))


def _adjust_with_tags(
    reconstruction_tar: Path,
    capture_tar: Path,
    sizes: tag_bundle.TagSizes,
    distances: list[fiducials.MeasuredDistance],
    corner_sigma_px: float,
    new_id: UUID | None,
) -> tuple[dict[str, Any], bytes | None]:
    """The tags' bundle adjustment of a reconstruction, and with `new_id`, the adjusted copy's tar
    when the adjustment passes."""
    import tempfile

    import pycolmap

    reference = _reconstruction_reference(reconstruction_tar)
    with tempfile.TemporaryDirectory() as work:
        model_dir = Path(work) / "model"
        model_dir.mkdir()
        emit_progress("loading", detail="map")
        with tarfile.open(reconstruction_tar) as tar:
            for name in SFM_TEXT_MEMBERS:
                member = tar.extractfile(name)
                if member is None:
                    _fail_message(f"{reconstruction_tar.name} has no {name}")
                (model_dir / Path(name).name).write_bytes(member.read())
        reconstruction = pycolmap.Reconstruction(str(model_dir))
        frame_ids = tag_bundle.adjusted_frame_ids(reconstruction)
        poses = tag_bundle.frame_poses(reconstruction, frame_ids)
        sightings, source = _capture_tag_sightings(capture_tar, poses, reference)
        emit_progress("adjusting")
        adjustment = tag_bundle.adjust(
            reconstruction, frame_ids, sightings, sizes, distances, corner_sigma_px=corner_sigma_px
        )
        report: dict[str, Any] = {
            **adjustment.report,
            "sizes_m": sizes.record(),
            "sightings_from": source,
            "family": fiducials.TAG_FAMILY,
            "frames_searched": len(poses),
            "sightings": len(sightings),
        }
        if new_id is None or adjustment.rejected_because is not None:
            return report, None
        out_dir = Path(work) / "adjusted"
        out_dir.mkdir()
        reconstruction.write_text(str(out_dir))  # pyright: ignore[reportUnknownMemberType] — upstream stub uses unparameterized os.PathLike
        record = {"tag_bundle_adjustment": report, "viewer_only": False}
        label = f"Metric from tags, bundle-adjusted (×{report['initial_metres_per_unit']:.3f} start)"
        emit_progress("writing")
        return report, _adjusted_tar(
            reconstruction_tar.read_bytes(), reconstruction, frame_ids, out_dir, new_id, label, record
        )


def _adjusted_tar(
    tar_bytes: bytes,
    reconstruction: Any,
    frame_ids: Mapping[int, int],
    model_dir: Path,
    new_id: UUID,
    label: str,
    record: dict[str, Any],
) -> bytes:
    """A copy of a reconstruction tar carrying an adjusted model: its COLMAP text files, point cloud
    and frame poses replaced, everything else (features, retrieval index) as it was."""
    poses = tag_bundle.frame_poses(reconstruction, frame_ids)
    out = BytesIO()
    with (
        tarfile.open(fileobj=BytesIO(tar_bytes), mode="r:*") as source,
        tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as target,
    ):
        for member in source:
            handle = source.extractfile(member)
            if handle is None:
                target.addfile(member)
                continue
            payload: bytes | None = None
            if member.name == TAR_METADATA_MEMBER:
                metadata = loads(handle.read())
                metadata["reconstruction"]["id"] = str(new_id)
                manifest = metadata["reconstruction"].setdefault("manifest", {})
                manifest["label"] = label
                manifest["alignment"] = record
                payload = dumps(metadata).encode()
            elif member.name in SFM_TEXT_MEMBERS:
                payload = (model_dir / Path(member.name).name).read_bytes()
            elif member.name == POINT_CLOUD_TAR_MEMBER:
                points = list(reconstruction.points3D.values())
                buffer = BytesIO()
                np.savez_compressed(
                    buffer,
                    positions=np.array([p.xyz for p in points], dtype=np.float32).reshape(-1, 3),
                    colors=np.array([p.color for p in points], dtype=np.uint8).reshape(-1, 3),
                )
                payload = buffer.getvalue()
            elif member.name == FRAME_POSES_TAR_MEMBER:
                # Same frames, same order (by rig, then capture frame id), new poses.
                data = np.load(BytesIO(handle.read()))
                arrays = {k: data[k] for k in data.files}
                rotations = np.stack([poses[int(frame_id)][0] for frame_id in data["frame_ids"]])
                arrays["positions"] = np.stack([poses[int(frame_id)][1] for frame_id in data["frame_ids"]]).astype(
                    np.float32
                )
                arrays["orientations"] = Rotation.from_matrix(rotations).as_quat().astype(np.float32)
                buffer = BytesIO()
                np.savez_compressed(buffer, **arrays)
                payload = buffer.getvalue()
            if payload is None:
                target.addfile(member, handle)
                continue
            member.size = len(payload)
            target.addfile(member, BytesIO(payload))
    return out.getvalue()


def _capture_tag_sightings(
    capture_tar: Path, poses: Mapping[int, fiducials.Pose], reference: ViewT
) -> tuple[list[fiducials.TagSighting], str]:
    """The tag sightings in a capture's registered frames, in the map's rig frame, and where they came from.

    A spherical capture's stored full-resolution sightings when it has them; otherwise found in its
    registered frames: whole spheres, or the reference camera of a pinhole rig.
    """
    with tarfile.open(capture_tar) as tar:
        manifest_member = tar.extractfile("manifest.json")
        if manifest_member is None:
            _fail_message(f"{capture_tar.name} has no manifest.json")
        manifest: dict[str, Any] = loads(manifest_member.read())
        rig = manifest["rigs"][0]
        camera = next(c for c in rig["cameras"] if c.get("ref_sensor"))
        config: dict[str, Any] = camera["camera_config"]
        prefix = f"{rig['id']}/{camera['id']}/"
        stored = (
            tar.extractfile(f"{rig['id']}/{fiducials.SIGHTINGS_MEMBER}")
            if config.get("projection") == "EQUIRECTANGULAR"
            and f"{rig['id']}/{fiducials.SIGHTINGS_MEMBER}" in tar.getnames()
            else None
        )
        if stored is not None:
            record: dict[str, Any] = loads(stored.read())
            found = fiducials.sightings_from_record(record["sightings"])
            return fiducials.reframe([s for s in found if s.frame_id in poses], reference), "stored full-resolution"

        members = [
            m
            for m in tar.getmembers()
            if m.isfile() and m.name.startswith(prefix) and m.name.endswith(".jpg") and Path(m.name).stem.isdigit()
        ]
        members = sorted((m for m in members if int(Path(m.name).stem) in poses), key=lambda m: int(Path(m.name).stem))
        sightings: list[fiducials.TagSighting] = []
        detector: fiducials.TagDetector | fiducials.PinholeTagDetector | None = None
        spherical = config.get("projection") == "EQUIRECTANGULAR"
        if not spherical:
            # As the reconstructor sees the image: turned upright and resized, intrinsics to match.
            width, height, fx, fy, cx, cy = canonicalize_intrinsics(CorePinholeCameraConfig.model_validate(config))
            detector = fiducials.PinholeTagDetector(width, height, fx, fy, cx, cy)
        for index, member in enumerate(members):
            data = tar.extractfile(member)
            assert data is not None
            if spherical:
                with Image.open(data) as opened:
                    frame = np.asarray(opened.convert("L"))
                if detector is None:
                    detector = fiducials.TagDetector(frame.shape[1], frame.shape[0], reference)
            else:
                frame = np.asarray(canonicalize_image(data.read(), config["orientation"]).convert("L"))
            assert detector is not None
            sightings += detector.detect(frame, int(Path(member.name).stem))
            emit_progress("detecting_tags", index + 1, len(members))
    return sightings, "stored frames" if spherical else f"{camera['id']} images"


async def _tag_scale(
    reconstruction_id: UUID,
    sizes: tag_bundle.TagSizes,
    distances: list[fiducials.MeasuredDistance],
    corner_sigma_px: float,
    apply: bool,
) -> tuple[dict[str, Any], ReconstructionReadWithQueue | None]:
    async with authenticated_api_client() as api:
        try:
            source = await api.get_reconstruction(id=reconstruction_id)
            emit_progress("downloading", detail="map")
            reconstruction_tar = await _ensure_cached_tar(api, reconstruction_id)
            if source.capture_session_id is None:
                _fail_message(f"Reconstruction {reconstruction_id} has no capture to search for tags")
            emit_progress("downloading", detail="capture")
            capture_tar = await _ensure_cached_capture_tar(api, source.capture_session_id)
        except ApiException as exception:
            _fail(exception)
    new_id = uuid4() if apply else None
    report, tar_bytes = await to_thread(
        _adjust_with_tags, reconstruction_tar, capture_tar, sizes, distances, corner_sigma_px, new_id
    )
    report["reconstruction_id"] = str(reconstruction_id)
    TAG_SCALE_DIR.mkdir(parents=True, exist_ok=True)
    (TAG_SCALE_DIR / f"{reconstruction_id}.json").write_text(dumps(report, indent=2))
    if tar_bytes is None:
        return report, None
    async with authenticated_api_client() as api:
        try:
            return report, await submit_reconstruction_tar(api, f"{new_id}.tar", tar_bytes)
        except ApiException as exception:
            _fail(exception)


@app.command()
def reconstruct(
    capture_id: Annotated[UUID, typer.Argument(help="Capture session to reconstruct")],
    options_json: Annotated[
        str | None, typer.Option(help="JSON overrides for ReconstructionOptions; server defaults for the rest")
    ] = None,
    wait: Annotated[bool, typer.Option(help="Poll until the reconstruction reaches a terminal status")] = False,
    timeout_s: Annotated[float, typer.Option(help="Seconds to wait for --wait before giving up")] = (
        RECONSTRUCTION_TIMEOUT_S
    ),
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    overrides: dict[str, Any] = loads(options_json) if options_json else {}
    # Telling a spherical capture apart costs a manifest fetch (several seconds), so it is skipped
    # when the caller has already chosen every value the defaults would fill, as the dashboard does.
    if (
        not SPHERICAL_RECONSTRUCTION_DEFAULTS.keys() <= overrides.keys()
        and run(_capture_info(capture_id))["is_spherical"]
    ):
        overrides = with_spherical_defaults(overrides)
    options = ReconstructionOptions.model_validate(overrides)
    reconstruction = run(_reconstruct(capture_id, options, wait, timeout_s))
    _report_reconstruction(reconstruction, json_output)


@app.command(name="reconstruct-poseless")
def reconstruct_poseless(
    image_dir: Annotated[
        Path, typer.Argument(help="Directory of sequentially-ordered, poseless images (.jpg/.jpeg/.png)")
    ],
    name: Annotated[str, typer.Option(help="Capture session name")],
    focal_length: Annotated[
        float,
        typer.Option(
            help="Focal length in pixels, used for both fx and fy (no calibration exists for an arbitrary "
            "image folder, so this must be supplied rather than guessed)"
        ),
    ],
    target_keyframes: Annotated[
        int | None,
        typer.Option(
            help="Thin the folder down to about this many keyframes by keeping every k-th image. "
            "Omit to reconstruct every image supplied, which is what choosing the folder's contents "
            "already asked for"
        ),
    ] = None,
    frame_interval_ms: Annotated[
        int, typer.Option(help="Synthetic milliseconds between frames; arbitrary, just needs to be nonzero")
    ] = POSELESS_FRAME_INTERVAL_MS,
    options_json: Annotated[
        str | None,
        typer.Option(
            help="JSON overrides for ReconstructionOptions; pose_prior_position_sigma_m defaults to "
            f"{POSELESS_POSE_PRIOR_SIGMA_M} unless overridden here, to neutralize the synthetic trajectory's "
            "influence on bundle adjustment"
        ),
    ] = None,
    capture_id: Annotated[
        UUID | None,
        typer.Option(
            help="Reconstruct this already-uploaded capture of the folder instead of packaging and uploading a "
            "new one (its focal length is fixed at upload, so --focal-length is not re-applied)"
        ),
    ] = None,
    wait: Annotated[bool, typer.Option(help="Poll until the reconstruction reaches a terminal status")] = False,
    timeout_s: Annotated[float, typer.Option(help="Seconds to wait for --wait before giving up")] = (
        RECONSTRUCTION_TIMEOUT_S
    ),
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    reconstruction = run(
        _reconstruct_poseless(
            image_dir,
            name,
            focal_length,
            _poseless_options(options_json, len(poseless_image_paths(image_dir)), target_keyframes),
            frame_interval_ms,
            wait,
            timeout_s,
            capture_id,
        )
    )
    _report_reconstruction(reconstruction, json_output)


@app.command(name="inspect-video")
def inspect_video_command(
    video: Annotated[Path, typer.Argument(help="Video file to inspect")],
    stride: Annotated[int, typer.Option(help="Keep every Nth frame, for the capture-size estimate")] = (
        SPHERICAL_FRAME_STRIDE
    ),
    max_width: Annotated[
        int | None,
        typer.Option(
            help="Downscale width for the estimate. Omitted, it matches reconstruct-spherical's own default "
            "(the width the views can use); 0 keeps the camera's own resolution"
        ),
    ] = None,
    estimate_size: Annotated[
        bool,
        typer.Option(
            "--estimate/--no-estimate",
            help="Measure what a capture would weigh. Costs a few frame decodes, so a caller that only "
            "needs the projection can skip it",
        ),
    ] = True,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """Size, frame rate, length, the declared projection, and what a capture would weigh.

    The size is measured, not assumed: a few frames are encoded at the requested
    settings and extrapolated, so a caller can see it clear (or exceed) the API's
    body limit before committing to an extraction.
    """
    info = inspect_video(video)
    resolved_max_width = (
        max_width if max_width is not None else useful_pano_width(SPHERICAL_VIEW_SIZE, SPHERICAL_VIEW_FOV_DEG)
    )
    estimate = estimate_capture_size(video, stride, resolved_max_width) if info.is_spherical and estimate_size else None
    payload: dict[str, Any] = {
        "path": str(video),
        "width": info.width,
        "height": info.height,
        "fps": info.fps,
        "frame_count": info.frame_count,
        "duration_s": info.duration_s,
        "projection": info.projection,
        "is_spherical": info.is_spherical,
        "limit_bytes": REQUEST_MAX_BODY_SIZE,
    }
    if estimate is not None:
        payload["capture"] = {
            "stride": stride,
            "max_width": resolved_max_width,
            "frames": estimate.frames,
            "width": estimate.width,
            "height": estimate.height,
            "bytes_per_frame": estimate.bytes_per_frame,
            "total_bytes": estimate.total_bytes,
            "over_limit": estimate.over_limit,
        }
    if json_output:
        typer.echo(dumps(payload))
        return
    typer.echo(f"{video.name}: {info.width}x{info.height}, {info.fps:g} fps, {info.frame_count} frames")
    typer.echo(f"  projection: {info.projection or 'none declared (an ordinary video)'}")
    if estimate is not None:
        typer.echo(f"  capture at --stride {stride} --max-width {resolved_max_width}: {estimate.describe()}")


# Distance within which an aligned merge pairs frames of different captures. Wide enough to cover
# a coarse placement's error -- the fit that produced one of these left a 6.8 m median residual
# over the frames it matched -- and narrow enough that a capture on the far side of the site is
# not paired with this one.
ALIGNED_MERGE_PAIR_DISTANCE_M = 15.0


def _apply_yaw(yaw_deg: float, scale: float, translation: tuple[float, float, float], frames_csv: str) -> str:
    """Restate a capture's frames.csv in the aligned frame.

    Positions are rotated about the up axis and shifted; rotations are turned by the same yaw, so
    world_from_rig still means the same thing in the new frame. Gravity needs no attention: it is
    derived from the rotation's second row, and a yaw about the up axis leaves world-down where it
    was -- which is exactly why the alignment is allowed only that one rotation.
    """
    yaw = Rotation.from_euler("y", yaw_deg, degrees=True)
    rotation = yaw.as_matrix()
    lines = frames_csv.splitlines()
    out = [lines[0]]
    for line in lines[1:]:
        if not line.strip():
            continue
        fields = line.split(",")
        position = rotation @ (scale * np.array([float(fields[1]), float(fields[2]), float(fields[3])]))
        moved = position + np.array(translation)
        values = [fields[0], *(f"{v:.6f}" for v in moved)]
        if len(fields) >= 8:
            turned = (yaw * Rotation.from_quat([float(f) for f in fields[4:8]])).as_quat()
            values += [f"{v:.9f}" for v in turned]
        else:
            values += fields[4:]
        out.append(",".join(values))
    return "\n".join(out) + "\n"


@app.command(name="merge-aligned")
def merge_aligned(
    alignment_path: Annotated[Path, typer.Argument(help="Alignment JSON written by the dashboard's align page")],
    name: Annotated[str | None, typer.Option(help="Name for the merged capture; defaults to the alignment's")] = None,
    pair_distance_m: Annotated[
        float, typer.Option(help="Pair frames of different captures within this many metres of each other")
    ] = ALIGNED_MERGE_PAIR_DISTANCE_M,
    reconstruct: Annotated[bool, typer.Option(help="Create a reconstruction from the merged capture")] = True,
    stride: Annotated[
        int,
        typer.Option(
            "--stride",
            help="Keep every Nth frame of each capture. The merge is uploaded as one body, so a "
            "large merge has to be thinned to fit; the reconstructor drops close-together frames "
            "anyway (keyframe_min_distance_m), so the first frames lost are ones it would not use.",
        ),
    ] = 1,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """Merge the captures behind an alignment into one, with their priors in a common frame.

    Each capture becomes its own rig, so its own trajectory and calibration stay its own, and its
    frames.csv is restated in the aligned frame. That common frame is the whole point: it lets the
    reconstructor pair frames of different captures by how close they are, which is the one piece
    of evidence retrieval does not have and the reason two walks through the same corner can end up
    sharing almost nothing.
    """
    alignment = loads(alignment_path.read_text())
    result = run(
        _merge_aligned(
            alignment, name or alignment.get("name") or "aligned merge", pair_distance_m, reconstruct, stride
        )
    )
    if json_output:
        typer.echo(dumps(result))
        return
    typer.echo(f"Merged capture {result['capture_session_id']} from {len(alignment['maps'])} captures")
    if result.get("reconstruction_id"):
        typer.echo(f"Reconstruction {result['reconstruction_id']} queued")


# How much of the body limit a merge aims to fill. The slack covers what thinning does not shrink
# -- manifests, frames.csv, tar padding -- and frames heavier than their capture's average.
MERGE_SIZE_MARGIN = 0.9


def _stride_to_fit(total_bytes: int, stride: int) -> int:
    """Smallest stride at or above `stride` whose share of `total_bytes` fits in one request body.

    Frame images are nearly all of a capture's bytes and are what thinning drops, so the merged
    size falls about linearly with the stride. Never below the stride asked for: this only ever
    thins further than requested.
    """
    budget = REQUEST_MAX_BODY_SIZE * MERGE_SIZE_MARGIN
    return max(stride, 1, ceil(total_bytes / budget))


def _kept_frames(frames_csv: str, stride: int) -> set[str]:
    """Timestamps surviving `stride`, read from a rig's frames.csv (first column, after the header)."""
    rows = frames_csv.splitlines()
    stamps = [row.split(",")[0] for row in rows[1:] if row.strip()]
    return set(stamps[::stride])


def _thin_frames_csv(frames_csv: str, kept: set[str]) -> str:
    rows = frames_csv.splitlines()
    body = [row for row in rows[1:] if row.strip() and row.split(",")[0] in kept]
    return "\n".join([rows[0], *body]) + "\n"


async def _merge_aligned(
    alignment: dict[str, Any], name: str, pair_distance_m: float, reconstruct: bool, stride: int
) -> dict[str, Any]:
    async with authenticated_api_client() as api:
        try:
            # Price the merge before downloading any of it. The sizes the API already knows settle
            # the stride, so an oversized merge is thinned up front rather than built over minutes
            # and then refused -- and the thinning is announced, because it is not what was asked for.
            captures: list[tuple[dict[str, Any], UUID]] = []
            total_bytes = 0
            for entry in alignment["maps"]:
                reconstruction = await api.get_reconstruction(id=UUID(entry["reconstruction_id"]))
                capture_id = reconstruction.capture_session_id
                if capture_id is None:
                    raise RuntimeError(f"Reconstruction {entry['reconstruction_id']} has no capture to merge")
                session = await api.get_capture_session(id=capture_id)
                total_bytes += session.size_bytes or 0
                captures.append((entry, capture_id))

            requested_stride = stride
            stride = _stride_to_fit(total_bytes, stride)
            if stride > requested_stride:
                typer.echo(
                    f"Warning: these captures total {_format_size(total_bytes)}, over the "
                    f"{_format_size(REQUEST_MAX_BODY_SIZE)} the API accepts in one body. Keeping every "
                    f"{stride} frames instead of every {requested_stride} so the merge fits. The "
                    f"reconstructor drops frames closer together than keyframe_min_distance_m anyway, "
                    f"so the frames lost first are ones it would not have used.",
                    err=True,
                )

            merged_manifest: dict[str, Any] | None = None
            members: list[tuple[str, bytes]] = []
            # Rigs are numbered across the whole merge, not per capture: a capture that is itself a
            # merge brings several, and they all have to end up with ids of their own.
            next_rig = 0
            for index, (entry, capture_id) in enumerate(captures):
                emit_progress("downloading", index, len(captures), "captures")
                tar_bytes = await api.download_capture_session_tar(id=capture_id, _request_timeout=REQUEST_TIMEOUT)
                with tarfile.open(fileobj=BytesIO(tar_bytes)) as tar:
                    manifest = loads(tar.extractfile("manifest.json").read())  # pyright: ignore[reportOptionalMemberAccess]
                    if merged_manifest is None:
                        merged_manifest = {
                            "axis_convention": manifest["axis_convention"],
                            "capture_interval_seconds": manifest["capture_interval_seconds"],
                            "rigs": [],
                        }
                    elif manifest["axis_convention"] != merged_manifest["axis_convention"]:
                        raise RuntimeError("Captures disagree about their axis convention; they cannot be merged")
                    # Every rig this capture carries, not just the first: a capture that is itself a
                    # merge has one per capture that went into it, and renaming only the first left
                    # the rest out of the manifest with their members colliding with the renamed ones.
                    rig_ids: dict[str, str] = {}
                    for source_rig in manifest["rigs"]:
                        rig_ids[source_rig["id"]] = f"rig{next_rig}"
                        source_rig["id"] = f"rig{next_rig}"
                        merged_manifest["rigs"].append(source_rig)
                        next_rig += 1

                    # Which frames survive the stride, decided per rig from its own frames.csv so a
                    # kept image always has the row that says where it was taken.
                    kept: dict[str, set[str]] = {}
                    if stride > 1:
                        for member in tar.getmembers():
                            if member.isfile() and member.name.endswith("frames.csv"):
                                csv_text = tar.extractfile(member).read().decode()  # pyright: ignore[reportOptionalMemberAccess]
                                kept[member.name.partition("/")[0]] = _kept_frames(csv_text, stride)

                    for member in tar.getmembers():
                        if member.name == "manifest.json" or not member.isfile():
                            continue
                        source_id, _, rest = member.name.partition("/")
                        if source_id not in rig_ids:
                            raise RuntimeError(f"Capture {capture_id} has {member.name}, which belongs to no rig")
                        data = tar.extractfile(member).read()  # pyright: ignore[reportOptionalMemberAccess]
                        if member.name.endswith("frames.csv"):
                            if source_id in kept:
                                data = _thin_frames_csv(data.decode(), kept[source_id]).encode()
                            data = _apply_yaw(
                                float(entry["yaw_deg"]),
                                float(entry.get("scale", 1.0)),
                                tuple(float(v) for v in entry["translation"]),  # pyright: ignore[reportArgumentType]
                                data.decode(),
                            ).encode()
                        elif source_id in kept:
                            # Frame images are named for their timestamp; anything else a capture
                            # carries (a recording, a calibration blob) is not a frame and is kept.
                            stem = Path(rest).stem
                            if stem.isdigit() and stem not in kept[source_id]:
                                continue
                        members.append((f"{rig_ids[source_id]}/{rest}", data))
                typer.echo(f"  {capture_id} -> {', '.join(rig_ids.values())} ({len(members)} members so far)", err=True)

            assert merged_manifest is not None
            buffer = BytesIO()
            with tarfile.open(fileobj=buffer, mode="w") as tar:
                for member_name, data in [("manifest.json", dumps(merged_manifest).encode()), *members]:
                    info = tarfile.TarInfo(name=member_name)
                    info.size = len(data)
                    tar.addfile(info, BytesIO(data))
            tar_bytes = buffer.getvalue()
            typer.echo(f"Merged capture is {_format_size(len(tar_bytes))}", err=True)
            # Checked here rather than met as a failed upload: the API rejects an oversized body by
            # closing the connection, which reaches the caller as a read error with nothing in it to
            # say what was wrong -- after the minutes the merge just spent.
            if len(tar_bytes) > REQUEST_MAX_BODY_SIZE:
                # The stride was chosen from the captures' own sizes, so reaching here means those
                # sizes understated what the merge weighs -- raising it by hand is the way out.
                _fail_message(
                    f"The merged capture is {_format_size(len(tar_bytes))} even at --stride {stride}, over the "
                    f"{_format_size(REQUEST_MAX_BODY_SIZE)} the API accepts in one body. Raise --stride further, "
                    f"or merge fewer captures."
                )

            emit_progress("uploading", detail=_format_size(len(tar_bytes)))
            capture = await upload_capture_session(api, f"{name}.tar", tar_bytes, DeviceType.ZED, name)
            out: dict[str, Any] = {
                "capture_session_id": str(capture.id),
                "size_bytes": capture.size_bytes,
                "stride": stride,
                "stride_raised_from": requested_stride if stride > requested_stride else None,
            }
            if reconstruct:
                emit_progress("starting reconstruction")
                options = ReconstructionOptions(cross_rig_pair_distance_m=pair_distance_m)
                reconstruction = await create_reconstruction(api, capture.id, options, False, RECONSTRUCTION_TIMEOUT_S)
                out["reconstruction_id"] = str(reconstruction.id)
            return out
        except ApiException as exception:
            _fail(exception)


@app.command(name="reconstruct-spherical")
def reconstruct_spherical(
    video: Annotated[Path, typer.Argument(help="Spherical (360) mp4; its own metadata must declare the projection")],
    name: Annotated[str, typer.Option(help="Capture session name")],
    stride: Annotated[int, typer.Option(help="Keep every Nth video frame")] = SPHERICAL_FRAME_STRIDE,
    max_width: Annotated[
        int | None,
        typer.Option(
            help="Downscale frames to at most this width before upload. Omitted, it is the width the views can "
            "actually use (360 x --view-size / --view-fov-deg); anything above that is detail the renderer "
            "discards but the upload still carries. 0 keeps the camera's own resolution"
        ),
    ] = None,
    layout: Annotated[
        str,
        typer.Option(
            help=f"Which views to reconstruct through ({', '.join(sorted(LAYOUTS))}). tetrahedron covers the "
            "sphere with four wide views; hexring keeps six narrower views near horizontal, which suits a map "
            "whose queries are shot level and drops mostly sky; dodecahedron is twelve narrow views that cover "
            "the sphere at 75 degrees, matched at twice the angular resolution of the tetrahedron"
        ),
    ] = str(SPHERICAL_RECONSTRUCTION_DEFAULTS["spherical_layout"]),
    view_fov_deg: Annotated[
        float | None,
        typer.Option(
            help="Field of view of each rendered view; must stay under 180. Omitted, it is the layout's "
            "default (150 tetrahedron and hexring, 120 cube, 80 dodecahedron)"
        ),
    ] = None,
    view_size: Annotated[int, typer.Option(help="Pixel size of each rendered view")] = SPHERICAL_VIEW_SIZE,
    target_keyframes: Annotated[
        int | None,
        typer.Option(
            help="Thin the extracted frames down to about this many keyframes by keeping every k-th one. "
            "Omit to reconstruct every frame --stride extracted, which is what --stride already chose"
        ),
    ] = None,
    options_json: Annotated[
        str | None, typer.Option(help="JSON overrides for ReconstructionOptions; applied over the flags above")
    ] = None,
    direct: Annotated[
        bool | None,
        typer.Option(
            "--direct/--no-direct",
            help="Store the capture straight into the stack's storage and create its row without a body, "
            "around the API's request limit (development stack only). Omitted, it happens when the capture "
            "would not fit through the API",
        ),
    ] = None,
    wait: Annotated[bool, typer.Option(help="Poll until the reconstruction reaches a terminal status")] = False,
    timeout_s: Annotated[float, typer.Option(help="Seconds to wait for --wait before giving up")] = (
        RECONSTRUCTION_TIMEOUT_S
    ),
    tags: Annotated[
        bool,
        typer.Option(
            "--tags/--no-tags",
            help="Search the frames for AprilTags (tag36h11), sample the video more densely around each one, "
            "and store their full-resolution sightings for tag-scale",
        ),
    ] = True,
    tag_dense_stride: Annotated[
        int | None,
        typer.Option(
            "--tag-dense-stride",
            help="Around a tag, keep every Nth video frame. Omitted, a quarter of --stride",
        ),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    fov_deg = view_fov_deg if view_fov_deg is not None else SPHERICAL_LAYOUT_FOV_DEG.get(layout, SPHERICAL_VIEW_FOV_DEG)
    resolved_max_width = max_width if max_width is not None else useful_pano_width(view_size, fov_deg)
    # Sized before extraction rather than after: the API rejects an oversized body on its
    # Content-Length alone, so building the capture first would spend the whole extraction to
    # learn a number that a few sampled frames already tell us.
    estimate = estimate_capture_size(video, stride, resolved_max_width)
    typer.echo(f"{video.name}: {estimate.describe()}", err=True)
    _announce_direct_store(estimate, direct)
    overrides: dict[str, Any] = loads(options_json) if options_json else {}
    overrides.setdefault("spherical_layout", layout)
    overrides.setdefault("spherical_view_fov_deg", fov_deg)
    overrides.setdefault("spherical_view_size", view_size)
    overrides = with_spherical_defaults(overrides)
    if tags and target_keyframes is not None:
        # Thinning keeps every k-th frame, which would throw away the frames added around tags.
        typer.echo("--target-keyframes thins the frames added around tags too; sampling around tags is off", err=True)
        tags = False
    reconstruction = run(
        _reconstruct_spherical(
            video,
            name,
            stride,
            resolved_max_width,
            dumps(overrides),
            target_keyframes,
            wait,
            timeout_s,
            direct,
            (tag_dense_stride or default_tag_dense_stride(stride)) if tags else None,
        )
    )
    _report_reconstruction(reconstruction, json_output)


@app.command()
def visualize(
    reconstruction_id: Annotated[UUID, typer.Argument(help="Reconstruction whose point cloud to render")],
    output: Annotated[
        Path | None, typer.Option(help="Image path; defaults to data/reconstructions/<reconstruction_id>.png")
    ] = None,
    max_points: Annotated[
        int | None, typer.Option(help="Randomly subsample to at most this many points; omit to render all")
    ] = None,
    point_size: Annotated[float, typer.Option(help="Marker size in points^2")] = 0.5,
    elev: Annotated[float, typer.Option(help="Camera elevation angle in degrees")] = 20.0,
    azim: Annotated[float, typer.Option(help="Camera azimuth angle in degrees")] = -60.0,
    radius_percentile: Annotated[
        float,
        typer.Option(
            help="Percentile of distance-from-median used to frame the view; SfM point clouds tend to have "
            "a sparse noise halo far outside the mapped scene, so 100 usually frames mostly empty space"
        ),
    ] = 90.0,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    output = output or _cached_png_path(reconstruction_id)
    positions, colors = run(_fetch_point_cloud(reconstruction_id))
    rendered = _render_point_cloud(positions, colors, output, max_points, point_size, elev, azim, radius_percentile)
    if json_output:
        typer.echo(
            dumps({
                "reconstruction_id": str(reconstruction_id),
                "output": str(output),
                "point_count": len(positions),
                "rendered_point_count": rendered,
            })
        )
        return
    typer.echo(f"Rendered {rendered}/{len(positions)} points from reconstruction {reconstruction_id} to {output}")


@app.command()
def points(
    reconstruction_id: Annotated[
        UUID, typer.Argument(help="Reconstruction whose point cloud and camera poses to dump")
    ],
) -> None:
    # Raw binary on stdout, not --json: this feeds the dashboard's interactive (three.js) viewer,
    # where a compact fixed layout is cheaper to transfer and parse than JSON-encoding ~10^5-10^6
    # numbers. Layout: point_count:u32, positions:f32[point_count*3], colors:u8[point_count*3],
    # pose_count:u32, pose_positions:f32[pose_count*3], pose_orientations(xyzw):f32[pose_count*4],
    # frame_ids:f64[pose_count], rig_indices:f64[pose_count]. Poses are in capture order (rig, then
    # frame id); the rig index says which capture each belongs to, so a consumer can break the run
    # between captures and tell them apart.
    positions, colors, pose_positions, pose_orientations, frame_ids, rig_indices = run(
        _fetch_reconstruction_geometry(reconstruction_id)
    )
    stdout = sys.stdout.buffer
    stdout.write(pack("<I", len(positions)))
    stdout.write(np.ascontiguousarray(positions, dtype="<f4").tobytes())
    stdout.write(np.ascontiguousarray(colors, dtype="u1").tobytes())
    stdout.write(pack("<I", len(pose_positions)))
    stdout.write(np.ascontiguousarray(pose_positions, dtype="<f4").tobytes())
    stdout.write(np.ascontiguousarray(pose_orientations, dtype="<f4").tobytes())
    # Appended last so a reader written against the older layout simply stops before it. f8 rather
    # than i8 because the consumer is JavaScript, where a Float64Array holds a millisecond frame id
    # exactly and a BigInt64Array would need converting at every use.
    stdout.write(np.ascontiguousarray(frame_ids, dtype="<f8").tobytes())
    stdout.write(np.ascontiguousarray(rig_indices, dtype="<f8").tobytes())
    stdout.flush()


@app.command(name="export-poses")
def export_poses(
    reconstruction_id: Annotated[UUID, typer.Argument(help="Reconstruction whose frame_poses.npz to convert")],
    output_path: Annotated[Path, typer.Argument(help="Output JSON file path")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    # Reuses the same tar-caching fetch as `points`/`visualize` — no new download path.
    _positions, _colors, pose_positions, pose_orientations, _frame_ids, _rig_indices = run(
        _fetch_reconstruction_geometry(reconstruction_id)
    )
    if len(pose_positions) == 0:
        typer.echo(f"No camera poses found for reconstruction {reconstruction_id}", err=True)
        raise typer.Exit(1)

    images = [
        _pose_to_localization_image(i, pose_positions[i], pose_orientations[i]) for i in range(len(pose_positions))
    ]
    result: dict[str, Any] = {
        "reconstruction_id": str(reconstruction_id),
        "source": "frame_poses.npz",
        "created_at": datetime.now(timezone.utc).isoformat(),
        "images": images,
    }
    output_path.parent.mkdir(parents=True, exist_ok=True)
    output_path.write_text(dumps(result))

    if json_output:
        typer.echo(dumps({"output_path": str(output_path), "count": len(images)}))
        return
    typer.echo(f"Exported {len(images)} poses from reconstruction {reconstruction_id} to {output_path}")


def _cached_frames_path(reconstruction_id: UUID) -> Path:
    return RECONSTRUCTIONS_DIR / f"{reconstruction_id}.frames.json"


def _frame_previews_dir(reconstruction_id: UUID) -> Path:
    """Each frame's preview as `<index>.jpg`, written alongside the cached frames listing."""
    return RECONSTRUCTIONS_DIR / f"{reconstruction_id}.frames"


@dataclass
class _SfmFrame:
    rig_id: str
    world_from_rig: NDArray[np.float64]
    position: NDArray[np.float64]
    image_names: list[str]
    observations: int
    error_sum: float
    # Parallel to image_names; only filled when _sfm_frames is asked for keypoints.
    image_ids: list[int]


@dataclass
class _SfmKeypoints:
    """Every image's keypoints and camera size, for drawing a frame's features over its images."""

    camera_sizes: dict[int, tuple[int, int]]
    image_cameras: dict[int, int]
    # Per image, rows of (x, y, track reprojection error); the error is -1 for a keypoint with no
    # triangulated 3D point.
    keypoints: dict[int, NDArray[np.float32]]


def _sfm_frames(tar: tarfile.TarFile, keypoints: _SfmKeypoints | None = None) -> list[_SfmFrame]:
    """Each registered frame of a COLMAP text model, with what it saw.

    A frame is one capture instant -- one equirect for a spherical capture, one stereo pair for a
    Zed -- so its images (the rendered views or the rig's cameras) are folded together: their
    observations summed and their tracks' reprojection errors averaged. A model written before
    rigs (no frames.txt) treats every image as its own frame. Pass `keypoints` to have it filled
    in as the model is read, rather than reading images.txt a second time.
    """

    def text(member: str) -> list[str] | None:
        try:
            extracted = tar.extractfile(member)
        except KeyError:
            return None
        return None if extracted is None else extracted.read().decode().splitlines()

    images_lines = text("sfm_model/images.txt")
    points_lines = text("sfm_model/points3D.txt")
    if images_lines is None or points_lines is None:
        raise RuntimeError("The reconstruction tar has no sfm_model/images.txt or points3D.txt")

    point_errors: dict[int, float] = {}
    for line in points_lines:
        if line.startswith("#") or not line.strip():
            continue
        fields = line.split(maxsplit=8)
        point_errors[int(fields[0])] = float(fields[7])

    # images.txt alternates a pose line and a points2D line, and the points2D line is empty for an
    # image with no observations, so pair the lines up rather than skipping blanks.
    body = [line for line in images_lines if not line.startswith("#")]
    images: dict[int, tuple[str, NDArray[np.float64], NDArray[np.float64], list[int]]] = {}
    for pose_line, points_line in zip(body[0::2], body[1::2], strict=False):
        fields = pose_line.split()
        if len(fields) < 10:
            continue
        cam_from_world = Rotation.from_quat([float(fields[2]), float(fields[3]), float(fields[4]), float(fields[1])])
        translation = np.array([float(v) for v in fields[5:8]])
        point_ids = [int(v) for v in points_line.split()[2::3]]
        if keypoints is not None:
            rows = np.array(points_line.split(), dtype=np.float64).reshape(-1, 3)
            errors = [point_errors.get(point, -1.0) if point != -1 else -1.0 for point in point_ids]
            keypoints.keypoints[int(fields[0])] = np.column_stack([rows[:, :2], errors]).astype(np.float32)
            keypoints.image_cameras[int(fields[0])] = int(fields[8])
        images[int(fields[0])] = (
            fields[9],
            cam_from_world.as_matrix(),
            translation,
            [i for i in point_ids if i != -1 and i in point_errors],
        )

    groups: list[tuple[str, NDArray[np.float64], NDArray[np.float64], list[int]]] = []
    frames_lines = text("sfm_model/frames.txt")
    if frames_lines is not None:
        for line in frames_lines:
            if line.startswith("#") or not line.strip():
                continue
            fields = line.split()
            rig_from_world = Rotation.from_quat([
                float(fields[3]),
                float(fields[4]),
                float(fields[5]),
                float(fields[2]),
            ]).as_matrix()
            data_ids = [int(fields[10 + index * 3 + 2]) for index in range(int(fields[9]))]
            groups.append((
                fields[1],
                rig_from_world,
                np.array([float(v) for v in fields[6:9]]),
                [i for i in data_ids if i in images],
            ))
    else:
        groups = [
            ("0", rotation, translation, [image_id]) for image_id, (_, rotation, translation, _) in images.items()
        ]

    if keypoints is not None:
        for line in text("sfm_model/cameras.txt") or []:
            if line.startswith("#") or not line.strip():
                continue
            fields = line.split()
            keypoints.camera_sizes[int(fields[0])] = (int(fields[2]), int(fields[3]))

    frames: list[_SfmFrame] = []
    for rig_id, rig_from_world, translation, image_ids in groups:
        if not image_ids:
            continue
        observed = [point for image_id in image_ids for point in images[image_id][3]]
        world_from_rig = rig_from_world.T
        ordered = sorted(image_ids, key=lambda image_id: _natural_sort_key(images[image_id][0]))
        frames.append(
            _SfmFrame(
                rig_id=rig_id,
                world_from_rig=world_from_rig,
                position=-world_from_rig @ translation,
                image_names=[images[i][0] for i in ordered],
                observations=len(observed),
                error_sum=sum(point_errors[point] for point in observed),
                image_ids=ordered,
            )
        )
    frames.sort(key=lambda frame: (frame.rig_id, _natural_sort_key(frame.image_names[0])))
    return frames


def _frame_thumbnail_member(name: str, members: set[str]) -> str | None:
    """The capture-tar member that shows a frame: the image itself for a rig capture, or the
    equirect a spherical view was rendered from (`rig0/camera0_C/1.jpg` -> `rig0/camera0/1.jpg`;
    see `_resolve_map_images` for that naming)."""
    if name in members:
        return name
    parts = name.split("/")
    if len(parts) != 3:
        return None
    source_camera, separator, _view = parts[1].rpartition("_")
    sphere = f"{parts[0]}/{source_camera}/{parts[2]}"
    return sphere if separator and sphere in members else None


def _frame_thumbnail(tar: tarfile.TarFile, member: str, preview: Path) -> str | None:
    """The frame's thumbnail as a data URI, writing its preview to `preview` from the same decode."""
    extracted = tar.extractfile(member)
    if extracted is None:
        return None
    with Image.open(BytesIO(extracted.read())) as opened:
        # draft() lets the JPEG decoder skip straight to a reduced scale, which is most of the
        # cost saved on a several-thousand-pixel equirect.
        opened.draft("RGB", FRAME_PREVIEW_SIZE)
        image = opened.convert("RGB")
    image.thumbnail(FRAME_PREVIEW_SIZE)
    image.save(preview, format="JPEG", quality=85)
    image.thumbnail(LOCALIZATION_THUMBNAIL_SIZE)
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=80)
    return f"data:image/jpeg;base64,{base64.b64encode(buffer.getvalue()).decode('ascii')}"


def _reconstruction_frames(
    reconstruction_id: UUID, reconstruction_tar: Path, capture_tar: Path | None, previews: Path
) -> dict[str, Any]:
    with tarfile.open(reconstruction_tar) as tar:
        frames = _sfm_frames(tar)

    # Named after what the thumbnail shows (the equirect, for a spherical capture) rather than
    # after one of the views rendered from it.
    filenames = [frame.image_names[0] for frame in frames]
    thumbnails: list[str | None] = [None] * len(frames)
    if capture_tar is not None:
        with tarfile.open(capture_tar) as tar:
            members = {member.name for member in tar.getmembers() if member.isfile()}
            for index, frame in enumerate(frames):
                member = _frame_thumbnail_member(frame.image_names[0], members)
                if member is not None:
                    filenames[index] = member
                    thumbnails[index] = _frame_thumbnail(tar, member, previews / f"{index}.jpg")

    entries: list[dict[str, Any]] = []
    for index, (frame, filename, thumbnail) in enumerate(zip(frames, filenames, thumbnails, strict=True)):
        world_from_rig = Rotation.from_matrix(frame.world_from_rig)
        roll, pitch, yaw = world_from_rig.as_euler("xyz", degrees=True)
        entries.append({
            "index": index,
            "filename": filename,
            "image_count": len(frame.image_names),
            "position": {"x": float(frame.position[0]), "y": float(frame.position[1]), "z": float(frame.position[2])},
            "quaternion_xyzw": [float(v) for v in world_from_rig.as_quat()],
            "rpy_deg": {"roll": float(roll), "pitch": float(pitch), "yaw": float(yaw)},
            "observations": frame.observations,
            "reprojection_error_mean": frame.error_sum / frame.observations if frame.observations else None,
            "thumbnail_base64": thumbnail,
        })
    return {"reconstruction_id": str(reconstruction_id), "frames": entries}


async def _fetch_reconstruction_frames(reconstruction_id: UUID, previews: Path) -> dict[str, Any]:
    async with authenticated_api_client() as api:
        try:
            reconstruction = await api.get_reconstruction(id=reconstruction_id)
            reconstruction_tar = await _ensure_cached_tar(api, reconstruction_id)
            capture_id = reconstruction.capture_session_id
            capture_tar = None if capture_id is None else await _ensure_cached_capture_tar(api, capture_id)
        except ApiException as exception:
            _fail(exception)
    return await to_thread(_reconstruction_frames, reconstruction_id, reconstruction_tar, capture_tar, previews)


@app.command(name="reconstruction-frames")
def reconstruction_frames(
    reconstruction_id: Annotated[UUID, typer.Argument(help="Reconstruction whose registered frames to list")],
    refresh: Annotated[bool, typer.Option("--refresh", help="Recompute even if a cached listing exists")] = False,
    _json_output: Annotated[
        bool, typer.Option("--json", help="Accepted for symmetry; the output is always JSON")
    ] = False,
) -> None:
    """Each registered frame's pose, observations, reprojection error and thumbnail, as JSON.

    The same row shape as a localization run's images, so the dashboard shows both alike. Cached
    next to the reconstruction tar, with each frame's preview image (data/reconstructions/<id>.frames/):
    a reconstruction never changes once it has succeeded. A listing cached before previews were
    written is rebuilt, so every cached listing has them.
    """
    cached = _cached_frames_path(reconstruction_id)
    previews = _frame_previews_dir(reconstruction_id)
    if refresh or not cached.exists() or not previews.is_dir():
        # Written to a scratch folder and moved into place once complete, so an interrupted run
        # never leaves a previews folder that looks finished.
        partial = previews.with_name(f"{previews.name}.partial")
        rmtree(partial, ignore_errors=True)
        partial.mkdir(parents=True)
        try:
            result = run(_fetch_reconstruction_frames(reconstruction_id, partial))
        except BaseException:
            rmtree(partial, ignore_errors=True)
            raise
        rmtree(previews, ignore_errors=True)
        partial.rename(previews)
        cached.write_text(dumps(result))
    typer.echo(cached.read_text())


def _keypoints_cache_path(reconstruction_id: UUID) -> Path:
    return RECONSTRUCTIONS_DIR / f"{reconstruction_id}.keypoints.npz"


# Keypoint coordinates are stored in eighths of a pixel as uint16, which covers images up to
# 8191 px wide at a precision far below what a drawn dot shows, in a third of float32's space.
_KEYPOINT_SUBPIXELS = 8


def _write_keypoints_cache(reconstruction_tar: Path, output: Path) -> None:
    """Every frame's images and keypoints in one array file, ordered as the frames listing is.

    Reading the text model is the expensive part (tens of seconds for a large spherical map), so
    it is done once; each frame is then a slice. `frame_offsets` indexes the image arrays and
    `image_offsets` indexes the keypoint arrays.
    """
    found = _SfmKeypoints(camera_sizes={}, image_cameras={}, keypoints={})
    with tarfile.open(reconstruction_tar) as tar:
        frames = _sfm_frames(tar, found)
    image_ids = [image_id for frame in frames for image_id in frame.image_ids]
    rows = [found.keypoints[image_id] for image_id in image_ids]
    stacked = np.concatenate(rows) if rows else np.empty((0, 3), dtype=np.float32)
    output.parent.mkdir(parents=True, exist_ok=True)
    np.savez(
        output,
        xy=np.round(stacked[:, :2] * _KEYPOINT_SUBPIXELS).astype(np.uint16),
        error=stacked[:, 2].astype(np.float16),
        image_offsets=np.cumsum([0, *(len(r) for r in rows)]),
        image_names=np.array([name for frame in frames for name in frame.image_names]),
        image_sizes=np.array(
            [found.camera_sizes.get(found.image_cameras[image_id], (0, 0)) for image_id in image_ids], dtype=np.int32
        ).reshape(-1, 2),
        frame_offsets=np.cumsum([0, *(len(frame.image_ids) for frame in frames)]),
    )


def _frame_detail(cache: Path, index: int) -> dict[str, Any]:
    with np.load(cache) as data:
        frame_offsets = data["frame_offsets"]
        if not 0 <= index < len(frame_offsets) - 1:
            _fail_message(f"No frame {index}; the reconstruction has {len(frame_offsets) - 1}")
        image_offsets = data["image_offsets"]
        images: list[dict[str, Any]] = []
        for image in range(int(frame_offsets[index]), int(frame_offsets[index + 1])):
            begin, end = int(image_offsets[image]), int(image_offsets[image + 1])
            xy = data["xy"][begin:end].astype(np.float32) / _KEYPOINT_SUBPIXELS
            error = data["error"][begin:end].astype(np.float32)
            width, height = (int(v) for v in data["image_sizes"][image])
            images.append({
                "name": str(data["image_names"][image]),
                "width": width,
                "height": height,
                # Flattened x, y, error triples; error is the 3D point's track reprojection error,
                # or -1 for a keypoint that was never triangulated.
                "keypoints": [round(float(v), 2) for v in np.column_stack([xy, error]).reshape(-1)],
            })
    return {"index": index, "images": images}


@app.command(name="reconstruction-frame-detail")
def reconstruction_frame_detail(
    reconstruction_id: Annotated[UUID, typer.Argument(help="Reconstruction the frame belongs to")],
    index: Annotated[int, typer.Argument(help="The frame's index in the reconstruction-frames listing")],
    _json_output: Annotated[
        bool, typer.Option("--json", help="Accepted for symmetry; the output is always JSON")
    ] = False,
) -> None:
    """One frame's images with their sizes and keypoints, as JSON."""
    cache = _keypoints_cache_path(reconstruction_id)
    if not cache.exists():

        async def fetch() -> Path:
            async with authenticated_api_client() as api:
                try:
                    return await _ensure_cached_tar(api, reconstruction_id)
                except ApiException as exception:
                    _fail(exception)

        _write_keypoints_cache(run(fetch()), cache)
    typer.echo(dumps(_frame_detail(cache, index)))


def _write_zip_from_tar(tar_path: Path, output_path: Path) -> int:
    output_path.parent.mkdir(parents=True, exist_ok=True)
    # Nest every entry under a top-level folder named after the output file (stem, so a `.zip`
    # extension doesn't leak into the folder name) rather than writing the tar's members flat —
    # unzipping otherwise dumps 14+ loose files straight into whatever directory it's extracted
    # into. Naming the folder after the chosen output filename (not e.g. the reconstruction id)
    # means renaming the .zip before saving also renames the folder it expands into.
    root = output_path.stem
    file_count = 0
    with tarfile.open(tar_path) as tar, zipfile.ZipFile(output_path, "w", zipfile.ZIP_DEFLATED) as zf:
        for member in tar.getmembers():
            if not member.isfile():
                continue
            extracted = tar.extractfile(member)
            if extracted is None:
                continue
            zf.writestr(f"{root}/{member.name}", extracted.read())
            file_count += 1
    return file_count


async def _export_zip(reconstruction_id: UUID, output_path: Path) -> dict[str, Any]:
    # Reuses the same tar-caching fetch as `points`/`visualize`/`export-poses` — no new download path.
    cached = _cached_tar_path(reconstruction_id)
    if not cached.exists():
        async with authenticated_api_client() as api:
            try:
                await _ensure_cached_tar(api, reconstruction_id)
            except ApiException as exception:
                _fail(exception)
    file_count = await to_thread(_write_zip_from_tar, cached, output_path)
    return {"output_path": str(output_path), "file_count": file_count, "size_bytes": output_path.stat().st_size}


def _render_capture_views(
    capture_tar: Path,
    output_dir: Path,
    layout_name: str,
    fov_deg: float,
    size: int,
    quality: int,
) -> dict[str, Any]:
    """Render every sphere of a capture into the views a layout cuts it into.

    A capture holds whole equirectangular frames; the views a reconstructor models are rendered
    from them and never kept, so anything outside placeframe that wants those views has to render
    them too. This is that render, standing alone: it needs no reconstruction, because which views
    exist is decided by the layout and field of view alone, not by any solve.
    """
    views = panorama_layout(layout_name)
    written = 0
    maps: dict[str, ViewMapT] = {}

    with tarfile.open(capture_tar) as tar:
        spheres = sorted(
            (m for m in tar.getmembers() if m.isfile() and _SPHERE_MEMBER.match(m.name)),
            key=lambda m: int(Path(m.name).stem),
        )
        if not spheres:
            _fail_message(
                f"{capture_tar.name} holds no equirectangular frames "
                f"(expected rig0/camera0/<frame>.jpg); only a spherical capture has views to export"
            )
        emit_progress("rendering", 0, len(spheres) * len(views), f"{size}px at {fov_deg} degrees")
        for member in spheres:
            extracted = tar.extractfile(member)
            if extracted is None:
                continue
            with Image.open(BytesIO(extracted.read())) as opened:
                frame = np.asarray(opened.convert("RGB"), dtype=np.uint8)
            if not maps:
                height, width = frame.shape[:2]
                if width != 2 * height:
                    _fail_message(
                        f"{member.name} is {width}x{height}; an equirectangular frame is twice as wide as high"
                    )
                maps = {view.name: panorama_view_map(width, height, view, size, fov_deg) for view in views}
            filename = Path(member.name).name
            for view in views:
                view_dir = output_dir / view.name
                view_dir.mkdir(parents=True, exist_ok=True)
                Image.fromarray(panorama_render(frame, maps[view.name])).save(view_dir / filename, quality=quality)
                written += 1
            if written % 60 == 0:
                emit_progress("rendering", written, len(spheres) * len(views))

    (output_dir / "cameras.json").write_text(
        dumps(
            {
                "layout": layout_name,
                "view_fov_deg": fov_deg,
                "size": size,
                # Every view of a layout has the same intrinsics -- one equidistant fisheye whose
                # image circle spans fov_deg -- and differs only by where it points, so the shared
                # camera is given once and each view's orientation alongside it.
                "camera": {
                    "model": "OPENCV_FISHEYE",
                    "width": size,
                    "height": size,
                    "params": camera_params(size, fov_deg),
                    "param_names": ["fx", "fy", "cx", "cy", "k1", "k2", "k3", "k4"],
                },
                # Ideal parameters for the projection that produced these images, not a solved
                # camera: this export involves no reconstruction, so nothing has refined them.
                "source": "panorama.projection.camera_params(size, fov_deg)",
                "views": {view.name: {"yaw_deg": view.yaw_deg, "pitch_deg": view.pitch_deg} for view in views},
                "frames": written // len(views),
            },
            indent=1,
        )
    )
    return {
        "output_dir": str(output_dir),
        "views": [view.name for view in views],
        "images": written,
        "frames": written // len(views),
        "size": size,
        "layout": layout_name,
        "view_fov_deg": fov_deg,
    }


def map_image_cache_name(image_name: str) -> str:
    """A COLMAP image name flattened into one safe filename.

    Names are paths (`rig3/camera1/1117741.jpg`, `yaw060_dn15/000147.jpg`), so they cannot be
    used as cache filenames directly without either creating directories per rig/view or
    letting a name escape the cache directory.
    """
    return image_name.replace("/", "__")


def _resolve_map_images(
    capture_tar: Path,
    output_dir: Path,
    names: list[str],
    layout_name: str,
    fov_deg: float,
    size: int,
    quality: int,
) -> dict[str, Any]:
    """Materialize the database images a map was built from, by COLMAP image name.

    Two shapes of name reach this. A rig capture's images are stored in the capture tar at
    exactly the name COLMAP recorded (`rig3/camera1/1117741.jpg`), so they are extracted
    verbatim. A spherical capture's are not stored at all -- the reconstructor renders
    `<view>/<frame>.jpg` from an equirectangular frame and throws the render away -- so those
    are re-rendered here from `rig0/camera0/<frame>.jpg` using the same projection, at the
    layout and field of view the reconstruction recorded in its manifest. Get those wrong and
    the pixels come back subtly misaligned with the keypoints drawn over them.
    """
    output_dir.mkdir(parents=True, exist_ok=True)
    written: dict[str, str] = {}
    missing: list[str] = []
    view_maps: dict[str, ViewMapT] = {}
    # Former view names too, so a map built before the dodecahedron's steep views were renamed
    # (camera0_s060 for what is now u060) still renders.
    views = panorama_views_by_name(layout_name)

    with tarfile.open(capture_tar) as tar:
        members = {member.name for member in tar.getmembers() if member.isfile()}
        for name in names:
            target = output_dir / f"{map_image_cache_name(name)}"
            if target.exists():
                written[name] = str(target)
                continue

            if name in members:
                extracted = tar.extractfile(name)
                if extracted is None:
                    missing.append(name)
                    continue
                target.write_bytes(extracted.read())
                written[name] = str(target)
                continue

            # A spherical capture's views are stored under a derived camera id, not under the
            # view name: rig.SphericalExpansion.camera_id is f"{source_camera_id}_{view.name}",
            # so COLMAP records `rig0/camera0_C/345000.jpg` for view "C" of `rig0/camera0`.
            # (panorama.projection's "a view's name becomes an image folder" comment describes
            # the standalone export, not what the reconstructor writes.)
            parts = name.split("/")
            if len(parts) != 3:
                missing.append(name)
                continue
            rig_id, camera_id, frame = parts
            source_camera, separator, view_name = camera_id.rpartition("_")
            if not separator or view_name not in views:
                missing.append(name)
                continue

            sphere_member = f"{rig_id}/{source_camera}/{frame}"
            if sphere_member not in members:
                missing.append(name)
                continue
            extracted = tar.extractfile(sphere_member)
            if extracted is None:
                missing.append(name)
                continue
            with Image.open(BytesIO(extracted.read())) as opened:
                sphere = np.asarray(opened.convert("RGB"), dtype=np.uint8)
            if view_name not in view_maps:
                height, width = sphere.shape[:2]
                view_maps[view_name] = panorama_view_map(width, height, views[view_name], size, fov_deg)
            Image.fromarray(panorama_render(sphere, view_maps[view_name])).save(target, quality=quality)
            written[name] = str(target)

    return {"output_dir": str(output_dir), "written": written, "missing": missing}


async def _map_images(
    reconstruction_id: UUID, output_dir: Path, names: list[str], quality: int, size: int | None = None
) -> dict[str, Any]:
    async with authenticated_api_client() as api:
        try:
            reconstruction = await api.get_reconstruction(id=reconstruction_id)
            capture_id = reconstruction.capture_session_id
            if capture_id is None:
                _fail_message(f"Reconstruction {reconstruction_id} has no capture session")
            options = cast("dict[str, Any]", (reconstruction.manifest or {}).get("options") or {})
            capture_tar = await _ensure_cached_capture_tar(api, capture_id)
        except ApiException as exception:
            _fail(exception)
    return await to_thread(
        _resolve_map_images,
        capture_tar,
        output_dir,
        names,
        cast("str", options.get("spherical_layout", SPHERICAL_LAYOUT)),
        float(cast("float", options.get("spherical_view_fov_deg", SPHERICAL_VIEW_FOV_DEG))),
        size if size is not None else int(cast("int", options.get("spherical_view_size", SPHERICAL_VIEW_SIZE))),
        quality,
    )


@app.command(name="map-images")
def map_images(
    reconstruction_id: Annotated[UUID, typer.Argument(help="Reconstruction whose database images to resolve")],
    output_dir: Annotated[Path, typer.Argument(help="Directory to write the resolved images into")],
    name: Annotated[
        list[str],
        typer.Option("--name", help="A COLMAP image name to resolve; repeat for several"),
    ],
    size: Annotated[
        int | None,
        typer.Option(
            "--size",
            help="Edge length to render spherical views at, overriding the reconstruction's own. "
            "Give the width COLMAP recorded for the view: keypoints are expressed in that frame, "
            "so anything drawn over a differently-sized render lands in the wrong place",
        ),
    ] = None,
    quality: Annotated[int, typer.Option("--quality", help="JPEG quality for re-rendered spherical views")] = 90,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of a summary")] = False,
) -> None:
    """Resolve a map's database images to pixels, extracting or re-rendering as needed."""
    result = run(_map_images(reconstruction_id, output_dir, name, quality, size))
    if json_output:
        typer.echo(dumps(result))
        return
    typer.echo(f"Resolved {len(result['written'])} of {len(name)} image(s) into {result['output_dir']}")
    if result["missing"]:
        typer.echo(f"Missing: {', '.join(result['missing'])}", err=True)


async def _export_views(
    capture_session_id: UUID, output_dir: Path, layout_name: str, fov_deg: float, size: int, quality: int
) -> dict[str, Any]:
    if layout_name not in LAYOUTS:
        raise typer.BadParameter(f"unknown layout {layout_name!r}; known layouts: {', '.join(sorted(LAYOUTS))}")
    if not 0 < fov_deg < 180:
        raise typer.BadParameter(f"--view-fov-deg must be between 0 and 180, not {fov_deg}")
    async with authenticated_api_client() as api:
        try:
            capture_tar = await _ensure_cached_capture_tar(api, capture_session_id)
        except ApiException as exception:
            _fail(exception)
    return await to_thread(_render_capture_views, capture_tar, output_dir, layout_name, fov_deg, size, quality)


@app.command(name="export-views")
def export_views(
    capture_session_id: Annotated[UUID, typer.Argument(help="Spherical capture to render the views of")],
    output_dir: Annotated[Path, typer.Argument(help="Directory to write the per-view image folders into")],
    layout: Annotated[
        str, typer.Option("--layout", help=f"Which views to render: {', '.join(sorted(LAYOUTS))}")
    ] = "tetrahedron",
    view_fov_deg: Annotated[
        float, typer.Option("--view-fov-deg", help="Field of view of each rendered view; must stay under 180")
    ] = SPHERICAL_VIEW_FOV_DEG,
    size: Annotated[int, typer.Option("--size", help="Pixel size of each rendered view")] = SPHERICAL_VIEW_SIZE,
    quality: Annotated[int, typer.Option("--quality", help="JPEG quality of the written views")] = 95,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """Render a spherical capture's views to a folder, for a consumer outside placeframe.

    Which views a sphere yields is decided by the layout and field of view alone, so this is a
    property of the capture and needs no reconstruction -- every reconstruction of one capture would
    otherwise re-render the same images.
    """
    result = run(_export_views(capture_session_id, output_dir, layout, view_fov_deg, size, quality))
    if json_output:
        typer.echo(dumps(result))
        return
    typer.echo(
        f"Rendered {result['images']} image(s) of {result['frames']} frame(s) across "
        f"{len(result['views'])} view(s) ({result['layout']}, {result['view_fov_deg']} degrees, "
        f"{result['size']}px) to {result['output_dir']}"
    )


@app.command(name="export-zip")
def export_zip(
    reconstruction_id: Annotated[UUID, typer.Argument(help="Reconstruction to export")],
    output_path: Annotated[Path, typer.Argument(help="Output .zip file path")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    result = run(_export_zip(reconstruction_id, output_path))
    if json_output:
        typer.echo(dumps(result))
        return
    typer.echo(f"Exported {result['file_count']} file(s) ({result['size_bytes']} bytes) to {result['output_path']}")


@app.command()
def show(
    reconstruction_id: Annotated[UUID, typer.Argument(help="Reconstruction to inspect")],
    cache: Annotated[
        bool, typer.Option(help="Download and cache the tar locally once the reconstruction has succeeded")
    ] = False,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    reconstruction = run(_show(reconstruction_id, cache))
    _report_reconstruction(reconstruction, json_output)


@app.command(name="run")
def run_pipeline(
    tar_path: Annotated[Path, typer.Argument(help="Path to the capture session .tar")],
    device_type: Annotated[DeviceType, typer.Option(help="Device that produced the capture")] = DeviceType.ZED,
    name: Annotated[str | None, typer.Option(help="Capture session name; defaults to the tar's filename stem")] = None,
    options_json: Annotated[
        str | None, typer.Option(help="JSON overrides for ReconstructionOptions; server defaults for the rest")
    ] = None,
    wait: Annotated[bool, typer.Option(help="Poll until the reconstruction reaches a terminal status")] = False,
    timeout_s: Annotated[float, typer.Option(help="Seconds to wait for --wait before giving up")] = (
        RECONSTRUCTION_TIMEOUT_S
    ),
) -> None:
    session, reconstruction = run(
        _run_pipeline(
            tar_path.name, tar_path.read_bytes(), device_type, name or tar_path.stem, options_json, wait, timeout_s
        )
    )
    typer.echo(f"Uploaded capture session {session.id} ({session.name}, {session.size_bytes} bytes)")
    _report_reconstruction(reconstruction, json_output=False)


@app.command()
def localize(
    reconstruction_id: Annotated[UUID, typer.Argument(help="Reconstruction to localize query images against")],
    image_dir: Annotated[Path, typer.Argument(help="Directory of query images (.jpg/.jpeg/.png)")],
    retrieval_top_k: Annotated[int, typer.Option(help="Top-K retrieval candidates per query")] = (
        RETRIEVAL_TOP_K_DEFAULT
    ),
    ransac_threshold: Annotated[float, typer.Option(help="RANSAC inlier threshold in pixels")] = (
        RANSAC_THRESHOLD_DEFAULT
    ),
    use_chunking: Annotated[
        bool,
        typer.Option(
            "--use-chunking/--no-chunking",
            help="Batch the localizer's feature-matching step in small chunks instead of one large "
            "batch, capping peak GPU memory per query (see docker/localizer/src/localize.py's "
            "MATCH_BATCH_SIZE). Disable to reproduce the pre-fix behavior for comparison.",
        ),
    ] = True,
    detail: Annotated[
        bool,
        typer.Option(
            "--detail/--no-detail",
            help="Record per-query diagnostics: which database images retrieval chose, how each "
            "one matched, and where every correspondence landed in both images. Written to "
            f"{LOCALIZATION_DETAILS_DIRNAME}/<index>.json beside the run, one file per image, "
            "and kept for failed queries too. Adds roughly 100 KB per image",
        ),
    ] = False,
    fov_deg: Annotated[
        float | None,
        typer.Option(
            help="Horizontal field of view of the query images, in degrees. State this (or "
            "--focal-length) whenever the query images did not come from the map capture's own "
            "camera; a spherical map has no pinhole camera to borrow one from at all"
        ),
    ] = None,
    focal_length: Annotated[
        float | None,
        typer.Option(
            help="Focal length of the query images in pixels, for both fx and fy; an alternative to --fov-deg"
        ),
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of a table")] = False,
    run_id: Annotated[
        str | None, typer.Option("--run-id", help="Use this run id instead of generating a fresh one")
    ] = None,
) -> None:
    if not image_dir.is_dir():
        typer.echo(f"Not a directory: {image_dir}", err=True)
        raise typer.Exit(1)
    image_paths = sorted(p for p in image_dir.iterdir() if p.suffix.lower() in LOCALIZATION_IMAGE_EXTENSIONS)
    if not image_paths:
        typer.echo(f"No images found in {image_dir}", err=True)
        raise typer.Exit(1)
    images = [(path.resolve(), path.name, path.read_bytes()) for path in image_paths]
    query_camera = _query_camera_override(image_paths[0], fov_deg, focal_length)

    resolved_run_id = run_id or str(uuid4())
    run_dir = LOCALIZATIONS_DIR / resolved_run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    progress_path = run_dir / "progress.json"
    total = len(images)
    progress_path.write_text(dumps({"completed": 0, "total": total}))

    def report_progress(completed: int) -> None:
        progress_path.write_text(dumps({"completed": completed, "total": total}))

    capture_id, entries = run(
        _localize(
            reconstruction_id,
            images,
            retrieval_top_k,
            ransac_threshold,
            use_chunking,
            query_camera,
            report_progress,
            detail,
            run_dir / LOCALIZATION_DETAILS_DIRNAME if detail else None,
        )
    )
    result: dict[str, Any] = {
        "run_id": resolved_run_id,
        "reconstruction_id": str(reconstruction_id),
        "capture_session_id": str(capture_id),
        "image_dir": str(image_dir.resolve()),
        "created_at": datetime.now(timezone.utc).isoformat(),
        "use_chunking": use_chunking,
        "retrieval_top_k": retrieval_top_k,
        "ransac_threshold": ransac_threshold,
        # The query camera stated on the command line (None: the localizer picked its own).
        "fov_deg": (
            None if query_camera is None else float(np.degrees(2 * np.arctan(query_camera.width / 2 / query_camera.fx)))
        ),
        "focal_length_px": None if query_camera is None else query_camera.fx,
        "detail": detail,
        "images": entries,
    }
    (run_dir / "results.json").write_text(dumps(result))

    if json_output:
        typer.echo(dumps(result))
        return
    typer.echo(f"Run {result['run_id']}: localized {len(result['images'])} images from {image_dir}")
    _print_table(
        ["#", "Filename", "Status", "X", "Y", "Z", "Roll", "Pitch", "Yaw"],
        [_localization_row(image) for image in result["images"]],
    )


# Offline fusion (offline_fusion.py): a localization recording from the Capture Tool's Validate tab
# replayed against a map -- VPS on its stills on the device's schedule, the fusion filter over its
# VIO, and every video frame rendered with the map's points where the device would have drawn them.
# A recording is unpacked once under FUSION_DIR/recordings/<tar stem>/, with each localization of one
# of its stills cached there, so a run that changes only fusion parameters localizes nothing again.
FUSION_DIR = DATA_DIR / "fusion"
FUSION_RECORDINGS_DIR = FUSION_DIR / "recordings"
FUSION_RUNS_DIR = FUSION_DIR / "runs"
LOCALIZATION_RECORDING_TYPE = "localization_recording"
FUSION_FRAME_QUALITY = 82


def _unpack_recording(tar_path: Path) -> Path:
    directory = FUSION_RECORDINGS_DIR / tar_path.stem
    if (directory / "manifest.json").exists():
        return directory
    partial_directory = directory.with_name(f"{directory.name}.partial")
    rmtree(partial_directory, ignore_errors=True)
    partial_directory.mkdir(parents=True)
    with tarfile.open(tar_path) as tar:
        tar.extractall(partial_directory, filter="data")
    manifest = loads((partial_directory / "manifest.json").read_text())
    if manifest.get("type") != LOCALIZATION_RECORDING_TYPE:
        rmtree(partial_directory, ignore_errors=True)
        _fail_message(f"{tar_path.name} is not a localization recording (manifest type {manifest.get('type')!r})")
    partial_directory.rename(directory)
    return directory


def _still_camera(camera: dict[str, Any], still: offline_fusion.Frame) -> PinholeCameraConfig:
    """The recorded intrinsics, scaled to the still's own size (version 1 recordings stored full
    resolution, which is what the manifest describes)."""
    with Image.open(still.path) as image:
        width, height = image.size
    scale = width / camera["width"]
    return PinholeCameraConfig(
        width=width,
        height=height,
        orientation=camera["orientation"],
        fx=camera["fx"] * scale,
        fy=camera["fy"] * scale,
        cx=camera["cx"] * scale,
        cy=camera["cy"] * scale,
    )


async def _localize_requests(
    reconstruction_id: UUID,
    recording: offline_fusion.Recording,
    requests: list[offline_fusion.VpsRequest],
    vps: offline_fusion.VpsParams,
) -> tuple[NDArray[np.float64], list[dict[str, Any] | None]]:
    """Localize each request's still against the map (cached per still and VPS setting), and fetch
    the map's points in Unity axes. Returns the points and each request's detail, if any."""
    cache_dir = recording.directory / "localizations"
    cache_dir.mkdir(exist_ok=True)
    details: list[dict[str, Any] | None] = []
    async with authenticated_api_client() as api:
        try:
            map_id = await _get_or_create_localization_map(api, reconstruction_id)
            payload = await api.get_reconstruction_points(id=reconstruction_id, axis_convention=AxisConvention.UNITY)
        except ApiException as exception:
            _fail(exception)
        count = unpack("<I", payload[:4])[0]
        points = np.frombuffer(payload[4 : 4 + count * 12], dtype="<f4").reshape(count, 3).astype(np.float64)

        for index, request in enumerate(requests):
            emit_progress("localizing", index, len(requests))
            key = (
                f"{reconstruction_id}_{request.still.timestamp_ns}_{vps.retrieval_top_k}_"
                f"{vps.ransac_threshold}_{int(vps.use_chunking)}.json"
            )
            cache_path = cache_dir / key
            cached: dict[str, Any]
            if cache_path.exists():
                cached = loads(cache_path.read_text())
            else:
                cached = {"response": None, "error": None}
                try:
                    responses = await api.localize_image(
                        map_ids=[map_id],
                        camera_config=_still_camera(recording.camera, request.still),
                        axis_convention=AxisConvention.UNITY,
                        image=(request.still.path.name, request.still.path.read_bytes()),
                        retrieval_top_k=vps.retrieval_top_k,
                        ransac_threshold=vps.ransac_threshold,
                        use_chunking=vps.use_chunking,
                        detail=True,
                    )
                    if responses:
                        cached["response"] = responses[0].model_dump(mode="json")
                    else:
                        cached["error"] = "No localization match"
                except ApiException as exception:
                    cached["error"] = _localization_failure(exception)[0]
                cache_path.write_text(dumps(cached))
            response = cached["response"]
            request.response = response
            request.error = cached["error"]
            details.append(response.get("detail") if response else None)
    emit_progress("localizing", len(requests), len(requests))
    return points, details


def _fusion_hud(
    recording: offline_fusion.Recording,
    index: int,
    state: offline_fusion.FrameState,
    requests: list[offline_fusion.VpsRequest],
    last_applied: int | None,
) -> list[str]:
    frame = recording.video[index]
    elapsed = (frame.timestamp_ns - recording.video[0].timestamp_ns) / 1e9
    lines = [
        f"t {elapsed:7.3f}s  frame {index + 1}/{len(recording.video)}  tracking {frame.tracking_state}",
        (
            f"fix: sigma {state.sigma_translation_m * 100:.1f} cm / {state.sigma_rotation_deg:.2f} deg"
            f"{'  slewing' if state.slewing else ''}"
            if state.alignment is not None
            else "no VPS fix yet"
        ),
    ]
    if last_applied is not None:
        request = requests[last_applied]
        ago = (frame.timestamp_ns - request.apply_ns) / 1e9
        if request.step is None:
            lines.append(f"VPS #{last_applied + 1} ({ago:.1f}s ago): failed - {request.error}")
        else:
            verdict = "accepted" if request.step.accepted else "REJECTED"
            how = " snap" if request.step.snapped else ""
            lines.append(
                f"VPS #{last_applied + 1} ({ago:.1f}s ago): {verdict}{how}  m2 {request.step.mahalanobis_sq:.1f}"
            )
    return lines


def _fusion_request_dict(index: int, request: offline_fusion.VpsRequest, start_ns: int) -> dict[str, Any]:
    response: dict[str, Any] = request.response or {}
    metrics = cast("dict[str, Any]", response.get("metrics") or {})
    return {
        "index": index,
        "still_timestamp_ns": request.still.timestamp_ns,
        "request_s": (request.request_ns - start_ns) / 1e9,
        "apply_s": (request.apply_ns - start_ns) / 1e9,
        # "not_applied": localized, but its fix would only have landed after the recording ended.
        "status": (
            ("failed" if request.response is None else "not_applied")
            if request.step is None
            else ("accepted" if request.step.accepted else "rejected")
        ),
        "error": request.error,
        "mahalanobis_sq": request.step.mahalanobis_sq if request.step else None,
        "snapped": request.step.snapped if request.step else None,
        "num_inliers": metrics.get("num_inliers"),
        "inlier_ratio": metrics.get("inlier_ratio"),
    }


@app.command(name="offline-fusion")
def offline_fusion_command(
    reconstruction_id: Annotated[UUID, typer.Argument(help="Reconstruction to localize against")],
    tar_path: Annotated[Path, typer.Argument(help="Localization recording tar from the Capture Tool")],
    params_json: Annotated[
        str | None,
        typer.Option(
            help="JSON object of VPS and fusion parameters (offline_fusion.VpsParams and FusionParams "
            'fields), under "vps" and "fusion"; anything left out takes the device\'s value'
        ),
    ] = None,
    run_id: Annotated[
        str | None, typer.Option("--run-id", help="Use this run id instead of generating a fresh one")
    ] = None,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """Replay a recorded localization run's VPS and fusion against a map, rendering every frame.

    Writes data/fusion/runs/<run>/: results.json (per-frame fusion state and each VPS request) and
    frames/<index>.jpg, each video frame with the map's points where the fused pose puts them.
    """
    if not tar_path.is_file():
        _fail_message(f"Not a file: {tar_path}")
    params = cast("dict[str, dict[str, Any]]", loads(params_json) if params_json else {})
    vps = offline_fusion.VpsParams(**params.get("vps", {}))
    fusion = offline_fusion.FusionParams(**params.get("fusion", {}))

    resolved_run_id = run_id or str(uuid4())
    run_dir = FUSION_RUNS_DIR / resolved_run_id
    frames_dir = run_dir / "frames"
    frames_dir.mkdir(parents=True, exist_ok=True)

    emit_progress("unpacking")
    recording = offline_fusion.load_recording(_unpack_recording(tar_path))
    if not recording.video:
        _fail_message(f"{tar_path.name} has no frames")
    requests = offline_fusion.schedule_requests(recording, vps)
    points, details = run(_localize_requests(reconstruction_id, recording, requests, vps))
    states = offline_fusion.fuse(recording, requests, fusion)

    orientation = recording.camera["orientation"]
    with Image.open(recording.video[0].path) as first:
        stored_width, stored_height = first.size
    intrinsics = offline_fusion.upright_intrinsics(recording.camera, stored_width, stored_height)
    upright_width = stored_height if orientation == "LEFT_TOP" else stored_width
    upright_height = stored_width if orientation == "LEFT_TOP" else stored_height
    # Detail keypoints live in the localizer's canonical image: upright, scaled to a 1024 px shorter side.
    feature_scale = min(upright_width, upright_height) / 1024
    features_by_still = {
        request.still.timestamp_ns: offline_fusion.inlier_features(detail, feature_scale)
        for request, detail in zip(requests, details, strict=True)
    }
    # A still is one of the video's frames (the same camera frame, at full resolution), so its
    # features are drawn on the video frame with its timestamp, or the nearest one.
    video_timestamps = np.array([frame.timestamp_ns for frame in recording.video])
    features_at_frame: dict[int, NDArray[np.float64] | None] = {}
    request_frames: list[int] = []
    for request in requests:
        frame_index = int(np.argmin(np.abs(video_timestamps - request.still.timestamp_ns)))
        features_at_frame[frame_index] = features_by_still[request.still.timestamp_ns]
        request_frames.append(frame_index)

    start_ns = recording.video[0].timestamp_ns
    frame_entries: list[dict[str, Any]] = []
    last_applied: int | None = None
    previous_alignment: NDArray[np.float64] | None = None
    for index, (frame, state) in enumerate(zip(recording.video, states, strict=True)):
        if index % 15 == 0:
            emit_progress("rendering", index, len(recording.video))
        if state.applied:
            last_applied = state.applied[-1]
        image = offline_fusion.render_frame(
            frame,
            orientation,
            intrinsics,
            points,
            state.alignment,  # the map is placed at ECEF's identity, as an unregistered map is
            _fusion_hud(recording, index, state, requests, last_applied),
            features_at_frame.get(index),
        )
        image.save(frames_dir / f"{index}.jpg", quality=FUSION_FRAME_QUALITY)
        fused_position = None
        # How far the alignment's change since the last frame moved this frame's camera in the map:
        # a fix snapping or slewing in, with the camera's own (VIO) motion taken out.
        correction_m = None
        if state.alignment is not None:
            fused = (np.linalg.inv(state.alignment) @ frame.unity_from_camera)[:3, 3]
            fused_position = fused.tolist()
            if previous_alignment is not None:
                before = (np.linalg.inv(previous_alignment) @ frame.unity_from_camera)[:3, 3]
                correction_m = float(np.linalg.norm(fused - before))
        previous_alignment = state.alignment
        frame_entries.append({
            "index": index,
            "t": (frame.timestamp_ns - start_ns) / 1e9,
            "timestamp_ns": frame.timestamp_ns,
            "tracking_state": frame.tracking_state,
            "has_fix": state.alignment is not None,
            "slewing": state.slewing,
            "sigma_translation_m": state.sigma_translation_m,
            "sigma_rotation_deg": state.sigma_rotation_deg,
            "vps_applied": state.applied,
            # The camera's fused position in the map, and how much of this frame's change in it the
            # fusion made (zero between fixes; a snap or a slew's step when one lands).
            "fused_position": fused_position,
            "correction_m": correction_m,
        })
    emit_progress("rendering", len(recording.video), len(recording.video))

    request_entries = [_fusion_request_dict(i, request, start_ns) for i, request in enumerate(requests)]
    for entry, frame_index in zip(request_entries, request_frames, strict=True):
        entry["request_frame"] = frame_index
    result: dict[str, Any] = {
        "run_id": resolved_run_id,
        "reconstruction_id": str(reconstruction_id),
        "recording_tar": str(tar_path.resolve()),
        "recording": tar_path.stem,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "params": {"vps": asdict(vps), "fusion": asdict(fusion)},
        "device_model": recording.manifest.get("device_model"),
        "width": upright_width,
        "height": upright_height,
        "frame_count": len(recording.video),
        "still_count": len(recording.stills),
        "map_point_count": len(points),
        # A Magic Leap 2's camera poses come in a tracking space of their own; how well they were fitted
        # into Unity world (absent for a phone, whose poses already are).
        "pose_space_fit": recording.pose_space_fit,
        "frames": frame_entries,
        "requests": request_entries,
    }
    (run_dir / "results.json").write_text(dumps(result))

    if json_output:
        typer.echo(dumps({k: v for k, v in result.items() if k != "frames"}))
        return
    accepted = sum(1 for entry in request_entries if entry["status"] == "accepted")
    typer.echo(
        f"Run {resolved_run_id}: {len(recording.video)} frames, {len(requests)} VPS requests "
        f"({accepted} accepted) -> {frames_dir}"
    )


@app.command(name="localize-save-table")
def localize_save_table(
    run_id: Annotated[str, typer.Argument(help="Localization run id")],
    output_path: Annotated[Path, typer.Argument(help="CSV file to write")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    result = _load_localization_run(run_id)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    with output_path.open("w", newline="") as csv_file:
        writer = csv.writer(csv_file)
        writer.writerow(["index", "filename", "status", "x", "y", "z", "roll_deg", "pitch_deg", "yaw_deg", "error"])
        for image in result["images"]:
            position: dict[str, Any] = image["position"] or {}
            rpy: dict[str, Any] = image["rpy_deg"] or {}
            writer.writerow([
                image["index"],
                image["filename"],
                image["status"],
                position.get("x"),
                position.get("y"),
                position.get("z"),
                rpy.get("roll"),
                rpy.get("pitch"),
                rpy.get("yaw"),
                image["error"] or "",
            ])
    if json_output:
        typer.echo(dumps({"output_path": str(output_path), "count": len(result["images"])}))
        return
    typer.echo(f"Saved table for run {run_id} to {output_path}")


@app.command(name="localize-save-images")
def localize_save_images(
    run_id: Annotated[str, typer.Argument(help="Localization run id")],
    output_dir: Annotated[Path, typer.Argument(help="Directory to write pose-annotated images to")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    result = _load_localization_run(run_id)
    output_dir.mkdir(parents=True, exist_ok=True)
    saved = 0
    # The pose is drawn onto the original image, so a run whose query folder has since been moved or
    # deleted saves nothing; report that rather than a silent zero.
    missing = 0
    for image in result["images"]:
        source_path = Path(image["path"])
        if not source_path.exists():
            missing += 1
            continue
        annotated = _annotate_pose_image(source_path, image)
        annotated.save(output_dir / source_path.name)
        saved += 1
    if json_output:
        typer.echo(dumps({"output_dir": str(output_dir), "count": saved, "missing": missing}))
        return
    typer.echo(f"Saved {saved} annotated images for run {run_id} to {output_dir}")
    if missing:
        typer.echo(f"  {missing} source image(s) no longer exist and were skipped", err=True)


def _localization_row(image: dict[str, Any]) -> list[str]:
    if image["status"] != "ok":
        return [str(image["index"]), image["filename"], image["status"], "—", "—", "—", "—", "—", "—"]
    position, rpy = image["position"], image["rpy_deg"]
    return [
        str(image["index"]),
        image["filename"],
        image["status"],
        f"{position['x']:.3f}",
        f"{position['y']:.3f}",
        f"{position['z']:.3f}",
        f"{rpy['roll']:.1f}",
        f"{rpy['pitch']:.1f}",
        f"{rpy['yaw']:.1f}",
    ]


def _report_reconstruction(reconstruction: ReconstructionReadWithQueue, json_output: bool) -> None:
    if json_output:
        typer.echo(dumps(_reconstruction_to_dict(reconstruction)))
    else:
        typer.echo(f"Reconstruction {reconstruction.id} is {reconstruction.status.value}")
        typer.echo(f"  Capture session: {reconstruction.capture_session_id}")
        if reconstruction.status == ReconstructionStatus.QUEUED and reconstruction.queue_position is not None:
            typer.echo(f"  Queue position: {reconstruction.queue_position} of {reconstruction.queue_depth}")
        if reconstruction.progress_total is not None:
            typer.echo(f"  Progress: {reconstruction.progress_current}/{reconstruction.progress_total}")
        if reconstruction.status in (ReconstructionStatus.FAILED, ReconstructionStatus.CANCELLED):
            typer.echo(f"  Error: {reconstruction.error or '(no error message recorded)'}", err=True)
        elif reconstruction.status == ReconstructionStatus.SUCCEEDED:
            metrics = _metrics(reconstruction)
            typer.echo(f"  Map points: {metrics.get('map_point_count')}, images: {metrics.get('map_image_count')}")
    if reconstruction.status in (ReconstructionStatus.FAILED, ReconstructionStatus.CANCELLED):
        raise typer.Exit(1)


async def _upload(
    tar_name: str, tar_bytes: bytes, device_type: DeviceType, name: str, id: UUID | None
) -> CaptureSessionRead:
    async with authenticated_api_client() as api:
        try:
            return await upload_capture_session(api, tar_name, tar_bytes, device_type, name, id)
        except ApiException as exception:
            _fail(exception)


def _tar_metadata_id(tar_bytes: bytes) -> UUID | None:
    with tarfile.open(fileobj=BytesIO(tar_bytes), mode="r:*") as tar:
        for member in tar:
            if member.name == TAR_METADATA_MEMBER:
                handle = tar.extractfile(member)
                if handle is None:
                    return None
                return UUID(loads(handle.read())["reconstruction"]["id"])
    return None


def _retag_tar(tar_bytes: bytes, reconstruction_id: UUID) -> bytes:
    """The same tar with metadata.json's reconstruction id replaced, for a separate copy."""
    out = BytesIO()
    with (
        tarfile.open(fileobj=BytesIO(tar_bytes), mode="r:*") as source,
        tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as target,
    ):
        for member in source:
            handle = source.extractfile(member)
            if member.name != TAR_METADATA_MEMBER:
                target.addfile(member, handle)
                continue
            if handle is None:
                raise ValueError(f"{TAR_METADATA_MEMBER} is not a regular file")
            metadata = loads(handle.read())
            metadata["reconstruction"]["id"] = str(reconstruction_id)
            payload = dumps(metadata).encode()
            member.size = len(payload)
            target.addfile(member, BytesIO(payload))
    return out.getvalue()


Sim3 = tuple[float, NDArray[np.float64], NDArray[np.float64]]


def _quat_wxyz_to_matrix(qw: float, qx: float, qy: float, qz: float) -> NDArray[np.float64]:
    return Rotation.from_quat([qx, qy, qz, qw]).as_matrix()


def _matrix_to_quat_wxyz(matrix: NDArray[np.float64]) -> list[float]:
    x, y, z, w = Rotation.from_matrix(matrix).as_quat()
    return [float(w), float(x), float(y), float(z)]


def _transform_colmap_text(name: str, text: str, transform: Sim3) -> str:
    """The COLMAP text model under X' = s R X + t.

    A world->sensor pose (R_sw, t_sw) becomes (R_sw R^T, s t_sw - R_sw R^T t): the rotation
    follows the world, the translation scales with it. points3D.txt moves its XYZ; rigs.txt
    scales its sensor_from_rig translations (zero for a spherical rig, the stereo baseline for a
    Zed). Comments and everything else are kept verbatim.
    """
    s, R, t = transform
    out: list[str] = []
    lines = text.split("\n")
    if name == "sfm_model/images.txt":
        pose_line = True
        for line in lines:
            if line.startswith("#") or not line.strip():
                out.append(line)
                continue
            if pose_line:
                f = line.split()
                r_sw = _quat_wxyz_to_matrix(*(float(v) for v in f[1:5]))
                t_sw = np.asarray([float(v) for v in f[5:8]])
                r_new = r_sw @ R.T
                t_new = s * t_sw - r_new @ t
                out.append(
                    " ".join([f[0], *map(repr, _matrix_to_quat_wxyz(r_new)), *map(repr, t_new.tolist()), *f[8:]])
                )
            else:
                out.append(line)
            pose_line = not pose_line
    elif name == "sfm_model/frames.txt":
        for line in lines:
            if line.startswith("#") or not line.strip():
                out.append(line)
                continue
            f = line.split()
            r_sw = _quat_wxyz_to_matrix(*(float(v) for v in f[2:6]))
            t_sw = np.asarray([float(v) for v in f[6:9]])
            r_new = r_sw @ R.T
            t_new = s * t_sw - r_new @ t
            out.append(
                " ".join([f[0], f[1], *map(repr, _matrix_to_quat_wxyz(r_new)), *map(repr, t_new.tolist()), *f[9:]])
            )
    elif name == "sfm_model/points3D.txt":
        for line in lines:
            if line.startswith("#") or not line.strip():
                out.append(line)
                continue
            f = line.split()
            xyz = s * (R @ np.asarray([float(v) for v in f[1:4]])) + t
            out.append(" ".join([f[0], *map(repr, xyz.tolist()), *f[4:]]))
    elif name == "sfm_model/rigs.txt":
        for line in lines:
            if line.startswith("#") or not line.strip():
                out.append(line)
                continue
            f = line.split()
            # RIG_ID NUM_SENSORS REF_TYPE REF_ID then per sensor: TYPE ID HAS_POSE [QW QX QY QZ TX TY TZ]
            i = 4
            while i < len(f):
                has_pose = f[i + 2] == "1"
                if has_pose:
                    for k in (7, 8, 9):
                        f[i + k] = repr(float(f[i + k]) * s)
                    i += 10
                else:
                    i += 3
            out.append(" ".join(f))
    else:
        return text
    return "\n".join(out)


# What the dashboard viewer reads (plus the small text files that name the cameras and rigs); a
# --viewer-only copy keeps these and nothing else.
VIEWER_TAR_MEMBERS = frozenset({
    TAR_METADATA_MEMBER,
    POINT_CLOUD_TAR_MEMBER,
    FRAME_POSES_TAR_MEMBER,
    "sfm_model/cameras.txt",
    "sfm_model/frames.txt",
    "sfm_model/rigs.txt",
})


def _transform_tar(
    tar_bytes: bytes, transform: Sim3, new_id: UUID, label: str, record: dict[str, Any], viewer_only: bool = False
) -> bytes:
    """A copy of a reconstruction tar with every pose and point moved by the transform, retagged
    with `new_id`, and the label / transform recorded in its manifest."""
    s, R, t = transform
    out = BytesIO()
    with (
        tarfile.open(fileobj=BytesIO(tar_bytes), mode="r:*") as source,
        tarfile.open(fileobj=out, mode="w", format=tarfile.GNU_FORMAT) as target,
    ):
        for member in source:
            if viewer_only and member.name not in VIEWER_TAR_MEMBERS:
                continue
            handle = source.extractfile(member)
            if handle is None:
                target.addfile(member)
                continue
            payload: bytes | None = None
            if member.name == TAR_METADATA_MEMBER:
                metadata = loads(handle.read())
                metadata["reconstruction"]["id"] = str(new_id)
                manifest = metadata["reconstruction"].setdefault("manifest", {})
                manifest["label"] = label
                manifest["alignment"] = record
                payload = dumps(metadata).encode()
            elif member.name == POINT_CLOUD_TAR_MEMBER:
                data = np.load(BytesIO(handle.read()))
                positions = (s * (data["positions"].astype(np.float64) @ R.T) + t).astype(np.float32)
                buffer = BytesIO()
                np.savez(buffer, positions=positions, colors=data["colors"])
                payload = buffer.getvalue()
            elif member.name == FRAME_POSES_TAR_MEMBER:
                data = np.load(BytesIO(handle.read()))
                arrays = {k: data[k] for k in data.files}
                arrays["positions"] = (s * (data["positions"].astype(np.float64) @ R.T) + t).astype(np.float32)
                # world_from_rig, xyzw: the world rotates by R, so the rig's orientation does too
                world_from_rig = Rotation.from_quat(data["orientations"].astype(np.float64))
                arrays["orientations"] = (Rotation.from_matrix(R) * world_from_rig).as_quat().astype(np.float32)
                buffer = BytesIO()
                np.savez(buffer, **arrays)
                payload = buffer.getvalue()
            elif member.name.startswith("sfm_model/") and member.name.endswith(".txt"):
                payload = _transform_colmap_text(member.name, handle.read().decode(), transform).encode()
            if payload is None:
                target.addfile(member, handle)
                continue
            member.size = len(payload)
            target.addfile(member, BytesIO(payload))
    return out.getvalue()


async def _transform_reconstruction(
    reconstruction_id: UUID, transform: Sim3, label: str, record: dict[str, Any], viewer_only: bool = False
) -> ReconstructionReadWithQueue:
    new_id = uuid4()
    async with authenticated_api_client() as api:
        try:
            cached = await _ensure_cached_tar(api, reconstruction_id)
        except ApiException as exception:
            _fail(exception)
        emit_progress("transforming")
        tar_bytes = await to_thread(_transform_tar, cached.read_bytes(), transform, new_id, label, record, viewer_only)
        try:
            return await submit_reconstruction_tar(api, f"{new_id}.tar", tar_bytes)
        except ApiException as exception:
            _fail(exception)


async def _import_reconstruction(tar_name: str, tar_bytes: bytes, new_id: bool = False) -> ReconstructionReadWithQueue:
    existing_id = _tar_metadata_id(tar_bytes)
    if new_id:
        tar_bytes = await to_thread(_retag_tar, tar_bytes, uuid4())
    async with authenticated_api_client() as api:
        # Checked before the upload: a tar carries one fixed id, so re-importing it would otherwise
        # push the whole (often hundreds of MB) archive only to be refused with a 409.
        if existing_id is not None and not new_id:
            try:
                await api.get_reconstruction(id=existing_id)
            except ApiException as exception:
                if cast("int | None", exception.status) != 404:
                    _fail(exception)
            else:
                typer.echo(
                    f"This tar's reconstruction ({existing_id}) is already imported. Export it again for a new id, "
                    "or pass --new-id to import it as a separate copy.",
                    err=True,
                )
                raise typer.Exit(1)
        try:
            return await submit_reconstruction_tar(api, tar_name, tar_bytes)
        except ApiException as exception:
            _fail(exception)


async def _reconstruct(
    capture_id: UUID, options: ReconstructionOptions, wait: bool, timeout_s: float
) -> ReconstructionReadWithQueue:
    async with authenticated_api_client() as api:
        try:
            return await create_reconstruction(api, capture_id, options, wait, timeout_s)
        except ApiException as exception:
            _fail(exception)


async def _import_spherical(
    video_path: Path,
    name: str,
    stride: int,
    max_width: int,
    direct: bool | None = None,
    insv_width: int | None = None,
    tag_dense_stride: int | None = None,
    metres_per_map_unit: float | None = None,
    insv_correction: StitchCorrection | None = None,
    accel: AccelCalibration | None = None,
    level: bool = False,
    workers: int = 1,
) -> dict[str, Any]:
    """Build a capture from a spherical video and upload it, stopping there.

    Reconstructing is a separate step because the views a sphere is cut into are a per-reconstruction
    choice: importing settles only what the capture holds (which frames, at what width), so the same
    capture can then be reconstructed several ways without extracting the video again.
    """
    tar_bytes, frame_count, summary = await to_thread(
        build_spherical_capture_tar,
        video_path,
        stride,
        max_width,
        lambda current, total: emit_progress("extracting", current, total),
        insv_width,
        tag_dense_stride,
        lambda current, total: emit_progress("sampling_tags", current, total),
        metres_per_map_unit,
        insv_correction,
        accel,
        level,
        workers,
    )
    typer.echo(f"{video_path.name}: {summary}; capture is {_format_size(len(tar_bytes))}", err=True)
    use_direct = direct_store_wanted(direct, len(tar_bytes))
    emit_progress("storing" if use_direct else "uploading", detail=_format_size(len(tar_bytes)))
    async with authenticated_api_client() as api:
        try:
            capture = await submit_capture(api, name, tar_bytes, use_direct)
        except ApiException as exception:
            _fail(exception)
    record_capture_source(capture.id, video_path)
    typer.echo(
        f"{'Stored' if use_direct else 'Uploaded'} spherical capture {capture.id} ({frame_count} frames)", err=True
    )
    return {**_capture_to_dict(capture), "frame_count": frame_count}


def _load_insv_correction(path: Path, video: Path) -> StitchCorrection:
    """The correction file, checked against the video before minutes are spent on it."""
    if not insv.is_insv(video):
        raise ValueError(f"{video.name} is not an Insta360 .insv")
    correction = StitchCorrection.load(path)
    if calibration_id(video) != correction.calibration_id:
        raise ValueError(f"{path.name} was fitted for a different camera from {video.name}'s")
    return correction


def _load_accel_calibration(path: Path, video: Path) -> AccelCalibration:
    if not insv.is_insv(video):
        raise ValueError(f"{video.name} is not an Insta360 .insv")
    calibration = AccelCalibration.load(path)
    if calibration_id(video) != calibration.calibration_id:
        raise ValueError(f"{path.name} was measured on a different camera from {video.name}'s")
    return calibration


@app.command(name="calibrate-accelerometer")
def calibrate_accelerometer(
    video: Annotated[
        Path,
        typer.Argument(help="An .insv in which the camera rests still, about 10 s, on each of its six sides"),
    ],
    output: Annotated[Path, typer.Option("--output", help="Where to write it, for --accel-calibration")],
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """Measure a camera's accelerometer gain and bias per axis against gravity.

    The six sides can come in any order, and the moves between them are skipped. Nothing is written
    unless the camera rested on all six.
    """
    video = video.expanduser()
    if not insv.is_insv(video):
        _fail_message(f"{video.name} is not an Insta360 .insv")
    try:
        calibration, report = accel_calibration.calibrate(insv.read_imu(video), calibration_id(video))
    except ValueError as error:
        _fail_message(f"No calibration written: {error}")
    record = {"source": f"calibrate-accelerometer: {video.name}", **calibration.record(), "report": report}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(dumps(record, indent=1))
    if json_output:
        typer.echo(dumps(record))
        return
    for rest in cast("list[dict[str, Any]]", report["rests"]):
        corrected = rest["corrected_length_mps2"]
        typer.echo(
            f"  {rest['start_s']:6.1f}-{rest['end_s']:5.1f} s  {rest['side'] or 'between two sides, unused'}: read "
            f"{rest['length_mps2']:.3f} m/s^2" + ("" if corrected is None else f", corrected {corrected:.3f}")
        )
    typer.echo(f"  gain {calibration.gain.round(4).tolist()}  bias {calibration.bias.round(4).tolist()} m/s^2")
    typer.echo(f"Wrote {output}")


@app.command(name="import-spherical")
def import_spherical(
    video: Annotated[
        Path,
        typer.Argument(
            help="Spherical (360) video: an equirectangular mp4 that declares its projection, or an Insta360 .insv"
        ),
    ],
    name: Annotated[str, typer.Option("--name", help="Capture session name")],
    stride: Annotated[int, typer.Option("--stride", help="Keep every Nth video frame")] = SPHERICAL_FRAME_STRIDE,
    max_width: Annotated[
        int | None,
        typer.Option(
            "--max-width",
            help="Downscale frames to at most this width before upload. Omitted, it is the width a "
            "default view can use; 0 keeps the camera's own resolution",
        ),
    ] = None,
    direct: Annotated[
        bool | None,
        typer.Option(
            "--direct/--no-direct",
            help="Store the capture straight into the stack's storage and create its row without a body, "
            "around the API's request limit (development stack only). Omitted, it happens when the capture "
            "would not fit through the API",
        ),
    ] = None,
    insv_width: Annotated[
        int | None,
        typer.Option(
            "--insv-width",
            help="Stitch an .insv at exactly this equirectangular width (even above its native width), "
            "in place of --max-width",
        ),
    ] = None,
    tags: Annotated[
        bool,
        typer.Option(
            "--tags/--no-tags",
            help="Search the frames for AprilTags (tag36h11), sample the video more densely around each one, "
            "and store their full-resolution sightings for tag-scale",
        ),
    ] = True,
    tag_dense_stride: Annotated[
        int | None,
        typer.Option(
            "--tag-dense-stride",
            help="Around a tag, keep every Nth video frame. Omitted, a quarter of --stride",
        ),
    ] = None,
    metres_per_map_unit: Annotated[
        float | None,
        typer.Option(
            "--metres-per-map-unit",
            help="An .insv's map units, so the reconstructor can model its two lenses' 31 mm offset: "
            "1.0 for metric pose priors, else the scale an earlier map of it was fitted to. Omitted, "
            "the lens geometry is still stored but not modelled",
        ),
    ] = None,
    insv_correction: Annotated[
        Path | None,
        typer.Option(
            "--insv-correction",
            help="Stitch an .insv with this camera's fitted correction file: rolling shutter (from the file's own "
            "gyro) and lens errors. Refused for another camera's .insv. Omitted, neither is corrected",
        ),
    ] = None,
    accel_calibration_file: Annotated[
        Path | None,
        typer.Option(
            "--accel-calibration",
            help="Correct the .insv's accelerometer with this camera's calibrate-accelerometer file, before it "
            "levels the frames and sets the map's scale",
        ),
    ] = None,
    level: Annotated[
        bool,
        typer.Option(
            "--level/--no-level",
            help="Turn each .insv frame upright with its own IMU as it is stitched, so that stretches filmed with "
            "the camera on its side match the rest. Needs --insv-correction",
        ),
    ] = False,
    workers: Annotated[
        int,
        typer.Option("--workers", min=1, help="Processes stitching an .insv with --insv-correction, ~3.5 GB each"),
    ] = 4,
    json_output: Annotated[bool, typer.Option("--json", help="Emit JSON instead of text")] = False,
) -> None:
    """Import a spherical video as a capture, without reconstructing it."""
    if metres_per_map_unit is not None and not metres_per_map_unit > 0:
        raise typer.BadParameter("must be positive", param_hint="--metres-per-map-unit")
    correction: StitchCorrection | None = None
    if insv_correction is not None:
        try:
            correction = _load_insv_correction(insv_correction, video)
        except (OSError, ValueError) as error:
            raise typer.BadParameter(str(error), param_hint="--insv-correction") from error
    elif level:
        raise typer.BadParameter("needs --insv-correction: the frames are turned in its stitch", param_hint="--level")
    accel: AccelCalibration | None = None
    if accel_calibration_file is not None:
        try:
            accel = _load_accel_calibration(accel_calibration_file, video)
        except (OSError, ValueError) as error:
            raise typer.BadParameter(str(error), param_hint="--accel-calibration") from error
    resolved_max_width = (
        max_width if max_width is not None else useful_pano_width(SPHERICAL_VIEW_SIZE, SPHERICAL_VIEW_FOV_DEG)
    )
    estimate = estimate_capture_size(video, stride, resolved_max_width)
    typer.echo(f"{video.name}: {estimate.describe()}", err=True)
    _announce_direct_store(estimate, direct)
    dense = (tag_dense_stride or default_tag_dense_stride(stride)) if tags else None
    result = run(
        _import_spherical(
            video,
            name,
            stride,
            resolved_max_width,
            direct,
            insv_width,
            dense,
            metres_per_map_unit,
            correction,
            accel,
            level,
            workers,
        )
    )
    if json_output:
        typer.echo(dumps(result))
        return
    typer.echo(f"Imported {result['name']} as capture {result['id']} ({result['frame_count']} frames)")


async def _reconstruct_spherical(
    video_path: Path,
    name: str,
    stride: int,
    max_width: int,
    options_json: str | None,
    target_keyframes: int | None,
    wait: bool,
    timeout_s: float,
    direct: bool | None = None,
    tag_dense_stride: int | None = None,
) -> ReconstructionReadWithQueue:
    # Extraction is minutes of decoding with nothing to show for it until the end, so it reports
    # per frame; the upload that follows is one body, so it can only announce itself.
    tar_bytes, frame_count, summary = await to_thread(
        build_spherical_capture_tar,
        video_path,
        stride,
        max_width,
        lambda current, total: emit_progress("extracting", current, total),
        None,
        tag_dense_stride,
        lambda current, total: emit_progress("sampling_tags", current, total),
    )
    # How many frames a video holds is only known once they are extracted, and the keyframe
    # threshold is derived from that count, so the options are settled here rather than by the
    # caller.
    options = _poseless_options(options_json, frame_count, target_keyframes)
    typer.echo(f"{video_path.name}: {summary}; capture is {_format_size(len(tar_bytes))}", err=True)
    use_direct = direct_store_wanted(direct, len(tar_bytes))
    emit_progress("storing" if use_direct else "uploading", detail=_format_size(len(tar_bytes)))
    async with authenticated_api_client() as api:
        try:
            capture = await submit_capture(api, name, tar_bytes, use_direct)
            record_capture_source(capture.id, video_path)
            typer.echo(
                f"{'Stored' if use_direct else 'Uploaded'} spherical capture {capture.id} ({frame_count} frames)",
                err=True,
            )
            emit_progress("queueing", detail=str(capture.id))
            return await create_reconstruction(api, capture.id, options, wait, timeout_s)
        except ApiException as exception:
            _fail(exception)


async def _reconstruct_poseless(
    image_dir: Path,
    name: str,
    focal_length: float,
    options: ReconstructionOptions,
    frame_interval_ms: int,
    wait: bool,
    timeout_s: float,
    capture_id: UUID | None = None,
) -> ReconstructionReadWithQueue:
    if capture_id is not None:
        async with authenticated_api_client() as api:
            try:
                return await create_reconstruction(api, capture_id, options, wait, timeout_s)
            except ApiException as exception:
                _fail(exception)
    tar_bytes, image_count = await to_thread(build_poseless_capture_tar, image_dir, focal_length, frame_interval_ms)
    async with authenticated_api_client() as api:
        try:
            capture = await upload_capture_session(api, f"{name}.tar", tar_bytes, DeviceType.ARFOUNDATION, name)
            typer.echo(f"Uploaded poseless capture {capture.id} ({image_count} images)", err=True)
            return await create_reconstruction(api, capture.id, options, wait, timeout_s)
        except ApiException as exception:
            _fail(exception)


async def _list_captures() -> list[CaptureSessionRead]:
    async with authenticated_api_client() as api:
        try:
            return await api.get_capture_sessions(_request_timeout=REQUEST_TIMEOUT)
        except ApiException as exception:
            _fail(exception)


# Whether a capture is spherical is recorded only in its manifest, so telling takes a fetch per
# capture. Best-effort and concurrent: a capture whose manifest cannot be read reports None rather
# than failing the listing, the same way frame stats degrade.
# Whether each capture is spherical, by capture id. A capture's tar never changes once stored, so
# the answer never does either, and asking costs a manifest fetch -- which the API serves by scanning
# the capture's tar in storage, hundreds of MB to over a GB. The dashboard's captures list asks for
# every capture every few seconds while anything runs, and uncached that was a 28 s listing on a
# loop that slowed localization queries from 2 s to 7 s by contending for the API and storage.
SPHERICAL_FLAGS_CACHE = DATA_DIR / "capture_spherical.json"


def _read_spherical_cache() -> dict[str, bool]:
    try:
        cached: object = loads(SPHERICAL_FLAGS_CACHE.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    if not isinstance(cached, dict):
        return {}
    return {str(k): v for k, v in cast("dict[object, object]", cached).items() if isinstance(v, bool)}


def _write_spherical_cache(flags: dict[str, bool]) -> None:
    # Replaced whole, through a temporary file: two listings can run at once, and a reader must
    # never see half a file.
    SPHERICAL_FLAGS_CACHE.parent.mkdir(parents=True, exist_ok=True)
    temporary = SPHERICAL_FLAGS_CACHE.with_suffix(f".{uuid4().hex}.tmp")
    temporary.write_text(dumps(flags, indent=1, sort_keys=True))
    temporary.replace(SPHERICAL_FLAGS_CACHE)


# The video each spherical capture was imported from, by capture id. A capture holds the frames but
# not the camera's motion data, and an .insv's IMU is what gives its map a metric scale (imu-scale),
# so the importer notes where the video lives. Local to this machine, like the caches beside it.
CAPTURE_SOURCES = DATA_DIR / "capture_sources.json"


def read_capture_sources() -> dict[str, str]:
    try:
        recorded: object = loads(CAPTURE_SOURCES.read_text())
    except (FileNotFoundError, ValueError):
        return {}
    if not isinstance(recorded, dict):
        return {}
    return {str(k): v for k, v in cast("dict[object, object]", recorded).items() if isinstance(v, str)}


def record_capture_source(capture_id: UUID, video: Path) -> None:
    sources = read_capture_sources()
    sources[str(capture_id)] = str(video.expanduser().resolve())
    CAPTURE_SOURCES.parent.mkdir(parents=True, exist_ok=True)
    temporary = CAPTURE_SOURCES.with_suffix(f".{uuid4().hex}.tmp")
    temporary.write_text(dumps(sources, indent=1, sort_keys=True))
    temporary.replace(CAPTURE_SOURCES)


async def spherical_flags(sessions: list[CaptureSessionRead]) -> list[bool | None]:
    """Whether each capture is spherical; None where its manifest could not be read.

    Answers are cached for good (see SPHERICAL_FLAGS_CACHE); a failed fetch is not, so it is asked
    again next time. Captures no longer listed are dropped from the cache when it is rewritten.
    """
    cache = _read_spherical_cache()
    # An imported reconstruction's stand-in capture holds no tar (size 0), so it has no manifest to
    # read: asking only earns a 500, on every listing, since a failure is not cached.
    missing = [s for s in sessions if str(s.id) not in cache and (s.size_bytes or 0) > 0]
    if missing:
        async with authenticated_api_client() as api:

            async def one(session: CaptureSessionRead) -> bool | None:
                try:
                    manifest_bytes = await api.get_capture_session_manifest_file(id=session.id)
                except ApiException:
                    return None
                manifest = CaptureSessionManifest.model_validate_json(manifest_bytes)
                return any(
                    isinstance(camera.camera_config, SphericalCameraConfig)
                    for rig in manifest.rigs
                    for camera in rig.cameras
                )

            fetched = await gather(*(one(session) for session in missing))
        listed = {str(s.id) for s in sessions}
        cache = {k: v for k, v in cache.items() if k in listed}
        cache.update({str(s.id): flag for s, flag in zip(missing, fetched, strict=True) if flag is not None})
        await to_thread(_write_spherical_cache, cache)
    return [cache.get(str(s.id)) for s in sessions]


async def _list_reconstructions() -> list[ReconstructionReadWithQueue]:
    async with authenticated_api_client() as api:
        try:
            return await api.get_reconstructions(_request_timeout=REQUEST_TIMEOUT)
        except ApiException as exception:
            _fail(exception)


def _delete_local_reconstruction_files(reconstruction_id: UUID) -> int:
    """This machine's cached export/render for a reconstruction; both are re-fetchable."""
    deleted = 0
    for path in (_cached_tar_path(reconstruction_id), _cached_png_path(reconstruction_id)):
        if path.exists():
            path.unlink()
            deleted += 1
    return deleted


def _localization_runs_of(reconstruction_id: UUID) -> list[str]:
    if not LOCALIZATIONS_DIR.exists():
        return []
    runs: list[str] = []
    for run_dir in LOCALIZATIONS_DIR.iterdir():
        for name in ("results.json", "request.json"):
            try:
                data = loads((run_dir / name).read_text())
            except (OSError, ValueError):
                continue
            if data.get("reconstruction_id") == str(reconstruction_id):
                runs.append(run_dir.name)
            break
    return runs


def _delete_local_runs(reconstruction_id: UUID) -> list[str]:
    runs = _localization_runs_of(reconstruction_id)
    for run_id in runs:
        rmtree(LOCALIZATIONS_DIR / run_id, ignore_errors=True)
    return runs


def _map_to_dict(row: Any, capture_names: dict[UUID, str], capture_of: dict[UUID, UUID]) -> dict[str, Any]:
    capture_id = capture_of.get(row.reconstruction_id)
    placement = (row.position_x, row.position_y, row.position_z, row.rotation_x, row.rotation_y, row.rotation_z)
    return {
        "id": str(row.id),
        "name": row.name,
        "reconstruction_id": str(row.reconstruction_id),
        "capture_session_id": str(capture_id) if capture_id else None,
        "capture_name": capture_names.get(capture_id) if capture_id else None,
        # What a device's picker labels this map with: the capture's name, not the map's own. Worth
        # reporting as its own field so a dashboard can show the same string the device shows.
        "device_label": (capture_names.get(capture_id) if capture_id else None) or row.name,
        "position": {"x": row.position_x, "y": row.position_y, "z": row.position_z},
        "rotation": {"x": row.rotation_x, "y": row.rotation_y, "z": row.rotation_z, "w": row.rotation_w},
        "is_identity_placement": all(v == 0.0 for v in placement) and row.rotation_w == 1.0,
        "created_at": row.created_at.isoformat() if getattr(row, "created_at", None) else None,
    }


async def _list_maps() -> list[dict[str, Any]]:
    async with authenticated_api_client() as api:
        try:
            rows = await api.get_localization_maps()
            reconstructions_by_id = {r.id: r for r in await api.get_reconstructions()}
            capture_names = {s.id: s.name for s in await api.get_capture_sessions(_request_timeout=REQUEST_TIMEOUT)}
        except ApiException as exception:
            _fail(exception)
    capture_of = {
        r.id: r.capture_session_id for r in reconstructions_by_id.values() if r.capture_session_id is not None
    }
    return sorted(
        (_map_to_dict(row, capture_names, capture_of) for row in rows),
        key=lambda r: r["created_at"] or "",
        reverse=True,
    )


async def _publish_map(reconstruction_id: UUID, name: str | None) -> dict[str, Any]:
    async with authenticated_api_client() as api:
        try:
            reconstruction = await api.get_reconstruction(id=reconstruction_id)
            capture_names = {s.id: s.name for s in await api.get_capture_sessions(_request_timeout=REQUEST_TIMEOUT)}
            capture_id = reconstruction.capture_session_id
            # The API rejects a second map for the same reconstruction on the table's UNIQUE
            # constraint; a name is the capture's unless one is given, matching the capture tool.
            #
            # The placement is identity: where this map's frame sits in the world frame a device
            # localizes into. Identity says "this map's frame is the world frame" -- right for one
            # map at a time, and the thing to change when several should share a frame, which is
            # exactly what the align page computes.
            created = await api.create_localization_map(
                LocalizationMapCreate(
                    reconstruction_id=reconstruction_id,
                    name=name or (capture_names.get(capture_id) if capture_id else None),
                    color=0,
                    position_x=0.0,
                    position_y=0.0,
                    position_z=0.0,
                    rotation_x=0.0,
                    rotation_y=0.0,
                    rotation_z=0.0,
                    rotation_w=1.0,
                )
            )
        except ApiException as exception:
            _fail(exception)
    capture_of = {reconstruction_id: capture_id} if capture_id else {}
    return _map_to_dict(created, capture_names, capture_of)


async def _unpublish_map(map_id: UUID) -> None:
    async with authenticated_api_client() as api:
        try:
            await api.delete_localization_map(id=map_id)
        except ApiException as exception:
            _fail(exception)


async def _delete_reconstruction_with(api: DefaultApi, reconstruction_id: UUID, cascade: bool) -> dict[str, Any]:
    removed: dict[str, Any] = {"localization_map": None, "localization_runs": [], "cached_files": 0}
    try:
        if cascade:
            # A localization map exists for anything that has been localized against (and for every
            # imported reconstruction); the API refuses the delete while one does.
            try:
                map_id = await api.get_reconstruction_localization_map(id=reconstruction_id)
            except ApiException as exception:
                if cast("int | None", exception.status) != 404:
                    raise
            else:
                await api.delete_localization_map(id=map_id)
                removed["localization_map"] = str(map_id)
        # Deletes the reconstruction's objects in the reconstructions bucket, then the row.
        await api.delete_reconstruction(id=reconstruction_id)
    except ApiException as exception:
        _fail(exception)
    if cascade:
        removed["localization_runs"] = await to_thread(_delete_local_runs, reconstruction_id)
        removed["cached_files"] = await to_thread(_delete_local_reconstruction_files, reconstruction_id)
    return removed


async def _delete_reconstruction(reconstruction_id: UUID, cascade: bool = False) -> dict[str, Any]:
    async with authenticated_api_client() as api:
        return await _delete_reconstruction_with(api, reconstruction_id, cascade)


async def _rename_capture(capture_id: UUID, name: str) -> CaptureSessionRead:
    async with authenticated_api_client() as api:
        try:
            return await api.update_capture_session(
                id=capture_id, capture_session_update=CaptureSessionUpdate(name=name)
            )
        except ApiException as exception:
            _fail(exception)


async def _delete_capture(capture_id: UUID, cascade: bool) -> dict[str, Any]:
    async with authenticated_api_client() as api:
        reconstructions: list[dict[str, Any]] = []
        try:
            if cascade:
                # Returns the capture's reconstruction ids.
                for reconstruction_id in await api.get_capture_session_reconstructions(id=capture_id):
                    removed = await _delete_reconstruction_with(api, reconstruction_id, cascade=True)
                    reconstructions.append({"id": str(reconstruction_id), **removed})
            # Deletes the capture's tar, then the row; refused while any reconstruction remains.
            await api.delete_capture_session(id=capture_id)
        except ApiException as exception:
            _fail(exception)
    return {"reconstructions": reconstructions}


def _format_size(num_bytes: int) -> str:
    size = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return f"{size:.1f} {unit}"
        size /= 1024
    return f"{size:.1f} TB"


def _print_table(headers: list[str], rows: list[list[str]]) -> None:
    if not rows:
        typer.echo("(none)")
        return
    widths = [max(len(cell) for cell in column) for column in zip(headers, *rows)]
    for row in (headers, ["-" * width for width in widths], *rows):
        typer.echo("  ".join(cell.ljust(width) for cell, width in zip(row, widths)))


async def _show(reconstruction_id: UUID, cache: bool = False) -> ReconstructionReadWithQueue:
    async with authenticated_api_client() as api:
        try:
            reconstruction = await api.get_reconstruction(id=reconstruction_id)
            if cache and reconstruction.status == ReconstructionStatus.SUCCEEDED:
                await _ensure_cached_tar(api, reconstruction_id)
            return reconstruction
        except ApiException as exception:
            _fail(exception)


# positions, colors, pose positions, pose orientations, each pose's capture frame id, and which
# capture it belongs to. The ids say the poses are in capture order; the rig index says where one
# capture's run ends, which the ids cannot -- captures recorded in one session number straight
# through, so nothing in the ids marks the seam.
ReconstructionGeometry = tuple[
    NDArray[np.float32],
    NDArray[np.uint8],
    NDArray[np.float32],
    NDArray[np.float32],
    NDArray[np.int64],
    NDArray[np.int64],
]


async def _fetch_point_cloud(reconstruction_id: UUID) -> tuple[NDArray[np.float32], NDArray[np.uint8]]:
    (
        positions,
        colors,
        _pose_positions,
        _pose_orientations,
        _frame_ids,
        _rig_indices,
    ) = await _fetch_reconstruction_geometry(reconstruction_id)
    return positions, colors


async def _fetch_reconstruction_geometry(reconstruction_id: UUID) -> ReconstructionGeometry:
    cached = _cached_tar_path(reconstruction_id)
    if not cached.exists():
        async with authenticated_api_client() as api:
            try:
                await _ensure_cached_tar(api, reconstruction_id)
            except ApiException as exception:
                _fail(exception)
    return _load_reconstruction_geometry(cached.read_bytes())


def _poses_from_sfm_text(
    tar: tarfile.TarFile,
) -> tuple[NDArray[np.float32], NDArray[np.float32], NDArray[np.int64], NDArray[np.int64]] | None:
    """Frame poses in capture order, read from the COLMAP text model rather than the npz.

    frames.txt lines are `FRAME_ID RIG_ID QW QX QY QZ TX TY TZ N [SENSOR_TYPE SENSOR_ID DATA_ID]...`
    holding rig_from_world; images.txt gives each data id a name whose stem is the capture
    timestamp. Returns None when either file is missing, which is the caller's cue to give up
    rather than guess.
    """
    try:
        frames_member = tar.extractfile("sfm_model/frames.txt")
        images_member = tar.extractfile("sfm_model/images.txt")
    except KeyError:
        return None
    if frames_member is None or images_member is None:
        return None

    # images.txt alternates a pose line and a points2D line; only the pose lines carry a name.
    image_timestamps: dict[int, int] = {}
    for line in images_member.read().decode().splitlines():
        if line.startswith("#") or not line.strip():
            continue
        fields = line.split()
        if len(fields) < 10:
            continue
        match = re.search(r"/(\d+)\.[A-Za-z0-9]+$", fields[9])
        if match:
            image_timestamps[int(fields[0])] = int(match.group(1))

    records: list[tuple[str, int, NDArray[np.float32], NDArray[np.float32]]] = []
    for line in frames_member.read().decode().splitlines():
        if line.startswith("#") or not line.strip():
            continue
        fields = line.split()
        rig_id = fields[1]
        rotation = Rotation.from_quat([float(fields[3]), float(fields[4]), float(fields[5]), float(fields[2])])
        translation = np.array([float(fields[6]), float(fields[7]), float(fields[8])])
        data_count = int(fields[9])
        data_ids = [int(fields[10 + index * 3 + 2]) for index in range(data_count)]
        timestamps = {image_timestamps[i] for i in data_ids if i in image_timestamps}
        if len(timestamps) != 1:
            continue
        world_from_rig = rotation.as_matrix().T
        records.append((
            rig_id,
            timestamps.pop(),
            (-world_from_rig @ translation).astype(np.float32),
            Rotation.from_matrix(world_from_rig).as_quat().astype(np.float32),
        ))
    if not records:
        return None

    records.sort(key=lambda record: (record[0], record[1]))
    rig_indices_by_id = {rig_id: index for index, rig_id in enumerate(sorted({record[0] for record in records}))}
    return (
        np.stack([record[2] for record in records]),
        np.stack([record[3] for record in records]),
        np.array([record[1] for record in records], dtype=np.int64),
        np.array([rig_indices_by_id[record[0]] for record in records], dtype=np.int64),
    )


def _load_reconstruction_geometry(tar_bytes: bytes) -> ReconstructionGeometry:
    with tarfile.open(fileobj=BytesIO(tar_bytes)) as tar:
        point_member = tar.extractfile(POINT_CLOUD_TAR_MEMBER)
        if point_member is None:
            raise RuntimeError(
                f"No {POINT_CLOUD_TAR_MEMBER} in the reconstruction tar — the reconstruction may not have succeeded"
            )
        point_data = np.load(BytesIO(point_member.read()))
        positions, colors = point_data["positions"], point_data["colors"]

        # Older reconstructions (or a reconstructor version predating pose export) may lack this
        # file; camera poses are a visualization extra, not required for the point cloud itself.
        pose_member = tar.extractfile(FRAME_POSES_TAR_MEMBER)
        if pose_member is not None:
            pose_data = np.load(BytesIO(pose_member.read()))
            pose_positions, pose_orientations = pose_data["positions"], pose_data["orientations"]
            if "frame_ids" in pose_data.files:
                frame_ids = pose_data["frame_ids"]
                rig_indices = pose_data.get("rig_indices", np.zeros(len(frame_ids), dtype=np.int64))
            else:
                # Written before poses were ordered: the npz records neither the order nor the ids,
                # so it cannot be sorted. It does not have to be -- sfm_model/frames.txt carries the
                # same poses with their rig and data ids, and images.txt maps those to capture
                # timestamps. Rebuilding from those two gives the ordering the npz lacks, so every
                # reconstruction already on disk reads correctly without being run again.
                recovered = _poses_from_sfm_text(tar)
                if recovered is not None:
                    pose_positions, pose_orientations, frame_ids, rig_indices = recovered
                else:
                    frame_ids = np.empty(0, dtype=np.int64)
                    rig_indices = np.empty(0, dtype=np.int64)
        else:
            pose_positions = np.empty((0, 3), dtype=np.float32)
            pose_orientations = np.empty((0, 4), dtype=np.float32)
            frame_ids = np.empty(0, dtype=np.int64)
            rig_indices = np.empty(0, dtype=np.int64)

    return positions, colors, pose_positions, pose_orientations, frame_ids, rig_indices


# Mirrors the `images[]` entry shape `_localize_one_image` produces (see LocalizationImage in the
# dashboard's types.ts) so a reconstruction's own poses and a localization run's estimated poses
# can be viewed/consumed with the same tooling. `path`/`thumbnail_base64` are always null here —
# frame_poses.npz carries no image bytes or filenames, only one pose per registered rig frame.
def _pose_to_localization_image(
    index: int, position: NDArray[np.float32], quaternion_xyzw: NDArray[np.float32]
) -> dict[str, Any]:
    roll, pitch, yaw = Rotation.from_quat(quaternion_xyzw).as_euler("xyz", degrees=True)
    return {
        "index": index,
        "filename": f"frame_{index:04d}",
        "path": None,
        "status": "ok",
        "error": None,
        "position": {"x": float(position[0]), "y": float(position[1]), "z": float(position[2])},
        "quaternion_xyzw": [float(v) for v in quaternion_xyzw],
        "rpy_deg": {"roll": float(roll), "pitch": float(pitch), "yaw": float(yaw)},
        "thumbnail_base64": None,
    }


def _render_point_cloud(
    positions: NDArray[np.float32],
    colors: NDArray[np.uint8],
    output: Path,
    max_points: int | None,
    point_size: float,
    elev: float,
    azim: float,
    radius_percentile: float,
) -> int:
    if max_points is not None and len(positions) > max_points:
        indices = np.random.default_rng(0).choice(len(positions), size=max_points, replace=False)
        positions = positions[indices]
        colors = colors[indices]

    # mplot3d's Axes3D is not fully typed upstream (methods below infer parameter types from
    # untyped defaults, e.g. scatter's `zs: int = 0`), hence the blanket ignores through this block.
    fig = plt.figure(figsize=(10, 10))  # pyright: ignore[reportUnknownMemberType]
    ax = fig.add_subplot(projection="3d")
    ax.scatter(  # pyright: ignore[reportUnknownMemberType]
        positions[:, 0],
        positions[:, 1],
        positions[:, 2],  # pyright: ignore[reportArgumentType]
        c=colors / 255.0,
        s=point_size,  # pyright: ignore[reportArgumentType]
        linewidths=0,
    )
    ax.view_init(elev=elev, azim=azim)  # pyright: ignore[reportUnknownMemberType]
    ax.set_axis_off()  # pyright: ignore[reportUnknownMemberType]
    ax.set_box_aspect((1, 1, 1))  # pyright: ignore[reportUnknownMemberType]

    # Median + percentile radius rather than mean/max: a handful of stray SfM points far from
    # the map body would otherwise blow out the bounding box and shrink everything else to a
    # speck.
    center = np.median(positions, axis=0)
    radius = float(np.percentile(np.linalg.norm(positions - center, axis=1), radius_percentile)) or 1.0
    ax.set_xlim(center[0] - radius, center[0] + radius)  # pyright: ignore[reportUnknownMemberType]
    ax.set_ylim(center[1] - radius, center[1] + radius)  # pyright: ignore[reportUnknownMemberType]
    ax.set_zlim(center[2] - radius, center[2] + radius)  # pyright: ignore[reportUnknownMemberType]

    output.parent.mkdir(parents=True, exist_ok=True)
    fig.tight_layout(pad=0)
    fig.savefig(output, dpi=200)  # pyright: ignore[reportUnknownMemberType]
    plt.close(fig)
    return len(positions)


async def _localize(
    reconstruction_id: UUID,
    images: list[tuple[Path, str, bytes]],
    retrieval_top_k: int,
    ransac_threshold: float,
    use_chunking: bool,
    query_camera: PinholeCameraConfig | None = None,
    report_progress: Callable[[int], None] | None = None,
    detail: bool = False,
    detail_dir: Path | None = None,
) -> tuple[UUID, list[dict[str, Any]]]:
    async with authenticated_api_client() as api:
        try:
            reconstruction = await api.get_reconstruction(id=reconstruction_id)
            capture_id = reconstruction.capture_session_id
            if capture_id is None:
                raise RuntimeError(f"Reconstruction {reconstruction_id} has no capture session")

            camera_config, axis_convention = await _query_camera(api, reconstruction_id, capture_id, query_camera)

            map_id = await _get_or_create_localization_map(api, reconstruction_id)

            entries: list[dict[str, Any]] = []
            for index, (path, name, image_bytes) in enumerate(images):
                entry = await _localize_one_image(
                    api,
                    map_id,
                    camera_config,
                    axis_convention,
                    index,
                    path,
                    name,
                    image_bytes,
                    retrieval_top_k,
                    ransac_threshold,
                    use_chunking,
                    detail,
                    detail_dir,
                )
                entries.append(entry)
                if report_progress is not None:
                    report_progress(index + 1)
        except ApiException as exception:
            _fail(exception)
    return capture_id, entries


def _query_camera_override(
    sample_image: Path, fov_deg: float | None, focal_length: float | None
) -> PinholeCameraConfig | None:
    """The camera the query images were taken with, when the caller states it.

    Query images need not come from the camera that built the map, and against a
    spherical map they cannot: its cameras are rendered fisheye views of a sphere,
    and the sphere itself has no intrinsics at all. Stating the lens here beats
    inferring one that happens to parse.
    """
    if fov_deg is not None and focal_length is not None:
        raise typer.BadParameter("give --fov-deg or --focal-length, not both")
    if fov_deg is None and focal_length is None:
        return None
    with Image.open(sample_image) as image:
        width, height = image.size
    if focal_length is None:
        assert fov_deg is not None
        if not 0 < fov_deg < 180:
            raise typer.BadParameter(f"--fov-deg is {fov_deg}; a perspective camera's is between 0 and 180")
        focal_length = (width / 2) / tan(radians(fov_deg) / 2)
    return PinholeCameraConfig(
        width=width,
        height=height,
        orientation="TOP_LEFT",
        fx=focal_length,
        fy=focal_length,
        cx=width / 2,
        cy=height / 2,
    )


async def _query_camera(
    api: DefaultApi, reconstruction_id: UUID, capture_id: UUID, override: PinholeCameraConfig | None = None
) -> tuple[PinholeCameraConfig, AxisConvention]:
    # Query images are assumed to come from the capture's camera. An imported reconstruction
    # (POST /reconstructions/tar) hangs off a stand-in capture session with no tar, so the manifest
    # fetch fails (500 "Download failed", or 404 if the tar lacks manifest.json); fall back to the
    # map's own camera, in the OpenCV convention every sfm_model is written in.
    try:
        manifest_bytes = await api.get_capture_session_manifest_file(id=capture_id)
    except ApiException as exception:
        if cast("int | None", exception.status) not in (404, 500):
            raise
        typer.echo(
            f"Capture {capture_id} has no manifest (imported reconstruction?); using the reconstruction's own camera",
            err=True,
        )
        if override is not None:
            return override, AxisConvention.OPENCV
        return _camera_config_from_tar(await _ensure_cached_tar(api, reconstruction_id)), AxisConvention.OPENCV
    manifest = CaptureSessionManifest.model_validate_json(manifest_bytes)
    axis_convention = AxisConvention(manifest.axis_convention.value)
    if override is not None:
        return override, axis_convention
    camera_config = manifest.rigs[0].cameras[0].camera_config
    if not isinstance(camera_config, PinholeCameraConfig):
        raise TypeError(
            f"Capture {capture_id}'s camera is a {type(camera_config).__name__}, which carries no pinhole "
            "intrinsics to lend the query images -- a spherical capture has none, and the views its map was "
            "built from are fisheye. State the query images' own lens with --fov-deg or --focal-length."
        )
    return PinholeCameraConfig(**camera_config.model_dump()), axis_convention


def _camera_config_from_tar(tar_path: Path) -> PinholeCameraConfig:
    with tarfile.open(tar_path) as tar:
        member = tar.extractfile("sfm_model/cameras.txt")
        if member is None:
            raise RuntimeError(f"{tar_path} has no sfm_model/cameras.txt")
        lines = [line.split() for line in member.read().decode().splitlines() if line and not line.startswith("#")]
    if len(lines) != 1 or lines[0][1] != "PINHOLE":
        raise RuntimeError(f"Expected exactly one PINHOLE camera in {tar_path}, got {[line[:2] for line in lines]}")
    _camera_id, _model, width, height, fx, fy, cx, cy = lines[0]
    return PinholeCameraConfig(
        width=int(width),
        height=int(height),
        orientation="TOP_LEFT",
        fx=float(fx),
        fy=float(fy),
        cx=float(cx),
        cy=float(cy),
    )


async def _get_or_create_localization_map(api: DefaultApi, reconstruction_id: UUID) -> UUID:
    try:
        return await api.get_reconstruction_localization_map(id=reconstruction_id)
    except ApiException as exception:
        if cast("int | None", exception.status) != 404:
            raise
        created = await api.create_localization_map(
            LocalizationMapCreate(
                reconstruction_id=reconstruction_id,
                position_x=0.0,
                position_y=0.0,
                position_z=0.0,
                rotation_x=0.0,
                rotation_y=0.0,
                rotation_z=0.0,
                rotation_w=1.0,
                color=0,
            )
        )
        return created.id


async def _localize_one_image(
    api: DefaultApi,
    map_id: UUID,
    camera_config: PinholeCameraConfig,
    axis_convention: AxisConvention,
    index: int,
    image_path: Path,
    image_name: str,
    image_bytes: bytes,
    retrieval_top_k: int,
    ransac_threshold: float,
    use_chunking: bool,
    detail: bool = False,
    detail_dir: Path | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "index": index,
        "filename": image_name,
        "path": str(image_path),
        "status": "failed",
        "error": None,
        "position": None,
        "quaternion_xyzw": None,
        "rpy_deg": None,
        "metrics": None,
        "has_detail": False,
        "thumbnail_base64": _build_thumbnail_data_uri(image_bytes),
    }

    try:
        # A per-image failure (bad frame, no match) shouldn't abort the whole directory — same
        # rationale as fit_calibration.py's per-timestamp try/except around this same call.
        responses = await api.localize_image(
            map_ids=[map_id],
            camera_config=camera_config,
            axis_convention=axis_convention,
            image=(image_name, image_bytes),
            retrieval_top_k=retrieval_top_k,
            ransac_threshold=ransac_threshold,
            use_chunking=use_chunking,
            detail=detail,
        )
    except ApiException as exception:
        reason, failure_detail = _localization_failure(exception)
        entry["error"] = reason
        # A failed query is the one most worth looking at closely, so its detail is kept on
        # exactly the same terms as a successful one.
        if failure_detail is not None:
            entry["has_detail"] = _write_detail(detail_dir, index, failure_detail)
        return entry

    if not responses:
        entry["error"] = "No localization match"
        return entry

    # camera_from_map_transform is world-to-camera (extrinsic); invert to get the camera's own
    # position/orientation in map/world coordinates — same convention frame_poses.npz uses, and
    # the same inversion fit_calibration.py does for the calibration corpus.
    best = responses[0]
    translation = best.camera_from_map_transform.translation
    rotation = best.camera_from_map_transform.rotation
    camera_from_map_rotation = Rotation.from_quat([rotation.x, rotation.y, rotation.z, rotation.w]).as_matrix()
    camera_from_map_translation = np.array([translation.x, translation.y, translation.z])
    position = -camera_from_map_rotation.T @ camera_from_map_translation
    world_from_camera = Rotation.from_matrix(camera_from_map_rotation.T)
    quat_xyzw = world_from_camera.as_quat()
    roll, pitch, yaw = world_from_camera.as_euler("xyz", degrees=True)

    entry["status"] = "ok"
    entry["position"] = {"x": float(position[0]), "y": float(position[1]), "z": float(position[2])}
    entry["quaternion_xyzw"] = [float(v) for v in quat_xyzw]
    entry["rpy_deg"] = {"roll": float(roll), "pitch": float(pitch), "yaw": float(yaw)}
    # The localizer has always returned these and the run table has always thrown them away,
    # which left "it localized" and "it localized well" indistinguishable. Cheap to keep.
    entry["metrics"] = _summarize_metrics(best.metrics)
    if best.detail is not None:
        entry["has_detail"] = _write_detail(detail_dir, index, best.detail.to_dict())
    return entry


def _summarize_metrics(metrics: Any) -> dict[str, Any]:
    """The scalar quality signals, flattened for the run table.

    Deliberately excludes the covariance matrices: they are 6x6 each and belong in the
    per-image detail file, not in a results.json the dashboard loads whole.
    """
    return {
        "num_inliers": metrics.num_inliers,
        "num_correspondences": metrics.num_correspondences,
        "num_matches": metrics.num_matches,
        "inlier_ratio": metrics.inlier_ratio,
        "inlier_coverage": metrics.inlier_coverage,
        "reprojection_error_median": metrics.reprojection_error_median,
        "confidence_tight": metrics.confidence_tight,
        "confidence_loose": metrics.confidence_loose,
        "confidence_is_calibrated": metrics.confidence_is_calibrated,
    }


def _localization_failure(exception: ApiException) -> tuple[str, dict[str, Any] | None]:
    """The API's own reason for a 4xx, and the failing query's detail when it carries one.

    The API answers a total localization failure with `{detail: str, extra: [...]}`, where each
    `extra` entry is one reconstruction's failure including its diagnostic payload. Falling back
    to `str(exception)` keeps the old behaviour for every other error shape.
    """
    body = cast("str | bytes | None", exception.body)
    if body is None:
        return str(exception), None
    try:
        payload = cast("dict[str, Any]", loads(body))
    except (ValueError, TypeError):
        return str(exception), None
    message = payload.get("detail")
    extra = payload.get("extra")
    failure_detail = None
    if isinstance(extra, list) and extra and isinstance(extra[0], dict):
        candidate = cast("dict[str, Any]", extra[0]).get("detail")
        if isinstance(candidate, dict):
            failure_detail = cast("dict[str, Any]", candidate)
    return (message if isinstance(message, str) and message else str(exception)), failure_detail


def _write_detail(detail_dir: Path | None, index: int, detail: dict[str, Any]) -> bool:
    """Persist one query's detail beside the run, out of line from results.json.

    Correspondence arrays for a dozen candidates run to tens of thousands of numbers per query,
    so folding them into results.json would make the dashboard's run table load a payload
    hundreds of times larger than the poses it renders. One file per image, fetched only when
    someone opens that image.
    """
    if detail_dir is None:
        return False
    detail_dir.mkdir(parents=True, exist_ok=True)
    (detail_dir / f"{index}.json").write_text(dumps(detail))
    return True


def _build_thumbnail_data_uri(image_bytes: bytes) -> str:
    image = Image.open(BytesIO(image_bytes)).convert("RGB")
    image.thumbnail(LOCALIZATION_THUMBNAIL_SIZE)
    buffer = BytesIO()
    image.save(buffer, format="JPEG", quality=80)
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{encoded}"


def _load_localization_run(run_id: str) -> dict[str, Any]:
    results_path = LOCALIZATIONS_DIR / run_id / "results.json"
    if not results_path.exists():
        typer.echo(f"No localization run found: {run_id}", err=True)
        raise typer.Exit(1)
    result: dict[str, Any] = loads(results_path.read_text())
    return result


def _annotation_font() -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    try:
        return ImageFont.truetype("DejaVuSans-Bold.ttf", 22)
    except OSError:
        return ImageFont.load_default()


def _annotate_pose_image(source_path: Path, image_entry: dict[str, Any]) -> Image.Image:
    image = Image.open(source_path).convert("RGB")
    draw = ImageDraw.Draw(image)
    if image_entry["status"] == "ok":
        position, rpy = image_entry["position"], image_entry["rpy_deg"]
        text = (
            f"XYZ: {position['x']:.3f}, {position['y']:.3f}, {position['z']:.3f}\n"
            f"RPY: {rpy['roll']:.1f}, {rpy['pitch']:.1f}, {rpy['yaw']:.1f}"
        )
    else:
        text = "Localization failed"
    draw.multiline_text((12, 12), text, font=_annotation_font(), fill="white", stroke_width=2, stroke_fill="black")
    return image


async def _run_pipeline(
    tar_name: str,
    tar_bytes: bytes,
    device_type: DeviceType,
    name: str,
    options_json: str | None,
    wait: bool,
    timeout_s: float,
) -> tuple[CaptureSessionRead, ReconstructionReadWithQueue]:
    async with authenticated_api_client() as api:
        try:
            session = await upload_capture_session(api, tar_name, tar_bytes, device_type, name, None)
            reconstruction = await create_reconstruction(api, session.id, _parse_options(options_json), wait, timeout_s)
            return session, reconstruction
        except ApiException as exception:
            _fail(exception)


def _fail_message(message: str) -> NoReturn:
    """Stop with an explanation, for a refusal that is ours rather than the API's."""
    typer.echo(message, err=True)
    raise typer.Exit(1)


def _fail(exception: ApiException) -> NoReturn:
    # str(ApiException) is a multi-line dump (status line, every response header, then the body);
    # the useful part is the body's "detail", so surface that and keep the status for context.
    detail: str | None = None
    body = cast("bytes | str | None", getattr(exception, "body", None) or getattr(exception, "data", None))
    if body is not None:
        try:
            parsed = loads(body)
            value = cast("dict[str, object]", parsed).get("detail") if isinstance(parsed, dict) else None
            detail = str(value) if value is not None else None
        except ValueError:
            detail = body.decode(errors="replace") if isinstance(body, bytes) else body
    status = getattr(exception, "status", None)
    typer.echo(f"Request failed ({status}): {detail or exception}".strip(), err=True)
    raise typer.Exit(1)


COMPARISONS_DIR = DATA_DIR / "comparisons"
ALIGNMENTS_DIR = DATA_DIR / "alignments"


@app.command(name="compare-localizations")
def compare_localizations(
    reference_run_id: Annotated[str, typer.Argument(help="The run taken as truth")],
    run_id: Annotated[str, typer.Argument(help="The run being measured; same images, possibly another map")],
    fit: Annotated[
        bool, typer.Option("--fit", help="Fit a Sim(3) to the paired camera centres even when the maps are linked")
    ] = False,
    reference_grade_only: Annotated[
        bool,
        typer.Option(
            "--reference-grade-only",
            help="Score only against the reference run's reference-grade poses (BLK runs grade each pose)",
        ),
    ] = False,
    json_output: Annotated[bool, typer.Option("--json")] = False,
) -> None:
    """Per-image position and rotation errors of one localization run against another.

    The run's poses are carried into the reference map's frame by the same reconstruction
    (identity), a stored alignment between the two maps, or failing those a Sim(3) fitted to the
    paired camera centres. Written to data/comparisons/<id>.json.
    """
    from scripts import localization_compare

    def load(identifier: str) -> dict[str, Any]:
        path = LOCALIZATIONS_DIR / identifier / "results.json"
        if not path.is_file():
            raise typer.BadParameter(f"No finished localization run {identifier}")
        return loads(path.read_text())

    reference, run = load(reference_run_id), load(run_id)
    try:
        result = localization_compare.compare(
            reference,
            run,
            localization_compare.read_alignments(ALIGNMENTS_DIR),
            force_fit=fit,
            reference_grade_only=reference_grade_only,
        )
    except ValueError as error:
        typer.echo(str(error), err=True)
        raise typer.Exit(1) from error
    comparison_id = str(uuid4())
    record = {
        "id": comparison_id,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "reference_run_id": reference_run_id,
        "run_id": run_id,
        "reference_reconstruction_id": reference.get("reconstruction_id"),
        "reconstruction_id": run.get("reconstruction_id"),
        "reference_image_dir": reference.get("image_dir"),
        "image_dir": run.get("image_dir"),
        "reference_grade_only": reference_grade_only,
        **result,
    }
    COMPARISONS_DIR.mkdir(parents=True, exist_ok=True)
    (COMPARISONS_DIR / f"{comparison_id}.json").write_text(dumps(record))
    if json_output:
        typer.echo(dumps({k: v for k, v in record.items() if k != "rows"}))
        return
    summary = result["summary"]
    typer.echo(
        f"{summary.get('count', 0)} images posed by both ({result['alignment']['kind']} alignment): position median "
        f"{summary.get('t_median_m', float('nan')):.3f} m, rotation median {summary.get('r_median_deg', float('nan')):.2f} deg"
    )


if __name__ == "__main__":
    app()
