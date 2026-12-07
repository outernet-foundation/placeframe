from __future__ import annotations

from placeframe_core.h5 import write_features
from placeframe_core.opq import (
    PQ_QUANTIZER_FILE,
    encode_descriptors,
    read_pq_quantizer,
    train_pq_quantizer,
    write_pq_quantizer,
)
from reconstructor.job_context import JobContext
from reconstructor.shards import PQ_SHARD_PREFIX, ShardOutcome
from reconstructor.uploader import put_artifact, put_shard
from reconstructor.stages.extract_features import Features
from reconstructor.stages.train_opq import (
    COMPRESSION_OPQ_NUMBER_OF_BITS_PER_SUBVECTOR,
    COMPRESSION_OPQ_NUMBER_OF_SUBVECTORS,
    Compression,
)


def train_product_quantizer(
    context: JobContext,
    features: Features,
    compression: Compression,
    outcome: ShardOutcome,
) -> None:
    # Reuse the trained quantizer when its training shard is valid
    if 0 in outcome.rehydratable_indexes:
        shard_directory = context.fetch_shard_files(PQ_SHARD_PREFIX, 0, (PQ_QUANTIZER_FILE,))
        product_quantizer = read_pq_quantizer(shard_directory)
    else:
        # Train the quantizer over the rotated descriptors and upload it as the resume shard
        trained_product_quantizer = train_pq_quantizer(
            COMPRESSION_OPQ_NUMBER_OF_SUBVECTORS,
            COMPRESSION_OPQ_NUMBER_OF_BITS_PER_SUBVECTOR,
            compression.opq_matrix,
            compression.descriptor_array,
        )
        shard_directory = context.work_dir / PQ_SHARD_PREFIX / f"{0:05d}"
        shard_directory.mkdir(parents=True, exist_ok=True)
        file_name, file_bytes = write_pq_quantizer(trained_product_quantizer, shard_directory)
        put_artifact(context.uploader, file_name, file_bytes)
        put_shard(
            context.uploader,
            f"{PQ_SHARD_PREFIX}/{0:05d}",
            {file_name: file_bytes},
            {"shard_index": 0, "shard_count": 1},
        )
        product_quantizer = read_pq_quantizer(shard_directory)

    # Encode the descriptors into PQ codes and upload the coded features
    image_codes = encode_descriptors(compression.opq_matrix, product_quantizer, features.descriptors)
    file_name, file_bytes = write_features(context.work_dir, features.keypoints, image_codes)
    put_artifact(context.uploader, file_name, file_bytes)
