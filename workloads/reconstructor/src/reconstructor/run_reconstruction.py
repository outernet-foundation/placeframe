from __future__ import annotations

from os import environ
from pathlib import Path
from uuid import UUID

from numpy import random
from placeframe_common.boto_clients import create_s3_client
from placeframe_core.reconstruction_metrics import ReconstructionMetrics
from placeframe_core.reconstruction_options import ReconstructionOptions
from placeframe_lease_server_client import ReconstructionPhase
from pycolmap._core import set_random_seed  # noqa: PLC2701 — no public API

from .canonicalization import canonicalize_images
from .feature_extraction import extract_features
from .job_context import JobContext
from .matching import match_features
from .metrics_builder import MetricsBuilder
from .opq_training import train_opq_matrix
from .pair_generation import generate_pairs
from .prepare import prepare_capture
from .progress_publisher import ReconstructionPublisher
from .pq_training import train_product_quantizer
from .settings import get_settings
from .sfm import reconstruct
from .uploader import ArtifactUploader, compute_options_hash
from .verification import verify_geometry

WORK_DIR = Path("/tmp/reconstruction")


def run_reconstruction(
    capture_id: UUID,
    reconstruction_options: ReconstructionOptions,
    publisher: ReconstructionPublisher,
    uploader: ArtifactUploader,
) -> ReconstructionMetrics:
    settings = get_settings()
    context = JobContext(
        reconstruction_id=publisher.reconstruction_id,
        capture_session_id=capture_id,
        options=reconstruction_options,
        options_hash=compute_options_hash(reconstruction_options),
        pipeline_version=environ["RECONSTRUCTOR_SHA"],
        s3_client=create_s3_client(
            s3_endpoint_url=settings.s3_endpoint_url,
            s3_access_key=settings.s3_access_key,
            s3_secret_key=settings.s3_secret_key,
        ),
        captures_bucket=settings.captures_bucket,
        reconstructions_bucket=settings.reconstructions_bucket,
        work_dir=WORK_DIR,
        publisher=publisher,
        uploader=uploader,
    )

    prepared = prepare_capture(context)

    if reconstruction_options.deterministic_seed is not None:
        random.seed(reconstruction_options.deterministic_seed)  # noqa: NPY002 — pycolmap reads numpy's global random state; can't use default_rng()
        set_random_seed(reconstruction_options.deterministic_seed)

    publisher.set_phase(ReconstructionPhase.CANONICALIZING_IMAGES)
    canonicalize_images(context, prepared)

    publisher.set_phase(ReconstructionPhase.EXTRACTING_FEATURES)
    features = extract_features(context, prepared)
    pairs = generate_pairs(context, prepared, features)

    publisher.set_phase(ReconstructionPhase.TRAINING_OPQ_MATRIX)
    compression = train_opq_matrix(context, features)

    publisher.set_phase(ReconstructionPhase.TRAINING_PRODUCT_QUANTIZER)
    train_product_quantizer(context, features, compression)

    publisher.set_phase(ReconstructionPhase.MATCHING_FEATURES)
    matches = match_features(context, features, pairs)

    metrics_builder = MetricsBuilder()

    publisher.set_phase(ReconstructionPhase.VERIFYING_GEOMETRY)
    verified = verify_geometry(context, prepared, features, pairs, matches, metrics_builder)

    publisher.set_phase(ReconstructionPhase.RECONSTRUCTING)
    reconstruction = reconstruct(context, prepared, verified, metrics_builder)

    publisher.raise_if_lease_lost()

    uploader.drain()
    if reconstruction is None:
        print("Reconstruction failed, no model was created")

    publisher.finalize_timings()
    metrics_builder.metrics.phase_timings = publisher.phase_timings
    metrics_builder.metrics.pipeline_version = context.pipeline_version
    metrics_builder.metrics.successful = reconstruction is not None
    return metrics_builder.metrics
