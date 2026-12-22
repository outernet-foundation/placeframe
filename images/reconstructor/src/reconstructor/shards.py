from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING
from uuid import UUID

from placeframe_common.s3 import list_objects
from pydantic import BaseModel, ConfigDict, ValidationError

from reconstructor.uploader import MARKER_FILE_NAME

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client

CANONICAL_SHARD_SIZE = 64
FEATURE_SHARD_SIZE = 64
MATCH_SHARD_SIZE = 512
CANONICAL_SHARD_PREFIX = "shards/canonical"
FEATURE_SHARD_PREFIX = "shards/features"
MATCH_SHARD_PREFIX = "shards/matches"
VERIFICATION_SHARD_PREFIX = "shards/verification"
OPQ_SHARD_PREFIX = "shards/training/opq"
PQ_SHARD_PREFIX = "shards/training/pq"
SHARD_SIZES_FILE = "sizes.json"
SHARD_PAIRS_FILE = "pairs.json"
MATCHES_FILE = "matches.npz"
TWO_VIEW_GEOMETRIES_FILE = "two_view_geometries.npz"


@dataclass(frozen=True)
class ShardScan:
    valid_indexes: set[int]
    marker_mismatch: bool


@dataclass(frozen=True)
class ShardOutcome:
    first_shard: int
    rehydratable_indexes: frozenset[int]
    silent: bool


@dataclass(frozen=True)
class StageDeclaration:
    done: bool
    total: int | None
    initial: int | None


class ShardMarker(BaseModel):
    model_config = ConfigDict(extra="ignore")
    options_hash: str
    pipeline_version: str
    files: dict[str, str]


def scan_shard_markers(
    s3_client: S3Client,
    bucket: str,
    reconstruction_id: UUID,
    shard_prefix: str,
    options_hash: str,
    pipeline_version: str,
) -> ShardScan:
    # Scan every marker under the shard prefix
    valid_indexes: set[int] = set()
    marker_mismatch = False
    for key, _size in list_objects(s3_client, bucket, f"{reconstruction_id}/{shard_prefix}/"):
        if not key.endswith(MARKER_FILE_NAME):
            continue
        marker = _parse_marker(get_object_bytes(s3_client, bucket, key))

        # Flag the prefix as mismatched when a marker fails to parse or fails the lease check
        if marker is None or marker.options_hash != options_hash or marker.pipeline_version != pipeline_version:
            marker_mismatch = True
            continue

        # Keep the shard index of every marker that matches the lease
        valid_indexes.add(int(key.removesuffix(f"/{MARKER_FILE_NAME}").rsplit("/", 1)[1]))
    return ShardScan(valid_indexes=valid_indexes, marker_mismatch=marker_mismatch)


def scan_outcome(scan: ShardScan, total_shards: int) -> ShardOutcome:
    # A mismatched prefix is stale as a whole: recompute from index 0 and rehydrate nothing
    if scan.marker_mismatch:
        return ShardOutcome(first_shard=0, rehydratable_indexes=frozenset(), silent=False)

    # Enter at the first unmarked shard, hold every valid shard for rehydration, and stay silent when none is unmarked
    first_shard = first_unmarked_index(total_shards, scan.valid_indexes)
    return ShardOutcome(
        first_shard=first_shard,
        rehydratable_indexes=frozenset(scan.valid_indexes),
        silent=first_shard == total_shards,
    )


def get_object_bytes(s3_client: S3Client, bucket: str, key: str) -> bytes:
    return s3_client.get_object(Bucket=bucket, Key=key)["Body"].read()


def _parse_marker(marker_body: bytes) -> ShardMarker | None:
    try:
        return ShardMarker.model_validate_json(marker_body)
    except ValidationError:
        return None


def shard_count(item_count: int, shard_size: int) -> int:
    return (item_count + shard_size - 1) // shard_size


def first_unmarked_index(count: int, marked_indexes: set[int]) -> int:
    return next((index for index in range(count) if index not in marked_indexes), count)
