from __future__ import annotations

from asyncio import get_running_loop
from dataclasses import dataclass, field
from hashlib import sha256
from json import dumps
from logging import getLogger
from queue import Queue
from time import monotonic, sleep
from typing import TYPE_CHECKING
from uuid import UUID

from placeframe_common.boto_clients import create_s3_client
from placeframe_common.s3 import delete_prefix
from placeframe_core.reconstruction_options import ReconstructionOptions

from reconstructor.settings import get_settings

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

logger = getLogger(__name__)

QUEUE_MAX_SIZE = 64
RETRY_BACKOFF_INITIAL_SECONDS = 1.0
RETRY_BACKOFF_MAX_SECONDS = 60.0
DRAIN_POLL_INTERVAL_SECONDS = 0.05
MARKER_FILE_NAME = "marker.json"
SHARD_KEY_PREFIX = "shards/"


@dataclass
class UploaderState:
    s3_client: S3Client
    bucket: str
    reconstruction_id: UUID
    pipeline_version: str
    options_hash: str
    queue: Queue[_Upload | _ShardUpload] = field(default_factory=lambda: Queue(maxsize=QUEUE_MAX_SIZE))


@dataclass(frozen=True)
class _Upload:
    key: str
    body: bytes


@dataclass(frozen=True)
class _ShardUpload:
    prefix: str
    files: dict[str, bytes]
    marker_body: bytes


def put_artifact(state: UploaderState, key: str, body: bytes) -> None:
    state.queue.put(_Upload(key=key, body=body))


def put_shard(state: UploaderState, prefix: str, files: dict[str, bytes], marker_extra: dict[str, int]) -> None:
    # Build the marker and enqueue the shard upload
    marker_body = _build_marker_body(state.options_hash, state.pipeline_version, files, marker_extra)
    state.queue.put(_ShardUpload(prefix=prefix, files=dict(files), marker_body=marker_body))


def drain(state: UploaderState, timeout_seconds: float | None = None) -> bool:
    # Block until the queue empties when no timeout is given
    if timeout_seconds is None:
        state.queue.join()
        return True

    # Poll the queue until it empties or the deadline passes
    deadline = monotonic() + timeout_seconds
    while state.queue.unfinished_tasks > 0:
        if monotonic() >= deadline:
            return False
        sleep(DRAIN_POLL_INTERVAL_SECONDS)
    return True


def drain_loop(state: UploaderState) -> None:
    while True:
        # Take the next queued upload
        item = state.queue.get()

        # Put the artifact object and finish the task
        if isinstance(item, _Upload):
            _put_object_with_retry(state, item.key, item.body)
            state.queue.task_done()
            continue

        # Put each shard file under the shard prefix
        for name, body in item.files.items():
            _put_object_with_retry(state, f"{item.prefix}/{name}", body)

        # Put the marker last and finish the task
        _put_object_with_retry(state, f"{item.prefix}/{MARKER_FILE_NAME}", item.marker_body)
        state.queue.task_done()


def compute_options_hash(reconstruction_options: ReconstructionOptions) -> str:
    # Hash the canonical JSON dump of the options
    canonical_options = dumps(reconstruction_options.model_dump(mode="json"), sort_keys=True)
    return sha256(canonical_options.encode("utf-8")).hexdigest()


async def delete_shard_record(reconstruction_id: UUID) -> None:
    # Delete the job's shard resume record on a worker thread
    logger.info("Deleting shard artifacts reconstruction_id=%s", reconstruction_id)
    settings = get_settings()
    s3_client = create_s3_client(
        s3_endpoint_url=settings.s3_endpoint_url,
        s3_access_key=settings.s3_access_key,
        s3_secret_key=settings.s3_secret_key,
    )
    try:
        await get_running_loop().run_in_executor(
            None, delete_shard_prefix, s3_client, settings.reconstructions_bucket, reconstruction_id
        )
    except Exception as e:
        # Log a failed shard cleanup; the orphaned shards are reclaimed when the row is deleted
        logger.info("Shard cleanup failed reconstruction_id=%s: %s", reconstruction_id, e)


def delete_shard_prefix(s3_client: S3Client, bucket: str, reconstruction_id: UUID) -> None:
    # Delete every object under the job's shards prefix
    prefix = f"{reconstruction_id}/{SHARD_KEY_PREFIX}"
    delete_prefix(s3_client, bucket, prefix)


def _put_object_with_retry(state: UploaderState, key: str, body: bytes) -> None:
    # Keep attempting the put, doubling the backoff after each failure
    backoff_seconds = RETRY_BACKOFF_INITIAL_SECONDS
    while True:
        try:
            # Put the object at the job-prefixed key and log it
            state.s3_client.put_object(Bucket=state.bucket, Key=f"{state.reconstruction_id}/{key}", Body=body)
            print(f"[uploader] put {state.reconstruction_id}/{key}")
            return
        except Exception as e:
            # Log the failure and wait out the current backoff
            print(f"[uploader] put failed {state.reconstruction_id}/{key}, retrying in {backoff_seconds}s: {e}")
            sleep(backoff_seconds)
            backoff_seconds = min(backoff_seconds * 2, RETRY_BACKOFF_MAX_SECONDS)


def _build_marker_body(
    options_hash: str, pipeline_version: str, files: dict[str, bytes], marker_extra: dict[str, int]
) -> bytes:
    # Build the marker JSON from the options hash, pipeline version, file checksums, and extras
    marker = {
        "options_hash": options_hash,
        "pipeline_version": pipeline_version,
        "files": {name: sha256(body).hexdigest() for name, body in files.items()},
        **marker_extra,
    }
    return dumps(marker, sort_keys=True).encode("utf-8")
