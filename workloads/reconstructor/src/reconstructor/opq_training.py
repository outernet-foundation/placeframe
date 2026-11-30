from __future__ import annotations

from dataclasses import dataclass

from numpy import ascontiguousarray, float32, vstack
from numpy.typing import NDArray  # noqa: TID251 — tracked in PLE-233
from placeframe_core.opq import (
    OPQMatrix,
    OPQ_MATRIX_FILE,
    read_opq_matrix,
    train_opq_matrix as train_core_opq_matrix,
    write_opq_matrix,
)

from .feature_extraction import Features
from .job_context import JobContext
from .shards import OPQ_MARKER_KEY, load_stage_artifact

COMPRESSION_OPQ_NUMBER_OF_SUBVECTORS = 16
COMPRESSION_OPQ_NUMBER_OF_BITS_PER_SUBVECTOR = 8
COMPRESSION_OPQ_NUMBER_OF_TRAINING_ITERATIONS = 20


@dataclass(frozen=True)
class Compression:
    descriptor_array: NDArray[float32]
    opq_matrix: OPQMatrix


def train_opq_matrix(context: JobContext, features: Features) -> Compression:
    # Combine all descriptors into a single array for training OPQ and PQ
    descriptor_array = ascontiguousarray(
        vstack([descriptor for descriptor in features.descriptors.values()]), dtype=float32
    )

    opq_matrix_bytes = load_stage_artifact(
        context.s3_client,
        context.reconstructions_bucket,
        context.reconstruction_id,
        OPQ_MARKER_KEY,
        OPQ_MATRIX_FILE,
        context.options_hash,
        context.pipeline_version,
    )
    if opq_matrix_bytes is not None:
        (context.work_dir / OPQ_MATRIX_FILE).write_bytes(opq_matrix_bytes)
    if opq_matrix_bytes is None:
        trained_opq_matrix = train_core_opq_matrix(
            COMPRESSION_OPQ_NUMBER_OF_SUBVECTORS,
            COMPRESSION_OPQ_NUMBER_OF_TRAINING_ITERATIONS,
            descriptor_array,
        )
        file_name, file_bytes = write_opq_matrix(trained_opq_matrix, context.work_dir)
        context.uploader.put_artifact(file_name, file_bytes)
        context.uploader.put_stage_marker(OPQ_MARKER_KEY, {file_name: file_bytes})
    opq_matrix = read_opq_matrix(context.work_dir)

    return Compression(descriptor_array=descriptor_array, opq_matrix=opq_matrix)
