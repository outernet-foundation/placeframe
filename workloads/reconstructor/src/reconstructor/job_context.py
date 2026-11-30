from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any
from uuid import UUID

from placeframe_core.reconstruction_options import ReconstructionOptions

from .progress_publisher import ReconstructionPublisher
from .uploader import ArtifactUploader


@dataclass(frozen=True)
class JobContext:
    reconstruction_id: UUID
    capture_session_id: UUID
    options: ReconstructionOptions
    options_hash: str
    pipeline_version: str
    s3_client: Any
    captures_bucket: str
    reconstructions_bucket: str
    work_dir: Path
    publisher: ReconstructionPublisher
    uploader: ArtifactUploader
