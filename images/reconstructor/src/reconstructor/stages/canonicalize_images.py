from __future__ import annotations

from io import BytesIO

from placeframe_core.image_preprocess import canonicalize_image

from reconstructor.job_context import JobContext
from reconstructor.progress_publisher import on_progress, raise_if_cancelled, raise_if_lease_lost
from reconstructor.shards import (
    CANONICAL_SHARD_PREFIX,
    CANONICAL_SHARD_SIZE,
    ShardMarker,
    ShardOutcome,
    get_object_bytes,
    shard_count,
)
from reconstructor.uploader import MARKER_FILE_NAME, put_shard
from reconstructor.stages.prepare_capture import PreparedCapture


def canonicalize_images(context: JobContext, prepared: PreparedCapture, outcome: ShardOutcome) -> None:
    # Rehydrate each rehydratable shard's images to disk
    for shard_index in sorted(outcome.rehydratable_indexes):
        shard_prefix = f"{context.reconstruction_id}/{CANONICAL_SHARD_PREFIX}/{shard_index:05d}"
        marker = ShardMarker.model_validate_json(
            get_object_bytes(context.s3_client, context.reconstructions_bucket, f"{shard_prefix}/{MARKER_FILE_NAME}")
        )
        for image_name in marker.files:
            canonical_body = get_object_bytes(
                context.s3_client, context.reconstructions_bucket, f"{shard_prefix}/{image_name}"
            )
            (prepared.capture_session_directory / image_name).write_bytes(canonical_body)

    # Enter the compute loop at the first unmarked shard
    canonical_shard_count = shard_count(len(prepared.image_list), CANONICAL_SHARD_SIZE)
    image_progress = min(outcome.first_shard * CANONICAL_SHARD_SIZE, len(prepared.image_list))

    # Re-assert the lease before each unmarked shard
    for shard_index in range(outcome.first_shard, canonical_shard_count):
        raise_if_lease_lost(context.publisher)

        # Canonicalize the shard's images in place and emit progress per image
        shard_image_list = prepared.image_list[
            shard_index * CANONICAL_SHARD_SIZE : (shard_index + 1) * CANONICAL_SHARD_SIZE
        ]
        shard_files: dict[str, bytes] = {}
        for image_name, camera_config in shard_image_list:
            # Abort within one image when the lease is paused or the worker is stopping
            raise_if_cancelled(context.publisher)
            image_progress += 1
            on_progress(context.publisher, image_progress)
            image_path = prepared.capture_session_directory / image_name
            canonical_image = canonicalize_image(image_path.read_bytes(), camera_config.orientation)
            canonical_buffer = BytesIO()
            canonical_image.save(canonical_buffer, format="JPEG")
            canonical_body = canonical_buffer.getvalue()
            image_path.write_bytes(canonical_body)
            shard_files[image_name] = canonical_body

        # Upload the finished shard
        put_shard(
            context.uploader,
            f"{CANONICAL_SHARD_PREFIX}/{shard_index:05d}",
            shard_files,
            {"shard_index": shard_index, "shard_count": canonical_shard_count},
        )
