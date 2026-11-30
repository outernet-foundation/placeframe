from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from json import dumps
from pathlib import Path

from numpy import asarray, float32
from numpy.typing import NDArray  # noqa: TID251
from placeframe_core.camera_config import PinholeCameraConfig
from placeframe_core.h5 import (
    DESCRIPTORS_FILE,
    GLOBAL_DESCRIPTORS_FILE,
    KEYPOINTS_FILE,
    read_descriptors,
    read_global_descriptors,
    read_keypoints,
    write_descriptors,
    write_global_descriptors,
    write_keypoints,
)
from placeframe_core.image_preprocess import canonicalize_image
from placeframe_core.lightglue import DescriptorsArrays, KeypointsArrays
from placeframe_core.model_wrappers import (
    LocalFeatureOutput,
    RetrievalDim,
    make_global_descriptor_extractor,
    make_local_feature_extractor,
)
from placeframe_core.tensor_types import TT
from neural_networks.models import AlikedModel, load_DIR, load_aliked
from pydantic import TypeAdapter
from torch import Tensor, cuda, from_numpy, inference_mode  # pyright: ignore[reportUnknownVariableType]

from reconstructor.job_context import JobContext
from reconstructor.progress_publisher import on_progress, raise_if_lease_lost
from reconstructor.shards import (
    FEATURE_SHARD_PREFIX,
    FEATURE_SHARD_SIZE,
    SHARD_SIZES_FILE,
    ShardOutcome,
    shard_count,
)
from reconstructor.uploader import put_artifact, put_shard
from reconstructor.stages.prepare_capture import PreparedCapture

DEVICE = "cuda" if cuda.is_available() else "cpu"
SIZES_ADAPTER = TypeAdapter(dict[str, tuple[int, int]])
global_descriptor_extractor: Callable[[Tensor], TT[RetrievalDim]]
local_feature_extractor: Callable[[Tensor], LocalFeatureOutput]
_aliked_model: AlikedModel


@dataclass(frozen=True)
class Features:
    image_index_by_name: dict[str, int]
    keypoints: KeypointsArrays
    descriptors: DescriptorsArrays
    global_descriptors: dict[str, NDArray[float32]]
    sizes: dict[str, tuple[int, int]]


def load_extraction_models():
    print(f"Using device: {DEVICE}")
    global _aliked_model, global_descriptor_extractor, local_feature_extractor
    _aliked_model = load_aliked(device=DEVICE)
    global_descriptor_extractor = make_global_descriptor_extractor(load_DIR(DEVICE))
    local_feature_extractor = make_local_feature_extractor(_aliked_model)


@inference_mode()
def extract_features(context: JobContext, prepared: PreparedCapture, outcome: ShardOutcome) -> Features:
    # Apply the job's keypoint limit to the local feature model
    _aliked_model.dkd.n_limit = prepared.options.max_keypoints_per_image()

    # Restore the features of the images in every rehydratable shard
    global_descriptors: dict[str, NDArray[float32]] = {}  # noqa: TID251
    keypoints = KeypointsArrays({})
    descriptors = DescriptorsArrays({})
    sizes: dict[str, tuple[int, int]] = {}
    for shard_index in sorted(outcome.rehydratable_indexes):
        shard_directory = context.fetch_shard_files(
            FEATURE_SHARD_PREFIX,
            shard_index,
            (KEYPOINTS_FILE, DESCRIPTORS_FILE, GLOBAL_DESCRIPTORS_FILE, SHARD_SIZES_FILE),
        )
        shard_sizes = SIZES_ADAPTER.validate_json((shard_directory / SHARD_SIZES_FILE).read_bytes())
        shard_image_names = shard_sizes.keys()
        keypoints.update(read_keypoints(shard_directory, shard_image_names))
        descriptors.update(read_descriptors(shard_directory, shard_image_names))
        global_descriptors.update(read_global_descriptors(shard_directory, shard_image_names))
        sizes.update(shard_sizes)

    # Enter the extraction loop at the first unmarked shard
    feature_shard_count = shard_count(len(prepared.image_list), FEATURE_SHARD_SIZE)
    image_progress = min(outcome.first_shard * FEATURE_SHARD_SIZE, len(prepared.image_list))

    # Extract and upload each unmarked feature shard
    for shard_index in range(feature_shard_count):
        # Abandon the job when the lease is lost
        raise_if_lease_lost(context.publisher)
        raise_if_lease_lost(context.publisher)

        # Report progress and extract the local and global features and size of every image in the shard
        shard_image_list = prepared.image_list[
            shard_index * FEATURE_SHARD_SIZE : (shard_index + 1) * FEATURE_SHARD_SIZE
        ]
        # Refresh only the canonical images on disk because shards before the first unmarked one are already uploaded
        if shard_index < outcome.first_shard:
            for image_name, camera_config in shard_image_list:
                _write_canonical_image(image_name, camera_config, prepared.capture_session_directory)
            continue

        shard_keypoints: dict[str, NDArray[float32]] = {}
        shard_descriptors: dict[str, NDArray[float32]] = {}
        shard_global_descriptors: dict[str, NDArray[float32]] = {}
        shard_sizes: dict[str, tuple[int, int]] = {}
        for image_name, camera_config in shard_image_list:
            image_progress += 1
            on_progress(context.publisher, image_progress)

            image = _write_canonical_image(image_name, camera_config, prepared.capture_session_directory)
            rgb_tensor = from_numpy(asarray(image, dtype=float32)).permute(2, 0, 1).div(255.0)
            image_descriptor = global_descriptor_extractor(rgb_tensor.unsqueeze(0).to(device=DEVICE))
            image_keypoints, image_descriptors = local_feature_extractor(rgb_tensor.unsqueeze(0).to(device=DEVICE))
            shard_global_descriptors[image_name] = image_descriptor.cpu().numpy().astype(float32, copy=False)
            shard_keypoints[image_name] = image_keypoints.cpu().numpy().astype(float32, copy=False)
            shard_descriptors[image_name] = image_descriptors.cpu().numpy().astype(float32, copy=False)
            shard_sizes[image_name] = (image.height, image.width)

        # Merge the shard's features into the capture's features
        keypoints.update(shard_keypoints)
        descriptors.update(shard_descriptors)
        global_descriptors.update(shard_global_descriptors)
        sizes.update(shard_sizes)

        # Upload the shard's feature files
        shard_directory = context.work_dir / FEATURE_SHARD_PREFIX / f"{shard_index:05d}"
        shard_directory.mkdir(parents=True, exist_ok=True)
        shard_files: dict[str, bytes] = {}
        for write_shard_files, shard_subset in (
            (write_keypoints, shard_keypoints),
            (write_descriptors, shard_descriptors),
            (write_global_descriptors, shard_global_descriptors),
        ):
            shard_file_name, shard_file_bytes = write_shard_files(shard_directory, shard_subset)
            shard_files[shard_file_name] = shard_file_bytes
        shard_files[SHARD_SIZES_FILE] = dumps(
            {image_name: [height, width] for image_name, (height, width) in shard_sizes.items()}, sort_keys=True
        ).encode("utf-8")
        put_shard(
            context.uploader,
            f"{FEATURE_SHARD_PREFIX}/{shard_index:05d}",
            shard_files,
            {"shard_index": shard_index, "shard_count": feature_shard_count},
        )

    # Upload the consolidated global descriptors
    file_name, file_bytes = write_global_descriptors(context.work_dir, global_descriptors)
    put_artifact(context.uploader, file_name, file_bytes)

    # Index the images by name and return the features
    image_index_by_name = {
        image_name: image_index for image_index, (image_name, _camera_config) in enumerate(prepared.image_list)
    }
    return Features(
        image_index_by_name=image_index_by_name,
        keypoints=keypoints,
        descriptors=descriptors,
        global_descriptors=global_descriptors,
        sizes=sizes,
    )


def _write_canonical_image(image_name: str, camera_config: PinholeCameraConfig, capture_session_directory: Path):
    image_path = capture_session_directory / image_name
    image = canonicalize_image(image_path.read_bytes(), camera_config.orientation)

    # Write the processed image back to disk because incremental_mapping samples it for point cloud colorization
    image.save(image_path)
    return image
