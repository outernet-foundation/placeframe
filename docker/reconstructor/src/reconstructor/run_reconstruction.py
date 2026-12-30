from __future__ import annotations

import tarfile
from collections.abc import Callable
from io import BytesIO
from os import environ
from pathlib import Path
from shutil import rmtree
from typing import Any
from uuid import UUID

from common.boto_clients import create_s3_client
from core.camera_config import CameraConfig, SphericalCameraConfig
from core.capture_session_manifest import CaptureSessionManifest
from core.image_preprocess import canonicalize_image
from core.h5 import write_features, write_global_descriptors
from core.lightglue import DescriptorsArrays, KeypointsArrays, MatchIndices
from core.model_wrappers import (
    LocalFeatureOutput,
    make_global_descriptor_extractor,
    make_local_feature_extractor,
    make_local_feature_matcher_for_arrays,
)
from core.opq import encode_descriptors, train_opq_matrix, train_pq_quantizer, write_opq_matrix, write_pq_quantizer
from core.reconstruction_metrics import ReconstructionMetrics
from core.reconstruction_options import ReconstructionOptions
from core.model_wrappers import RetrievalDim
from core.tensor_types import TT
from neural_networks.models import load_aliked, load_DIR, load_lightglue
from numpy import asarray, ascontiguousarray, float32, float64, random, vstack
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from placeframe_lease_server_client import ReconstructionStatus
from pycolmap._core import set_random_seed  # noqa: PLC2701 — no public API
from torch import Tensor, cuda, from_numpy, inference_mode  # type: ignore

from .batching import LIGHTGLUE_BATCH_SIZE_ENV, lightglue_batch_size
from .colmap import COLMAP_DB_FILE, run_colmap_reconstruction
from .keyframes import select_keyframes_by_distance
from .metrics_builder import MetricsBuilder
from .options_builder import OptionsBuilder
from .pairs import generate_image_pairs, write_pairs, write_pairs_with_source
from .progress_publisher import ReconstructionPublisher
from .rig import Rig
from .rough_path import check_can_limit
from .dual_fisheye import DUAL_FISHEYE_MEMBER, DualFisheye
from .spherical import inside_image_circle, inside_own_lens, render_spherical_views, spherical_frame_count
from .settings import get_settings

DEVICE = "cuda" if cuda.is_available() else "cpu"

WORK_DIR = Path("/tmp/reconstruction")
CAPTURE_SESSION_DIRECTORY = WORK_DIR / "capture_session"

COMPRESSION_OPQ_NUMBER_OF_SUBVECTORS = 16
COMPRESSION_OPQ_NUMBER_OF_BITS_PER_SUBVECTOR = 8
COMPRESSION_OPQ_NUMBER_OF_TRAINING_ITERATIONS = 20

global_descriptor_extractor: Callable[[Tensor], TT[RetrievalDim]]
local_feature_extractor: Callable[[Tensor], LocalFeatureOutput]
local_feature_matcher: Callable[
    [
        list[tuple[str, str]],
        KeypointsArrays,
        DescriptorsArrays,
        dict[str, tuple[int, int]],
        int,
        Callable[[int], None] | None,
    ],
    MatchIndices,
]

# Underlying ALIKED model retained for per-job `dkd.n_limit` configuration; the typed wrapper
# above is the call-path entry point.
_aliked_model: Any = None


def load_models():
    print(f"Using device: {DEVICE}")

    global _aliked_model, global_descriptor_extractor, local_feature_extractor, local_feature_matcher
    _aliked_model = load_aliked(device=DEVICE)
    global_descriptor_extractor = make_global_descriptor_extractor(load_DIR(DEVICE))
    local_feature_extractor = make_local_feature_extractor(_aliked_model)
    local_feature_matcher = make_local_feature_matcher_for_arrays(load_lightglue(DEVICE), DEVICE)


@inference_mode()
def run_reconstruction(
    reconstruction_id: UUID,
    capture_id: UUID,
    reconstruction_options: ReconstructionOptions,
    publisher: ReconstructionPublisher,
    metrics: MetricsBuilder,
) -> ReconstructionMetrics:

    settings = get_settings()
    s3_client = create_s3_client(
        minio_endpoint_url=settings.minio_endpoint_url,
        minio_access_key=settings.minio_access_key,
        minio_secret_key=settings.minio_secret_key,
    )

    print(
        f"Downloading capture session archive for capture session ID: {capture_id} from bucket {settings.captures_bucket}"
    )
    bytes = s3_client.get_object(Bucket=settings.captures_bucket, Key=f"{capture_id}.tar")["Body"].read()
    print(f"Downloaded capture session archive, size: {len(bytes)} bytes")
    # Download and validate capture session manifest. The folder is emptied first: a capture's optional
    # members (its IMU, its lens geometry) are looked for by name, so one left by the job before would
    # be taken for this capture's own.
    rmtree(CAPTURE_SESSION_DIRECTORY, ignore_errors=True)
    with tarfile.open(fileobj=BytesIO(bytes), mode="r:*") as tar:
        tar.extractall(path=CAPTURE_SESSION_DIRECTORY)

    with open(CAPTURE_SESSION_DIRECTORY / "manifest.json", "rb") as file:
        capture_session_manifest = CaptureSessionManifest.model_validate_json(file.read().decode("utf-8"))

    held_out = (
        set(reconstruction_options.held_out_frame_timestamps)
        if reconstruction_options.held_out_frame_timestamps
        else None
    )

    # Load rigs (applying axis convention transformations as needed)
    rigs = {
        rig.id: Rig(
            rig,
            capture_session_manifest.axis_convention,
            (CAPTURE_SESSION_DIRECTORY / f"{rig.id}/frames.csv").read_text(),
            held_out_frame_timestamps=held_out,
            # A spherical rig is expanded into views here, so it needs the layout options.
            options=reconstruction_options,
            # An .insv capture can say which lens each part of its sphere came from (dual_fisheye).
            dual_fisheye=DualFisheye.load(CAPTURE_SESSION_DIRECTORY / rig.id / DUAL_FISHEYE_MEMBER),
        )
        for rig in capture_session_manifest.rigs
    }

    if reconstruction_options.retrieval_max_path_distance_m > 0:
        check_can_limit(rigs, CAPTURE_SESSION_DIRECTORY)

    is_multi_camera_capture = any(rig.is_multi_camera for rig in rigs.values())
    has_rendered_views = any(rig.spherical_expansion is not None for rig in rigs.values())
    options = OptionsBuilder(
        reconstruction_options,
        is_multi_camera_capture=is_multi_camera_capture,
        has_rendered_views=has_rendered_views,
    )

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

    if reconstruction_options.deterministic_seed is not None:
        random.seed(reconstruction_options.deterministic_seed)  # noqa: NPY002 — pycolmap reads numpy's global random state; can't use default_rng()
        set_random_seed(reconstruction_options.deterministic_seed)

    # Apply per-reconstruction keypoint cap by mutating the DKD module's threshold-mode n_limit.
    # ALIKED itself is loaded once at startup; only this cap is per-job.
    _aliked_model.dkd.n_limit = options.max_keypoints_per_image()

    # Extract features
    global_descriptors: dict[str, NDArray[float32]] = {}  # noqa: TID251 — tracked in PLE-233
    keypoints = KeypointsArrays({})
    descriptors = DescriptorsArrays({})
    sizes: dict[str, tuple[int, int]] = {}
    # Rig() has already rejected anything a reconstructor cannot model, so these
    # are pinhole; the annotation follows the manifest's own type.
    # Keyed by the rig's camera id, which for a spherical capture is a rendered
    # view (camera0_A), not the sphere the capture actually holds.
    image_list: list[tuple[str, CameraConfig]] = [
        (f"{rig_id}/{camera_id}/{frame_id}.jpg", camera[0].camera_config)
        for rig_id, rig in rigs.items()
        for camera_id, camera in rig.cameras.items()
        for frame_id in rig.frame_poses.keys()
    ]
    # A spherical capture holds whole spheres, which no camera model represents;
    # render the views its rig was expanded into before anything reads an image.
    # Rendering is counted as part of feature extraction, one tick per sphere,
    # because on a large capture it takes as long as the extraction itself and
    # the phase would otherwise sit with no count at all.
    render_total = sum(spherical_frame_count(rig) for rig in rigs.values())
    publisher.set_phase(ReconstructionStatus.EXTRACTING_FEATURES, total=render_total + len(image_list))
    rendered = 0

    def on_rendered_frame() -> None:
        nonlocal rendered
        rendered += 1
        publisher.on_progress(rendered)

    for rig in rigs.values():
        render_spherical_views(rig, CAPTURE_SESSION_DIRECTORY, on_rendered_frame)

    for index, (image_name, camera_config) in enumerate(image_list):
        publisher.on_progress(render_total + index + 1)

        image_path = CAPTURE_SESSION_DIRECTORY / image_name
        image = canonicalize_image(image_path.read_bytes(), camera_config.orientation)
        rgb_tensor = from_numpy(asarray(image, dtype=float32)).permute(2, 0, 1).div(255.0)

        # Write image back to disk, so incremental_mapping samples the processed image for point cloud colorization
        image.save(image_path)

        image_descriptor = global_descriptor_extractor(rgb_tensor.unsqueeze(0).to(device=DEVICE))
        image_keypoints, image_descriptors = local_feature_extractor(rgb_tensor.unsqueeze(0).to(device=DEVICE))

        if isinstance(camera_config, SphericalCameraConfig):
            # Outside a rendered view's image circle the frame is black, and that
            # hard edge sits at the same pixels in every frame: features there
            # would match frame to frame like a pattern stuck to the lens.
            inside = inside_image_circle(image_keypoints, image.width)
            image_keypoints, image_descriptors = image_keypoints[inside], image_descriptors[inside]
            rig_id, camera_id, _ = image_name.split("/")
            expansion = rigs[rig_id].spherical_expansion
            if expansion is not None:
                own = inside_own_lens(expansion, camera_id, image_keypoints, image.width)
                if own is not None:
                    image_keypoints, image_descriptors = image_keypoints[own], image_descriptors[own]

        global_descriptors[image_name] = image_descriptor.cpu().numpy().astype(float32, copy=False)
        keypoints[image_name] = image_keypoints.cpu().numpy().astype(float32, copy=False)
        descriptors[image_name] = image_descriptors.cpu().numpy().astype(float32, copy=False)
        sizes[image_name] = (image.height, image.width)

    # Write global descriptors to storage
    file_name, file_bytes = write_global_descriptors(WORK_DIR, global_descriptors)
    _put_artifact(s3_client, settings.reconstructions_bucket, reconstruction_id, file_name, file_bytes)

    pairs = generate_image_pairs(
        rigs,
        global_descriptors,
        options.sequential_window_m(),
        options.retrieval_neighbors(),
        options.retrieval_min_score(),
        options.cross_rig_pair_distance_m(),
        options.spherical_sequential_views(),
    )
    file_name, file_bytes = write_pairs(pairs, WORK_DIR)
    _put_artifact(s3_client, settings.reconstructions_bucket, reconstruction_id, file_name, file_bytes)
    file_name, file_bytes = write_pairs_with_source(pairs, WORK_DIR)
    _put_artifact(s3_client, settings.reconstructions_bucket, reconstruction_id, file_name, file_bytes)

    # Combine all descriptors into a single array for training OPQ and PQ
    descriptor_array = ascontiguousarray(vstack([descriptor for descriptor in descriptors.values()]), dtype=float32)

    # Train OPQ matrix
    publisher.set_phase(ReconstructionStatus.TRAINING_OPQ_MATRIX)
    opq_matrix = train_opq_matrix(
        COMPRESSION_OPQ_NUMBER_OF_SUBVECTORS,
        COMPRESSION_OPQ_NUMBER_OF_TRAINING_ITERATIONS,
        descriptor_array,
    )
    file_name, file_bytes = write_opq_matrix(opq_matrix, WORK_DIR)
    _put_artifact(s3_client, settings.reconstructions_bucket, reconstruction_id, file_name, file_bytes)

    # Train PQ quantizer
    publisher.set_phase(ReconstructionStatus.TRAINING_PRODUCT_QUANTIZER)
    product_quantizer = train_pq_quantizer(
        COMPRESSION_OPQ_NUMBER_OF_SUBVECTORS,
        COMPRESSION_OPQ_NUMBER_OF_BITS_PER_SUBVECTOR,
        opq_matrix,
        descriptor_array,
    )
    file_name, file_bytes = write_pq_quantizer(product_quantizer, WORK_DIR)
    _put_artifact(s3_client, settings.reconstructions_bucket, reconstruction_id, file_name, file_bytes)

    # Encode image descriptors
    image_codes = encode_descriptors(opq_matrix, product_quantizer, descriptors)
    file_name, file_bytes = write_features(WORK_DIR, keypoints, image_codes)
    _put_artifact(s3_client, settings.reconstructions_bucket, reconstruction_id, file_name, file_bytes)

    image_name_pairs: list[tuple[str, str]] = [(pair.image_a, pair.image_b) for pair in pairs]

    # Match features. Pairs per pass follow the keypoint cap (see batching.py): peak memory is
    # batch x cap^2, so a higher cap matches fewer pairs at once instead of asking for more memory.
    batch_size = lightglue_batch_size(options.max_keypoints_per_image(), environ.get(LIGHTGLUE_BATCH_SIZE_ENV))
    print(
        f"Matching {len(pairs)} pairs, {batch_size} per LightGlue pass "
        f"(up to {options.max_keypoints_per_image()} keypoints per image)"
    )
    publisher.set_phase(ReconstructionStatus.MATCHING_FEATURES, total=len(pairs))
    match_indices = local_feature_matcher(
        image_name_pairs,
        keypoints,
        descriptors,
        sizes,
        batch_size,
        publisher.on_progress,
    )
    if cuda.is_available():
        cuda.empty_cache()

    # Run COLMAP reconstruction
    sfm_output_path = WORK_DIR / "sfm_output"
    sfm_output_path.mkdir(parents=True, exist_ok=True)
    reconstruction = run_colmap_reconstruction(
        WORK_DIR,
        sfm_output_path,
        CAPTURE_SESSION_DIRECTORY,
        options,
        metrics,
        rigs,
        keypoints,
        pairs,
        match_indices,
        publisher,
    )

    # Verify reconstruction was successful and write to storage

    if reconstruction is None:
        print("Reconstruction failed, no model was created")
        raise RuntimeError("No model was created")

    for file_path in sfm_output_path.rglob("*"):
        if file_path.is_file():
            _put_artifact(
                s3_client,
                settings.reconstructions_bucket,
                reconstruction_id,
                f"sfm_model/{file_path.relative_to(sfm_output_path)}",
                file_path.read_bytes(),
            )

    _put_artifact(
        s3_client,
        settings.reconstructions_bucket,
        reconstruction_id,
        COLMAP_DB_FILE,
        (WORK_DIR / COLMAP_DB_FILE).read_bytes(),
    )

    publisher.finalize_timings()
    metrics.metrics.phase_timings = publisher.phase_timings
    metrics.metrics.pipeline_version = environ["RECONSTRUCTOR_SHA"]

    return metrics.metrics


def _put_artifact(s3_client: Any, bucket: str, reconstruction_id: UUID, key: str, body: bytes) -> None:
    print(f"Putting object in bucket {bucket} with key {reconstruction_id}/{key}")
    s3_client.put_object(Bucket=bucket, Key=f"{reconstruction_id}/{key}", Body=body)
