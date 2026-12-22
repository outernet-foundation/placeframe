from __future__ import annotations

from dataclasses import dataclass

from numpy import ascontiguousarray, float32, vstack
from numpy.typing import NDArray  # noqa: TID251
from placeframe_core.opq import (
    OPQMatrix,
    OPQ_MATRIX_FILE,
    read_opq_matrix,
    train_opq_matrix as train_core_opq_matrix,
    write_opq_matrix,
)

from reconstructor.job_context import JobContext
from reconstructor.shards import OPQ_SHARD_PREFIX, ShardOutcome
from reconstructor.uploader import put_artifact, put_shard
from reconstructor.stages.extract_features import Features

COMPRESSION_OPQ_NUMBER_OF_SUBVECTORS = 16
COMPRESSION_OPQ_NUMBER_OF_BITS_PER_SUBVECTOR = 8
COMPRESSION_OPQ_NUMBER_OF_TRAINING_ITERATIONS = 20


@dataclass(frozen=True)
class Compression:
    descriptor_array: NDArray[float32]
    opq_matrix: OPQMatrix


def train_opq_matrix(context: JobContext, features: Features, outcome: ShardOutcome) -> Compression:
    # Stack every image's descriptors into one contiguous array
    descriptor_array = ascontiguousarray(
        vstack([descriptor for descriptor in features.descriptors.values()]), dtype=float32
    )

    # Restore the previously trained OPQ matrix when the training shard is valid
    if 0 in outcome.rehydratable_indexes:
        shard_directory = context.fetch_shard_files(OPQ_SHARD_PREFIX, 0, (OPQ_MATRIX_FILE,))
        return Compression(descriptor_array=descriptor_array, opq_matrix=read_opq_matrix(shard_directory))

    # Train the OPQ matrix and upload it as the resume shard beside the final artifact
    trained_opq_matrix = train_core_opq_matrix(
        COMPRESSION_OPQ_NUMBER_OF_SUBVECTORS,
        COMPRESSION_OPQ_NUMBER_OF_TRAINING_ITERATIONS,
        descriptor_array,
    )
    shard_directory = context.work_dir / OPQ_SHARD_PREFIX / f"{0:05d}"
    shard_directory.mkdir(parents=True, exist_ok=True)
    file_name, file_bytes = write_opq_matrix(trained_opq_matrix, shard_directory)
    put_artifact(context.uploader, file_name, file_bytes)
    put_shard(
        context.uploader,
        f"{OPQ_SHARD_PREFIX}/{0:05d}",
        {file_name: file_bytes},
        {"shard_index": 0, "shard_count": 1},
    )
    return Compression(descriptor_array=descriptor_array, opq_matrix=read_opq_matrix(shard_directory))
