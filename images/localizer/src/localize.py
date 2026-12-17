from __future__ import annotations

import logging
from collections.abc import Callable
from os import environ
from time import perf_counter
from typing import Any, NamedTuple, cast

from placeframe_core.axis_convention import AxisConvention, change_basis_unity_from_opencv_pose
from placeframe_core.camera_config import CameraConfig
from placeframe_core.image_preprocess import canonical_colmap_camera, canonicalize_image
from placeframe_core.lightglue import Descriptors, Keypoints, MatchIndices
from placeframe_core.localization_metrics import (
    CalibrationEstimate,
    RANSAC_THRESHOLD_DEFAULT,
    RETRIEVAL_TOP_K_DEFAULT,
    LocalizationMetrics,
)
from placeframe_core.model_wrappers import (
    LocalFeatureOutput,
    make_global_descriptor_extractor,
    make_local_feature_extractor,
    make_local_feature_matcher_for_tensors,
)
from placeframe_core.opq import decode_descriptors
from placeframe_core.model_wrappers import RetrievalDim
from placeframe_core.tensor_types import TT
from placeframe_core.transform import Float3, Float4, Transform
from numpy import asarray, float32, vstack
from pycolmap import AbsolutePoseEstimationOptions, RANSACOptions
from pycolmap import Camera as ColmapCamera
from pycolmap._core import Rigid3d, estimate_and_refine_absolute_pose, set_random_seed  # type: ignore  # noqa: PLC2701 — no public API
from scipy.spatial.transform import Rotation
from torch import Tensor, cuda, inference_mode, manual_seed, topk  # type: ignore

from .build_metrics import build_localization_metrics
from placeframe_core.calibration import CalibrationArtifact
from .map import Map
from .state import TrackedState, seed_state
from .torch_ops import from_numpy, to

DEVICE = "cuda" if cuda.is_available() else "cpu"

logger = logging.getLogger(__name__)

LOCALIZER_RANDOM_SEED = 0

global_descriptor_extractor: Callable[[Tensor], TT[RetrievalDim]]
local_feature_extractor: Callable[[Tensor], LocalFeatureOutput]
local_feature_matcher: Callable[
    [list[tuple[str, str]], Keypoints, Descriptors, dict[str, tuple[int, int]], int, Callable[[int], None]],
    MatchIndices,
]


class MatchData(NamedTuple):
    keypoints: Keypoints
    match_indices: MatchIndices
    matched_image_ids: list[int]
    num_matches: int
    timings: dict[str, float]
    started_at: float


def load_models():
    if environ.get("CODEGEN"):
        return

    from neural_networks.models import load_aliked, load_DIR, load_lightglue

    logger.info("Using device: %s", DEVICE)

    global global_descriptor_extractor, local_feature_extractor, local_feature_matcher
    global_descriptor_extractor = make_global_descriptor_extractor(load_DIR(DEVICE))
    local_feature_extractor = make_local_feature_extractor(load_aliked(device=DEVICE))
    local_feature_matcher = make_local_feature_matcher_for_tensors(load_lightglue(DEVICE), DEVICE)


@inference_mode()
def localize_image_against_reconstruction(
    map: Map,
    camera: CameraConfig,
    axis_convention: AxisConvention,
    image_buffer: bytes,
    retrieval_top_k: int | None,
    ransac_threshold: float | None,
    pipeline_version: str,
    calibration: CalibrationArtifact,
) -> tuple[Transform | None, LocalizationMetrics | None]:
    match_data = _match_stages(map, camera, image_buffer, retrieval_top_k)
    return _pose_from_matches(map, camera, axis_convention, match_data, ransac_threshold, pipeline_version, calibration)


@inference_mode()
def localize_frame(
    map: Map,
    camera_config: CameraConfig,
    axis_convention: AxisConvention,
    image_bytes: bytes,
    vio_pose: Transform | None,
    bundle: TrackedState | None,
    pipeline_version: str,
    calibration: CalibrationArtifact,
) -> tuple[Transform | None, LocalizationMetrics | None, TrackedState, CalibrationEstimate | None]:
    match_data = _match_stages(map, camera_config, image_bytes, retrieval_top_k=None)
    winner, metrics = _pose_from_matches(
        map,
        camera_config,
        axis_convention,
        match_data,
        ransac_threshold=None,
        pipeline_version=pipeline_version,
        calibration=calibration,
    )
    return winner, metrics, seed_state(map.reconstruction_id), None


def _match_stages(
    map: Map,
    camera: CameraConfig,
    image_buffer: bytes,
    retrieval_top_k: int | None,
) -> MatchData:
    set_random_seed(LOCALIZER_RANDOM_SEED)
    manual_seed(LOCALIZER_RANDOM_SEED)

    timings: dict[str, float] = {}

    def _gpu_sync() -> None:
        if DEVICE == "cuda":
            cuda.synchronize()

    t0 = perf_counter()

    # Extract features from query image
    image = canonicalize_image(image_buffer, camera.orientation)
    timings["canonicalize"] = perf_counter() - t0

    t = perf_counter()
    rgb_tensor = from_numpy(asarray(image, dtype=float32)).permute(2, 0, 1).div(255.0)
    query_keypoints_tensor, query_descriptors_tensor = local_feature_extractor(
        rgb_tensor.unsqueeze(0).to(device=DEVICE)
    )
    _gpu_sync()
    timings["aliked"] = perf_counter() - t

    t = perf_counter()
    query_descriptor: TT[RetrievalDim] = global_descriptor_extractor(rgb_tensor.unsqueeze(0).to(device=DEVICE))
    _gpu_sync()
    timings["dir"] = perf_counter() - t

    t = perf_counter()
    database_descriptors = to(from_numpy(map.descriptors), DEVICE)
    per_image_similarity = database_descriptors @ query_descriptor
    top_k = retrieval_top_k if retrieval_top_k is not None else RETRIEVAL_TOP_K_DEFAULT
    top_k_image_indices: list[int] = topk(per_image_similarity, top_k).indices.cpu().tolist()  # type: ignore
    matched_image_ids = [map.ordered_image_ids[i] for i in top_k_image_indices]
    timings["retrieval"] = perf_counter() - t

    t = perf_counter()
    # Decode descriptors of matched database images
    descriptors = decode_descriptors(
        map.opq_matrix, map.product_quantizer, {image_id: map.pq_codes[image_id] for image_id in matched_image_ids}
    )

    # Prepare database image data for matching
    keypoints = Keypoints({
        str(image_id): from_numpy(map.keypoints[image_id]).to(DEVICE) for image_id in matched_image_ids
    })
    descriptors = Descriptors({
        str(image_id): from_numpy(descriptors[image_id]).to(DEVICE) for image_id in matched_image_ids
    })
    sizes = {str(image_id): map.image_sizes[str(image_id)] for image_id in matched_image_ids}

    # Prepare query image data for matching
    keypoints["query"] = query_keypoints_tensor.to(DEVICE)
    descriptors["query"] = query_descriptors_tensor.to(DEVICE)
    sizes["query"] = (image.height, image.width)
    _gpu_sync()
    timings["matching_setup"] = perf_counter() - t

    t = perf_counter()
    # Match features between query and database images — a no-op batch callback: the
    # single batch holds every pair, so there is no per-batch progress to report and no
    # cancellation channel to poll
    pairs = [(str(image_id), "query") for image_id in matched_image_ids]

    match_indices = local_feature_matcher(pairs, keypoints, descriptors, sizes, len(pairs), lambda _: None)
    _gpu_sync()
    timings["matching"] = perf_counter() - t

    # Count raw LightGlue matches before 3D filtering
    num_matches = sum(match_indices[key][0].shape[0] for key in match_indices)

    return MatchData(
        keypoints=keypoints,
        match_indices=match_indices,
        matched_image_ids=matched_image_ids,
        num_matches=num_matches,
        timings=timings,
        started_at=t0,
    )


def _pose_from_matches(
    map: Map,
    camera: CameraConfig,
    axis_convention: AxisConvention,
    match_data: MatchData,
    ransac_threshold: float | None,
    pipeline_version: str,
    calibration: CalibrationArtifact,
) -> tuple[Transform | None, LocalizationMetrics | None]:
    keypoints = match_data.keypoints

    # Collect 2D-3D correspondences
    query_keypoint_indices: list[int] = []
    point3d_indices: list[int] = []
    for image_id in match_data.matched_image_ids:
        for database_image_keypoint_index, query_image_keypoint_index in zip(
            *match_data.match_indices[(str(image_id), "query")]
        ):
            point2D = map.images[image_id].points2D[int(database_image_keypoint_index)]  # noqa: N806 — pycolmap CV notation

            if not point2D.has_point3D():
                continue

            query_keypoint_indices.append(int(query_image_keypoint_index))
            point3d_indices.append(int(point2D.point3D_id))

    # Verify we have enough correspondences
    if not query_keypoint_indices:
        logger.info("no matching keypoints found")
        return None, None

    # Create COLMAP camera model
    width, height, model, params = canonical_colmap_camera(camera)
    pycolmap_camera = ColmapCamera(width=width, height=height, model=model, params=params)

    # Set estimation options
    ransac_options = RANSACOptions()
    ransac_options.max_error = ransac_threshold if ransac_threshold is not None else RANSAC_THRESHOLD_DEFAULT
    estimation_options = AbsolutePoseEstimationOptions()
    estimation_options.ransac = ransac_options

    # Estimate pose
    t = perf_counter()
    points2D = keypoints["query"][query_keypoint_indices].cpu().numpy()  # noqa: N806 — pycolmap CV notation
    points3D = vstack([map.points3D[i].xyz for i in point3d_indices])  # noqa: N806 — pycolmap CV notation
    pnp_result = cast(
        dict[str, Any] | None,
        estimate_and_refine_absolute_pose(
            points2D, points3D, pycolmap_camera, estimation_options, return_covariance=True
        ),
    )
    timings = match_data.timings
    timings["pnp"] = perf_counter() - t

    # Check if pose estimation was successful
    if pnp_result is None:
        logger.info("pose estimation failed")
        return None, None

    # Change basis if needed
    cam_from_world = cast(Rigid3d, pnp_result["cam_from_world"])
    translation = cam_from_world.translation
    rotation = cam_from_world.rotation.matrix()
    if axis_convention == AxisConvention.UNITY:
        translation, rotation = change_basis_unity_from_opencv_pose(translation, rotation)
    rotation = Rotation.from_matrix(rotation).as_quat()

    # Build final transform
    transform = Transform(
        translation=Float3(x=translation[0], y=translation[1], z=translation[2]),
        rotation=Float4(x=rotation[0], y=rotation[1], z=rotation[2], w=rotation[3]),
    )

    # Build metrics
    metrics = build_localization_metrics(
        pnp_result,
        points2D,
        points3D,
        pycolmap_camera,
        match_data.num_matches,
        width,
        height,
        pipeline_version,
        calibration,
        map,
    )

    timings["total"] = perf_counter() - match_data.started_at
    logger.info("localize timings(ms): %s", " ".join(f"{k}={v * 1000:.0f}" for k, v in timings.items()))

    # Success
    logger.info("localization transform: %s", transform.model_dump_json(indent=2))
    logger.info("localization metrics: %s", metrics.model_dump_json(indent=2))
    return transform, metrics
