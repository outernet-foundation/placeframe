from __future__ import annotations

from collections.abc import Callable
from io import BytesIO
from json import dumps, loads
from pathlib import Path

from neural_networks.models import load_lightglue
from numpy import array, asarray, concatenate, int64, intp, load, savez_compressed, uint32
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from placeframe_core.lightglue import DescriptorsArrays, KeypointsArrays, MatchIndices
from placeframe_core.model_wrappers import make_local_feature_matcher_for_arrays
from torch import cuda, inference_mode

from .feature_extraction import Features
from .job_context import JobContext
from .pairs import Pair
from .shards import (
    MATCHES_FILE,
    MATCH_SHARD_PREFIX,
    MATCH_SHARD_SIZE,
    SHARD_PAIRS_FILE,
    fetch_valid_shard_indexes,
    first_unmarked_index,
    get_object_bytes,
    shard_count,
)

DEVICE = "cuda" if cuda.is_available() else "cpu"

LIGHTGLUE_BATCH_SIZE = 16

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


def load_matching_models():
    global local_feature_matcher
    local_feature_matcher = make_local_feature_matcher_for_arrays(load_lightglue(DEVICE), DEVICE)


@inference_mode()
def match_features(context: JobContext, features: Features, pairs: list[Pair]) -> MatchIndices:
    context.publisher.set_total(len(pairs))

    # Rebuild state from shard markers that match this lease, so every shard loop starts at the first unmarked shard
    valid_match_indexes = fetch_valid_shard_indexes(
        context.s3_client,
        context.reconstructions_bucket,
        context.reconstruction_id,
        MATCH_SHARD_PREFIX,
        context.options_hash,
        context.pipeline_version,
    )
    match_shard_count = shard_count(len(pairs), MATCH_SHARD_SIZE)
    first_match_shard = first_unmarked_index(match_shard_count, valid_match_indexes)

    # If every match shard is already marked
    if first_match_shard == match_shard_count:
        # Rebuild the matcher's output from the stored shards instead of running it
        match_indices: MatchIndices = {}
        for shard_index in range(match_shard_count):
            shard_prefix = f"{context.reconstruction_id}/{MATCH_SHARD_PREFIX}/{shard_index:05d}"
            shard_directory = context.work_dir / MATCH_SHARD_PREFIX / f"{shard_index:05d}"
            shard_directory.mkdir(parents=True, exist_ok=True)
            for shard_file_name in (SHARD_PAIRS_FILE, MATCHES_FILE):
                shard_file_body = get_object_bytes(
                    context.s3_client, context.reconstructions_bucket, f"{shard_prefix}/{shard_file_name}"
                )
                (shard_directory / shard_file_name).write_bytes(shard_file_body)
            match_indices.update(read_match_shard(shard_directory))
        # Emit complete progress because the matcher was skipped
        context.publisher.on_progress(len(pairs))
        return match_indices

    image_name_pairs: list[tuple[str, str]] = [(pair.image_a, pair.image_b) for pair in pairs]
    match_indices = local_feature_matcher(
        image_name_pairs,
        features.keypoints,
        features.descriptors,
        features.sizes,
        LIGHTGLUE_BATCH_SIZE,
        context.publisher.on_progress,
    )
    if cuda.is_available():
        cuda.empty_cache()

    # Shard only the upload of the matcher's outputs, because the array matcher runs whole under one descriptor transfer
    for shard_index in range(first_match_shard, match_shard_count):
        context.publisher.raise_if_lease_lost()
        shard_pairs = pairs[shard_index * MATCH_SHARD_SIZE : (shard_index + 1) * MATCH_SHARD_SIZE]
        pair_names: list[list[str]] = []
        pair_first: list[int] = []
        pair_second: list[int] = []
        match_offsets = [0]
        match_a_parts: list[NDArray[uint32]] = []
        match_b_parts: list[NDArray[uint32]] = []
        for pair in shard_pairs:
            indices_a, indices_b = match_indices.get((pair.image_a, pair.image_b)) or (
                array([], dtype=intp),
                array([], dtype=intp),
            )
            pair_names.append([pair.image_a, pair.image_b])
            pair_first.append(features.image_index_by_name[pair.image_a])
            pair_second.append(features.image_index_by_name[pair.image_b])
            match_a_parts.append(indices_a.astype(uint32, copy=False))
            match_b_parts.append(indices_b.astype(uint32, copy=False))
            match_offsets.append(match_offsets[-1] + len(indices_a))

        matches_buffer = BytesIO()
        savez_compressed(
            matches_buffer,
            pair_first=array(pair_first, dtype=int64),
            pair_second=array(pair_second, dtype=int64),
            match_a=concatenate(match_a_parts),
            match_b=concatenate(match_b_parts),
            match_offsets=array(match_offsets, dtype=int64),
        )
        context.uploader.put_shard(
            f"{MATCH_SHARD_PREFIX}/{shard_index:05d}",
            {
                SHARD_PAIRS_FILE: dumps(pair_names).encode("utf-8"),
                MATCHES_FILE: matches_buffer.getvalue(),
            },
            {"shard_index": shard_index, "shard_count": match_shard_count},
        )

    return match_indices


def read_match_shard(shard_directory: Path) -> MatchIndices:
    pair_names: list[list[str]] = loads((shard_directory / SHARD_PAIRS_FILE).read_text())
    match_indices: MatchIndices = {}
    with load(shard_directory / MATCHES_FILE) as data:
        match_a = asarray(data["match_a"], dtype=uint32)
        match_b = asarray(data["match_b"], dtype=uint32)
        match_offsets = asarray(data["match_offsets"], dtype=int64)
        for row_index, (image_a, image_b) in enumerate(pair_names):
            match_indices[(image_a, image_b)] = (
                match_a[match_offsets[row_index] : match_offsets[row_index + 1]].astype(intp),
                match_b[match_offsets[row_index] : match_offsets[row_index + 1]].astype(intp),
            )
    return match_indices
