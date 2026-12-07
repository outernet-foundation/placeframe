from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING
from uuid import UUID

from placeframe_core.reconstruction_metrics import ReconstructionMetrics
from placeframe_core.reconstruction_options import ReconstructionOptions

from reconstructor.progress_publisher import PublisherState
from reconstructor.shards import ShardOutcome, get_object_bytes, scan_outcome, scan_shard_markers
from reconstructor.uploader import UploaderState

if TYPE_CHECKING:
    from mypy_boto3_s3 import S3Client


@dataclass(frozen=True)
class JobContext:
    reconstruction_id: UUID
    capture_session_id: UUID
    options: ReconstructionOptions
    options_hash: str
    pipeline_version: str
    s3_client: S3Client
    captures_bucket: str
    reconstructions_bucket: str
    work_dir: Path
    publisher: PublisherState
    uploader: UploaderState
    metrics: ReconstructionMetrics

    def scan_shards(self, shard_prefix: str, total_shards: int) -> ShardOutcome:
        return scan_outcome(
            scan_shard_markers(
                self.s3_client,
                self.reconstructions_bucket,
                self.reconstruction_id,
                shard_prefix,
                self.options_hash,
                self.pipeline_version,
            ),
            total_shards,
        )

    def fetch_shard_files(self, shard_prefix: str, shard_index: int, file_names: tuple[str, ...]) -> Path:
        shard_directory = self.work_dir / shard_prefix / f"{shard_index:05d}"
        shard_directory.mkdir(parents=True, exist_ok=True)
        for file_name in file_names:
            shard_file_body = get_object_bytes(
                self.s3_client,
                self.reconstructions_bucket,
                f"{self.reconstruction_id}/{shard_prefix}/{shard_index:05d}/{file_name}",
            )
            (shard_directory / file_name).write_bytes(shard_file_body)
        return shard_directory
