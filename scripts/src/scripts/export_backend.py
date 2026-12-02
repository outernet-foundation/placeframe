from __future__ import annotations

import csv
from asyncio import run
from datetime import UTC, datetime
from json import dump
from pathlib import Path
from typing import Annotated
from uuid import UUID

from httpx import AsyncClient
from pydantic import BaseModel, ConfigDict
from typer import Argument, Option, Typer, echo

from placeframe_api_client import ReconstructionStatus

from .api_auth import authenticated_http_client

app = Typer()

CAPTURES_DIRECTORY = "captures"
RECONSTRUCTIONS_DIRECTORY = "reconstructions"
MAP_TRANSFORMS_CSV = "map_transforms.csv"
EXPORT_INDEX_JSON = "export_index.json"
DOWNLOAD_CHUNK_BYTES = 1024 * 1024
REQUEST_TIMEOUT_S = 60.0
DOWNLOAD_TIMEOUT_S = 600.0

MAP_TRANSFORM_COLUMNS = [
    "localization_map_id",
    "map_name",
    "capture_session_id",
    "capture_session_name",
    "capture_device_type",
    "reconstruction_id",
    "reconstruction_status",
    "capture_tar_file",
    "reconstruction_tar_file",
    "position_x",
    "position_y",
    "position_z",
    "rotation_x",
    "rotation_y",
    "rotation_z",
    "rotation_w",
    "map_active",
    "map_color",
    "map_lighting",
    "map_created_at",
    "map_updated_at",
]


# Parse only the consumed fields, because the backend schema can be older or newer than the generated client
class ExportReconstruction(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: UUID
    status: ReconstructionStatus
    created_at: datetime
    updated_at: datetime


class ExportExpandedReconstruction(BaseModel):
    model_config = ConfigDict(extra="ignore")

    reconstruction: ExportReconstruction
    localization_map_id: UUID | None = None


class ExportCaptureSession(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: UUID
    name: str
    device_type: str
    recorded_at: datetime | None = None
    created_at: datetime
    updated_at: datetime


class ExportExpandedCaptureSession(BaseModel):
    model_config = ConfigDict(extra="ignore")

    capture_session: ExportCaptureSession
    reconstructions: list[ExportExpandedReconstruction]


class ExportCaptureSessionsExpanded(BaseModel):
    model_config = ConfigDict(extra="ignore")

    capture_sessions: list[ExportExpandedCaptureSession]


class ExportLocalizationMap(BaseModel):
    model_config = ConfigDict(extra="ignore")

    id: UUID
    reconstruction_id: UUID
    name: str | None = None
    lighting: int | None = None
    active: bool
    color: int
    position_x: float
    position_y: float
    position_z: float
    rotation_x: float
    rotation_y: float
    rotation_z: float
    rotation_w: float
    created_at: datetime
    updated_at: datetime


@app.command()
def main(
    output: Annotated[Path, Argument(help="Directory the export is written into")],
    backend_url: Annotated[
        str | None,
        Option(help="Base URL of the backend to export from; defaults to PUBLIC_URL or boatyard.values.yaml"),
    ] = None,
) -> None:
    run(_export(output, backend_url))


async def _export(output: Path, backend_url: str | None) -> None:
    captures_directory = output / CAPTURES_DIRECTORY
    reconstructions_directory = output / RECONSTRUCTIONS_DIRECTORY
    captures_directory.mkdir(parents=True, exist_ok=True)
    reconstructions_directory.mkdir(parents=True, exist_ok=True)

    async with authenticated_http_client(backend_url=backend_url) as http:
        expanded_response = await http.get("/capture_sessions/expanded", timeout=REQUEST_TIMEOUT_S)
        expanded_response.raise_for_status()
        expanded = ExportCaptureSessionsExpanded.model_validate(expanded_response.json())

        maps_response = await http.get("/localization-maps", timeout=REQUEST_TIMEOUT_S)
        maps_response.raise_for_status()
        maps = [ExportLocalizationMap.model_validate(entry) for entry in maps_response.json()]

        capture_by_id: dict[UUID, ExportCaptureSession] = {}
        reconstruction_capture_by_id: dict[UUID, tuple[ExportReconstruction, ExportCaptureSession]] = {}
        for expanded_session in expanded.capture_sessions:
            capture = expanded_session.capture_session
            capture_by_id[capture.id] = capture
            for expanded_reconstruction in expanded_session.reconstructions:
                reconstruction_capture_by_id[expanded_reconstruction.reconstruction.id] = (
                    expanded_reconstruction.reconstruction,
                    capture,
                )

        orphaned = [
            str(map_row.reconstruction_id)
            for map_row in maps
            if map_row.reconstruction_id not in reconstruction_capture_by_id
        ]
        if orphaned:
            raise RuntimeError(
                f"Localization maps reference reconstructions missing from the expanded capture listing: {orphaned}"
            )

        for expanded_session in expanded.capture_sessions:
            capture = expanded_session.capture_session
            capture_path = captures_directory / f"{capture.id}.tar"
            await _download(http, f"/capture_sessions/{capture.id}/tar", capture_path)
            echo(f"capture {capture.id} ({capture.name}) -> {capture_path}")

            for expanded_reconstruction in expanded_session.reconstructions:
                reconstruction = expanded_reconstruction.reconstruction
                if reconstruction.status != ReconstructionStatus.SUCCEEDED:
                    echo(f"skip reconstruction {reconstruction.id}: status {reconstruction.status.value} has no tar")
                    continue
                reconstruction_path = reconstructions_directory / f"{reconstruction.id}.tar"
                await _download(http, f"/reconstructions/{reconstruction.id}/tar", reconstruction_path)
                echo(f"reconstruction {reconstruction.id} -> {reconstruction_path}")

    csv_path = output / MAP_TRANSFORMS_CSV
    with csv_path.open("w", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(MAP_TRANSFORM_COLUMNS)
        for map_row in maps:
            reconstruction, capture = reconstruction_capture_by_id[map_row.reconstruction_id]
            writer.writerow([
                map_row.id,
                map_row.name or "",
                capture.id,
                capture.name,
                capture.device_type,
                reconstruction.id,
                reconstruction.status.value,
                f"{CAPTURES_DIRECTORY}/{capture.id}.tar",
                f"{RECONSTRUCTIONS_DIRECTORY}/{reconstruction.id}.tar",
                map_row.position_x,
                map_row.position_y,
                map_row.position_z,
                map_row.rotation_x,
                map_row.rotation_y,
                map_row.rotation_z,
                map_row.rotation_w,
                map_row.active,
                map_row.color,
                map_row.lighting if map_row.lighting is not None else "",
                map_row.created_at.isoformat(),
                map_row.updated_at.isoformat(),
            ])
    echo(f"map transforms -> {csv_path}")

    index = {
        "exported_at": datetime.now(UTC).isoformat(),
        "capture_sessions": [
            {
                **expanded_session.capture_session.model_dump(mode="json"),
                "capture_tar_file": f"{CAPTURES_DIRECTORY}/{expanded_session.capture_session.id}.tar",
                "reconstructions": [
                    {
                        **expanded_reconstruction.reconstruction.model_dump(mode="json"),
                        "localization_map_id": str(expanded_reconstruction.localization_map_id)
                        if expanded_reconstruction.localization_map_id is not None
                        else None,
                        "reconstruction_tar_file": f"{RECONSTRUCTIONS_DIRECTORY}/{expanded_reconstruction.reconstruction.id}.tar"
                        if expanded_reconstruction.reconstruction.status == ReconstructionStatus.SUCCEEDED
                        else None,
                    }
                    for expanded_reconstruction in expanded_session.reconstructions
                ],
            }
            for expanded_session in expanded.capture_sessions
        ],
        "localization_maps": [map_row.model_dump(mode="json") for map_row in maps],
    }
    index_path = output / EXPORT_INDEX_JSON
    with index_path.open("w") as file:
        dump(index, file, indent=2)
    echo(f"export index -> {index_path}")


async def _download(http: AsyncClient, path: str, destination: Path) -> None:
    async with http.stream("GET", path, timeout=DOWNLOAD_TIMEOUT_S) as response:
        response.raise_for_status()
        with destination.open("wb") as file:
            async for chunk in response.aiter_bytes(DOWNLOAD_CHUNK_BYTES):
                file.write(chunk)


if __name__ == "__main__":
    app()
