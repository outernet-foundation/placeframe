from __future__ import annotations

from .feature_extraction import Features
from .job_context import JobContext
from .pairs import Pair, generate_image_pairs, write_pairs, write_pairs_with_source
from .prepare import PreparedCapture


def generate_pairs(context: JobContext, prepared: PreparedCapture, features: Features) -> list[Pair]:
    pairs = generate_image_pairs(
        prepared.rigs,
        features.global_descriptors,
        prepared.options.sequential_window_m(),
        prepared.options.retrieval_neighbors(),
        prepared.options.retrieval_min_score(),
    )
    file_name, file_bytes = write_pairs(pairs, context.work_dir)
    context.uploader.put_artifact(file_name, file_bytes)
    file_name, file_bytes = write_pairs_with_source(pairs, context.work_dir)
    context.uploader.put_artifact(file_name, file_bytes)
    return pairs
