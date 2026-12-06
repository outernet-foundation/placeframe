from __future__ import annotations

from os import environ
from pathlib import Path
from time import perf_counter
from uuid import UUID

from numpy import random
from placeframe_common.boto_clients import create_s3_client
from placeframe_core.reconstruction_metrics import ReconstructionMetrics
from placeframe_core.reconstruction_options import ReconstructionOptions
from placeframe_lease_server_client import ReconstructionPhase
from pycolmap._core import set_random_seed  # noqa: PLC2701

from reconstructor.colmap_database import build_colmap_database
from reconstructor.job_context import JobContext
from reconstructor.progress_publisher import (
    PublisherState,
    close_active_phase,
    declare,
    raise_if_cancelled,
    raise_if_lease_lost,
)
from reconstructor.settings import get_settings
from reconstructor.shards import (
    CANONICAL_SHARD_PREFIX,
    CANONICAL_SHARD_SIZE,
    FEATURE_SHARD_PREFIX,
    FEATURE_SHARD_SIZE,
    MATCH_SHARD_PREFIX,
    MATCH_SHARD_SIZE,
    OPQ_SHARD_PREFIX,
    PQ_SHARD_PREFIX,
    ShardOutcome,
    StageDeclaration,
    VERIFICATION_SHARD_PREFIX,
    shard_count,
)
from reconstructor.stages.canonicalize_images import canonicalize_images
from reconstructor.stages.extract_features import extract_features
from reconstructor.stages.match_features import match_features
from reconstructor.stages.train_opq import train_opq_matrix
from reconstructor.stages.generate_pairs import generate_pairs
from reconstructor.stages.prepare_capture import prepare_capture
from reconstructor.stages.train_pq import train_product_quantizer
from reconstructor.stages.reconstruct import reconstruct
from reconstructor.uploader import UploaderState, compute_options_hash, drain
from reconstructor.stages.verify_geometry import partition_verification_shards, verify_geometry

WORK_DIR = Path("/tmp/reconstruction")


def run_reconstruction(
    capture_id: UUID,
    reconstruction_options: ReconstructionOptions,
    publisher: PublisherState,
    uploader: UploaderState,
) -> ReconstructionMetrics:
    # Assemble the job context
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
        metrics=ReconstructionMetrics(),
    )

    # Prepare the capture
    prepared = prepare_capture(context)

    # Abort at the pre-work boundary when the lease is paused or the worker is stopping
    raise_if_cancelled(publisher)

    # Seed both random generators when the options carry a deterministic seed
    if reconstruction_options.deterministic_seed is not None:
        random.seed(reconstruction_options.deterministic_seed)  # noqa: NPY002
        set_random_seed(reconstruction_options.deterministic_seed)

    # Canonicalize the images under the stage's scanned outcome
    canonicalization_outcome = declare_checkpoint_stage(
        publisher,
        ReconstructionPhase.CANONICALIZING_IMAGES,
        context,
        CANONICAL_SHARD_PREFIX,
        len(prepared.image_list),
        CANONICAL_SHARD_SIZE,
    )
    canonicalize_images(context, prepared, canonicalization_outcome)

    # Extract the features and generate the pairs
    extraction_outcome = declare_checkpoint_stage(
        publisher,
        ReconstructionPhase.EXTRACTING_FEATURES,
        context,
        FEATURE_SHARD_PREFIX,
        len(prepared.image_list),
        FEATURE_SHARD_SIZE,
    )
    features = extract_features(context, prepared, extraction_outcome)
    pairs = generate_pairs(context, prepared, features)

    # Train the OPQ matrix (a single-shard stage)
    opq_outcome = declare_checkpoint_stage(
        publisher, ReconstructionPhase.TRAINING_OPQ_MATRIX, context, OPQ_SHARD_PREFIX, 1, 1
    )
    compression = train_opq_matrix(context, features, opq_outcome)

    # Train the product quantizer (a single-shard stage)
    pq_outcome = declare_checkpoint_stage(
        publisher, ReconstructionPhase.TRAINING_PRODUCT_QUANTIZER, context, PQ_SHARD_PREFIX, 1, 1
    )
    train_product_quantizer(context, features, compression, pq_outcome)

    # Match the features
    matching_outcome = declare_checkpoint_stage(
        publisher, ReconstructionPhase.MATCHING_FEATURES, context, MATCH_SHARD_PREFIX, len(pairs), MATCH_SHARD_SIZE
    )
    matches = match_features(context, features, pairs, matching_outcome)

    # Build the COLMAP database and verify the geometry over the frame-pair shard partition
    build = build_colmap_database(context, prepared, features)
    verification_shards = partition_verification_shards(pairs)
    verification_outcome = declare_checkpoint_stage(
        publisher,
        ReconstructionPhase.VERIFYING_GEOMETRY,
        context,
        VERIFICATION_SHARD_PREFIX,
        len(verification_shards),
        1,
    )
    verify_geometry(context, prepared, build, pairs, matches, verification_outcome, verification_shards)

    # Reconstruct the map (SfM is not a checkpointed stage; the declaration is a live constant)
    declare_stage(
        publisher,
        ReconstructionPhase.RECONSTRUCTING,
        StageDeclaration(done=False, total=build.image_count, initial=0),
    )
    reconstruction = reconstruct(context, prepared, build)

    # Raise the lost-lease error when a progress write was refused
    raise_if_lease_lost(publisher)

    # Drain the uploader
    drain(uploader)

    # Log the failure when no model was created
    if reconstruction is None:
        print("Reconstruction failed, no model was created")

    # Close the active phase
    close_active_phase(publisher, perf_counter())
    publisher.phase_start = None

    # Fold the phase timings, pipeline version, and success verdict into the metrics
    context.metrics.phase_timings = publisher.phase_timings
    context.metrics.pipeline_version = context.pipeline_version
    context.metrics.successful = reconstruction is not None
    return context.metrics


def declare_checkpoint_stage(
    publisher: PublisherState,
    phase: ReconstructionPhase,
    context: JobContext,
    shard_prefix: str,
    unit_count: int,
    shard_size: int,
) -> ShardOutcome:
    # Scan the stage's shard markers and declare the phase from the durable offset
    outcome = context.scan_shards(shard_prefix, shard_count(unit_count, shard_size))
    declaration = StageDeclaration(
        done=outcome.silent,
        total=unit_count,
        initial=min(outcome.first_shard * shard_size, unit_count),
    )
    declare_stage(publisher, phase, declaration)
    return outcome


def declare_stage(publisher: PublisherState, phase: ReconstructionPhase, declaration: StageDeclaration) -> None:
    # Declare the stage live from its declaration; a done declaration declares nothing
    if declaration.done:
        return
    declare(publisher, phase, declaration.total, declaration.initial)
