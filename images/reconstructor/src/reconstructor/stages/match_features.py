from __future__ import annotations

from collections.abc import Callable
from functools import partial
from io import BytesIO
from json import dumps, loads
from pathlib import Path

from neural_networks.models import load_lightglue
from numpy import array, asarray, concatenate, int64, intp, load, savez_compressed, uint32
from numpy.typing import NDArray  # noqa: TID251
from placeframe_core.lightglue import DescriptorsArrays, KeypointsArrays, MatchIndices
from placeframe_core.model_wrappers import make_local_feature_matcher_for_arrays
from torch import cuda, inference_mode

from reconstructor.stages.extract_features import Features
from reconstructor.stages.generate_pairs import Pair
from reconstructor.job_context import JobContext
from reconstructor.progress_publisher import PublisherState, on_progress, raise_if_cancelled, raise_if_lease_lost
from reconstructor.shards import (
    MATCHES_FILE,
    MATCH_SHARD_PREFIX,
    MATCH_SHARD_SIZE,
    SHARD_PAIRS_FILE,
    ShardOutcome,
    shard_count,
)
from reconstructor.uploader import put_shard

DEVICE = "cuda" if cuda.is_available() else "cpu"
LIGHTGLUE_BATCH_SIZE = 16
local_feature_matcher: Callable[
    [
        list[tuple[str, str]],
        KeypointsArrays,
        DescriptorsArrays,
        dict[str, tuple[int, int]],
        int,
        Callable[[int], None],
    ],
    MatchIndices,
]


def load_matching_models():
    global local_feature_matcher
    local_feature_matcher = make_local_feature_matcher_for_arrays(load_lightglue(DEVICE), DEVICE)


@inference_mode()
def match_features(context: JobContext, features: Features, pairs: list[Pair], outcome: ShardOutcome) -> MatchIndices:
    match_shard_count = shard_count(len(pairs), MATCH_SHARD_SIZE)

    # Rehydrate the match indices of every valid shard within the stage's shard count
    match_indices: MatchIndices = {}
    for shard_index in sorted(outcome.rehydratable_indexes):
        if shard_index >= match_shard_count:
            continue
        shard_directory = context.fetch_shard_files(MATCH_SHARD_PREFIX, shard_index, (SHARD_PAIRS_FILE, MATCHES_FILE))
        match_indices.update(read_match_shard(shard_directory))

    # Match and upload each unmarked shard, entering at the first unmarked index
    pair_progress = min(outcome.first_shard * MATCH_SHARD_SIZE, len(pairs))
    for shard_index in range(outcome.first_shard, match_shard_count):
        # Abandon the job if the lease is lost
        raise_if_lease_lost(context.publisher)

        # Match the shard's pairs with LightGlue, reporting progress per batch from the offset
        shard_pairs = pairs[shard_index * MATCH_SHARD_SIZE : (shard_index + 1) * MATCH_SHARD_SIZE]
        shard_name_pairs = [(pair.image_a, pair.image_b) for pair in shard_pairs]
        shard_indices = local_feature_matcher(
            shard_name_pairs,
            features.keypoints,
            features.descriptors,
            features.sizes,
            LIGHTGLUE_BATCH_SIZE,
            partial(on_batch, context.publisher, pair_progress),
        )
        match_indices.update(shard_indices)
        pair_progress += len(shard_pairs)

        # Collect the shard's pairs with their match indices
        pair_names: list[list[str]] = []
        pair_first: list[int] = []
        pair_second: list[int] = []
        match_offsets = [0]
        match_a_parts: list[NDArray[uint32]] = []
        match_b_parts: list[NDArray[uint32]] = []
        for pair in shard_pairs:
            indices_a, indices_b = shard_indices.get((pair.image_a, pair.image_b)) or (
                array([], dtype=intp),
                array([], dtype=intp),
            )
            pair_names.append([pair.image_a, pair.image_b])
            pair_first.append(features.image_index_by_name[pair.image_a])
            pair_second.append(features.image_index_by_name[pair.image_b])
            match_a_parts.append(indices_a.astype(uint32, copy=False))
            match_b_parts.append(indices_b.astype(uint32, copy=False))
            match_offsets.append(match_offsets[-1] + len(indices_a))

        # Serialize the shard's matches
        matches_buffer = BytesIO()
        savez_compressed(
            matches_buffer,
            pair_first=array(pair_first, dtype=int64),
            pair_second=array(pair_second, dtype=int64),
            match_a=concatenate(match_a_parts),
            match_b=concatenate(match_b_parts),
            match_offsets=array(match_offsets, dtype=int64),
        )

        # Upload the match shard
        put_shard(
            context.uploader,
            f"{MATCH_SHARD_PREFIX}/{shard_index:05d}",
            {
                SHARD_PAIRS_FILE: dumps(pair_names).encode("utf-8"),
                MATCHES_FILE: matches_buffer.getvalue(),
            },
            {"shard_index": shard_index, "shard_count": match_shard_count},
        )

    # Release the GPU memory
    if cuda.is_available():
        cuda.empty_cache()
    return match_indices


def on_batch(publisher: PublisherState, pair_offset: int, completed: int) -> None:
    # The kernel's batch callback: raise when the lease is paused or the worker is
    # stopping (aborting the kernel at the batch boundary), then report the completed
    # pairs from the shard's durable offset
    raise_if_cancelled(publisher)
    on_progress(publisher, pair_offset + completed)


def read_match_shard(shard_directory: Path) -> MatchIndices:
    # Read the shard's pair names and match arrays
    pair_names: list[list[str]] = loads((shard_directory / SHARD_PAIRS_FILE).read_text())
    match_indices: MatchIndices = {}
    with load(shard_directory / MATCHES_FILE) as data:
        match_a = asarray(data["match_a"], dtype=uint32)
        match_b = asarray(data["match_b"], dtype=uint32)
        match_offsets = asarray(data["match_offsets"], dtype=int64)

        # Map each pair name to its match indices
        for row_index, (image_a, image_b) in enumerate(pair_names):
            match_indices[(image_a, image_b)] = (
                match_a[match_offsets[row_index] : match_offsets[row_index + 1]].astype(intp),
                match_b[match_offsets[row_index] : match_offsets[row_index + 1]].astype(intp),
            )
    return match_indices
