from __future__ import annotations

from io import BytesIO

from placeframe_core.image_preprocess import canonicalize_image

from .job_context import JobContext
from .prepare import PreparedCapture
from .shards import (
    CANONICAL_SHARD_PREFIX,
    CANONICAL_SHARD_SIZE,
    ShardMarker,
    fetch_valid_shard_indexes,
    first_unmarked_index,
    get_object_bytes,
    shard_count,
)
from .uploader import MARKER_FILE_NAME


def canonicalize_images(context: JobContext, prepared: PreparedCapture) -> None:
    valid_canonical_indexes = fetch_valid_shard_indexes(
        context.s3_client,
        context.reconstructions_bucket,
        context.reconstruction_id,
        CANONICAL_SHARD_PREFIX,
        context.options_hash,
        context.pipeline_version,
    )

    # Rehydrate valid shards to disk as bytes, no re-decode; the marker's file set is the shard's name index
    for shard_index in sorted(valid_canonical_indexes):
        shard_prefix = f"{context.reconstruction_id}/{CANONICAL_SHARD_PREFIX}/{shard_index:05d}"
        marker = ShardMarker.model_validate_json(
            get_object_bytes(context.s3_client, context.reconstructions_bucket, f"{shard_prefix}/{MARKER_FILE_NAME}")
        )
        for image_name in marker.files:
            canonical_body = get_object_bytes(
                context.s3_client, context.reconstructions_bucket, f"{shard_prefix}/{image_name}"
            )
            (prepared.capture_session_directory / image_name).write_bytes(canonical_body)

    canonical_shard_count = shard_count(len(prepared.image_list), CANONICAL_SHARD_SIZE)
    first_canonical_shard = first_unmarked_index(canonical_shard_count, valid_canonical_indexes)
    # Images inside valid shards are durably complete, so the bar enters at that count
    resumed_image_count = min(first_canonical_shard * CANONICAL_SHARD_SIZE, len(prepared.image_list))
    context.publisher.set_total(len(prepared.image_list), initial=resumed_image_count)
    image_progress = resumed_image_count
    for shard_index in range(first_canonical_shard, canonical_shard_count):
        context.publisher.raise_if_lease_lost()
        shard_image_list = prepared.image_list[
            shard_index * CANONICAL_SHARD_SIZE : (shard_index + 1) * CANONICAL_SHARD_SIZE
        ]
        shard_files: dict[str, bytes] = {}
        for image_name, camera_config in shard_image_list:
            image_progress += 1
            context.publisher.on_progress(image_progress)

            # One encode feeds both consumers: the on-disk file (extraction and SfM colorization) and the
            # shard upload
            image_path = prepared.capture_session_directory / image_name
            canonical_image = canonicalize_image(image_path.read_bytes(), camera_config.orientation)
            canonical_buffer = BytesIO()
            canonical_image.save(canonical_buffer, format="JPEG")
            canonical_body = canonical_buffer.getvalue()
            image_path.write_bytes(canonical_body)
            shard_files[image_name] = canonical_body

        context.uploader.put_shard(
            f"{CANONICAL_SHARD_PREFIX}/{shard_index:05d}",
            shard_files,
            {"shard_index": shard_index, "shard_count": canonical_shard_count},
        )
