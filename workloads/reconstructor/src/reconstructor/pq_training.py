from __future__ import annotations

from placeframe_core.h5 import write_features
from placeframe_core.opq import (
    PQ_QUANTIZER_FILE,
    encode_descriptors,
    read_pq_quantizer,
    train_pq_quantizer,
    write_pq_quantizer,
)

from .feature_extraction import Features
from .job_context import JobContext
from .opq_training import (
    COMPRESSION_OPQ_NUMBER_OF_BITS_PER_SUBVECTOR,
    COMPRESSION_OPQ_NUMBER_OF_SUBVECTORS,
    Compression,
)
from .shards import PQ_MARKER_KEY, load_stage_artifact


def train_product_quantizer(context: JobContext, features: Features, compression: Compression) -> None:
    pq_quantizer_bytes = load_stage_artifact(
        context.s3_client,
        context.reconstructions_bucket,
        context.reconstruction_id,
        PQ_MARKER_KEY,
        PQ_QUANTIZER_FILE,
        context.options_hash,
        context.pipeline_version,
    )
    if pq_quantizer_bytes is not None:
        (context.work_dir / PQ_QUANTIZER_FILE).write_bytes(pq_quantizer_bytes)
    if pq_quantizer_bytes is None:
        trained_product_quantizer = train_pq_quantizer(
            COMPRESSION_OPQ_NUMBER_OF_SUBVECTORS,
            COMPRESSION_OPQ_NUMBER_OF_BITS_PER_SUBVECTOR,
            compression.opq_matrix,
            compression.descriptor_array,
        )
        file_name, file_bytes = write_pq_quantizer(trained_product_quantizer, context.work_dir)
        context.uploader.put_artifact(file_name, file_bytes)
        context.uploader.put_stage_marker(PQ_MARKER_KEY, {file_name: file_bytes})
    product_quantizer = read_pq_quantizer(context.work_dir)

    image_codes = encode_descriptors(compression.opq_matrix, product_quantizer, features.descriptors)
    file_name, file_bytes = write_features(context.work_dir, features.keypoints, image_codes)
    context.uploader.put_artifact(file_name, file_bytes)
