import tarfile
from typing import IO, Annotated, BinaryIO, cast
from uuid import UUID

from botocore.exceptions import ReadTimeoutError
from placeframe_common.boto_clients import create_s3_client
from placeframe_common.multipart_requests import MultipartRequestModel, MultipartRequestOperation
from placeframe_common.s3 import delete_prefix, get_object, head_object_size, upload_fileobj
from placeframe_common.tar import iter_tar_file_members
from placeframe_core.axis_convention import AxisConvention
from placeframe_core.capture_session_manifest import CaptureSessionManifest
from placeframe_core.frames_csv import parse_frames_csv
from datamodels.public_dtos import (
    CaptureSessionBatchUpdate,
    CaptureSessionCreate,
    CaptureSessionRead,
    CaptureSessionUpdate,
    capture_session_apply_batch_update_dto,
    capture_session_apply_dto,
    capture_session_from_dto,
    capture_session_from_dto_overwrite,
    capture_session_to_dto,
)
from datamodels.public_tables import CaptureSession, DeviceType, LocalizationMap, Reconstruction

from .reconstructions import (
    ReconstructionReadWithQueue,
    select_reconstructions_with_queue,
    to_reconstruction_with_queue,
)
from litestar import Router, delete, get, patch, post
from litestar.datastructures import UploadFile
from litestar.di import Provide
from litestar.enums import RequestEncodingType
from litestar.exceptions import HTTPException, InternalServerException, NotFoundException
from litestar.params import Body, Parameter
from litestar.response import Stream
from litestar.status_codes import HTTP_409_CONFLICT, HTTP_422_UNPROCESSABLE_ENTITY, HTTP_504_GATEWAY_TIMEOUT
from pydantic import AwareDatetime, BaseModel, ValidationError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_session
from ..settings import get_settings

settings = get_settings()

s3_client = create_s3_client(
    s3_endpoint_url=settings.s3_endpoint_url,
    s3_access_key=settings.s3_access_key,
    s3_secret_key=settings.s3_secret_key,
)

MIN_TEMPORAL_COVERAGE = 0.5


class CaptureSessionUploadRequest(MultipartRequestModel):
    device_type: DeviceType
    data: UploadFile
    name: str
    id: UUID | None = None
    recorded_at: AwareDatetime | None = None


class ExpandedReconstruction(BaseModel):
    reconstruction: ReconstructionReadWithQueue
    localization_map_id: UUID | None = None


class ExpandedCaptureSession(BaseModel):
    capture_session: CaptureSessionRead
    reconstructions: list[ExpandedReconstruction]


class CaptureSessionsExpanded(BaseModel):
    capture_sessions: list[ExpandedCaptureSession]


class CaptureDeleteRefusedException(HTTPException):
    status_code = HTTP_409_CONFLICT


@post("", operation_class=MultipartRequestOperation)
async def create_capture_session(
    session: AsyncSession,
    data: Annotated[CaptureSessionUploadRequest, Body(media_type=RequestEncodingType.MULTI_PART)],
) -> CaptureSessionRead:
    fileobj = data.data.file

    try:
        fileobj.seek(0)
        with tarfile.open(fileobj=fileobj, mode="r:*") as tf:
            member = next((candidate for candidate in tf.getmembers() if candidate.name == "manifest.json"), None)
            if member is None:
                raise HTTPException(
                    status_code=HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="Capture session tar file is missing manifest.json",
                )

            if not member.isfile():
                raise HTTPException(
                    status_code=HTTP_422_UNPROCESSABLE_ENTITY, detail="manifest.json is not a regular file"
                )

            manifest_file = tf.extractfile(member)
            if manifest_file is None:
                raise HTTPException(
                    status_code=HTTP_422_UNPROCESSABLE_ENTITY, detail="Could not read manifest.json from tar"
                )

            manifest = CaptureSessionManifest.model_validate_json(manifest_file.read().decode("utf-8"))

            timestamps = _frame_timestamps(tf)
            if (
                manifest.capture_interval_seconds is not None
                and len(timestamps) >= 2
                and (duration_s := (max(timestamps) - min(timestamps)) / 1000) > 0
                and (expected_frames := duration_s / manifest.capture_interval_seconds) > 0
                and (coverage := len(timestamps) / expected_frames) < MIN_TEMPORAL_COVERAGE
            ):
                raise HTTPException(
                    status_code=HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=(
                        f"Insufficient temporal coverage: {len(timestamps)} frames captured"
                        f" but {expected_frames:.0f} expected over {duration_s:.1f}s"
                        f" (coverage={coverage:.1%}). Minimum is {MIN_TEMPORAL_COVERAGE:.0%}."
                    ),
                )

        fileobj.seek(0)
    except tarfile.ReadError as e:
        raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Invalid tar file: {e}") from e
    except (ValidationError, UnicodeDecodeError) as e:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Capture session manifest.json is invalid: {e}"
        ) from e
    except ValueError as e:
        raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Invalid rig0/frames.csv: {e}") from e

    row = await _create_capture(
        session,
        CaptureSessionCreate(
            id=data.id,
            recorded_at=data.recorded_at,
            size_bytes=None,
            device_type=data.device_type,
            name=data.name,
        ),
        overwrite=False,
    )
    session.add(row)
    await session.flush()
    await session.refresh(row)

    try:
        upload_fileobj(
            s3_client,
            settings.captures_bucket,
            f"{row.id}.tar",
            cast(BinaryIO, fileobj),
            data.data.content_type or "application/x-tar",
        )
    except ReadTimeoutError as e:
        raise HTTPException(status_code=HTTP_504_GATEWAY_TIMEOUT, detail="Upload failed: storage timeout") from e
    except Exception as e:
        raise InternalServerException(detail="Upload failed") from e

    row.size_bytes = head_object_size(s3_client, settings.captures_bucket, f"{row.id}.tar")
    await session.flush()
    await session.refresh(row)

    return capture_session_to_dto(row)


@post("/bulk")
async def create_capture_sessions(
    session: AsyncSession, data: list[CaptureSessionCreate], overwrite: bool = False
) -> list[CaptureSessionRead]:
    rows: list[CaptureSession] = []
    for capture in data:
        row = await _create_capture(session, capture, overwrite)
        rows.append(row)

    session.add_all(rows)

    await session.flush()
    for row in rows:
        await session.refresh(row)
    return [capture_session_to_dto(r) for r in rows]


@get("")
async def get_capture_sessions(
    session: AsyncSession,
    ids: Annotated[list[UUID] | None, Parameter(description="Optional list of Ids to filter by")] = None,
) -> list[CaptureSessionRead]:
    query = select(CaptureSession)

    if ids:
        query = query.where(CaptureSession.id.in_(ids))

    result = await session.execute(query)

    results = [capture_session_to_dto(row) for row in result.scalars().all()]
    return results


@get("/expanded")
async def get_capture_sessions_expanded(session: AsyncSession) -> CaptureSessionsExpanded:
    captures = list((await session.execute(select(CaptureSession))).scalars().all())
    capture_ids = [c.id for c in captures]

    reconstruction_rows: list[tuple[Reconstruction, int | None, int | None]] = []
    if capture_ids:
        reconstruction_rows = [
            (row[0], row[1], row[2])
            for row in (
                await session.execute(
                    select_reconstructions_with_queue().where(Reconstruction.capture_session_id.in_(capture_ids))
                )
            ).all()
        ]

    map_by_reconstruction: dict[UUID, UUID] = {}
    reconstruction_ids = [r.id for r, _, _ in reconstruction_rows]
    if reconstruction_ids:
        map_result = await session.execute(
            select(LocalizationMap).where(LocalizationMap.reconstruction_id.in_(reconstruction_ids))
        )
        map_by_reconstruction = {row.reconstruction_id: row.id for row in map_result.scalars().all()}

    reconstructions_by_capture: dict[UUID, list[ExpandedReconstruction]] = {}
    for r, position, depth in reconstruction_rows:
        reconstructions_by_capture.setdefault(r.capture_session_id, []).append(
            ExpandedReconstruction(
                reconstruction=to_reconstruction_with_queue(r, position, depth),
                localization_map_id=map_by_reconstruction.get(r.id),
            )
        )

    return CaptureSessionsExpanded(
        capture_sessions=[
            ExpandedCaptureSession(
                capture_session=capture_session_to_dto(c),
                reconstructions=reconstructions_by_capture.get(c.id, []),
            )
            for c in captures
        ],
    )


@get("/{id:uuid}")
async def get_capture_session(session: AsyncSession, id: UUID) -> CaptureSessionRead:
    row = await session.get(CaptureSession, id)

    if not row:
        raise NotFoundException(f"Capture session with id {id} not found")

    return capture_session_to_dto(row)


@get("/{id:uuid}/reconstructions")
async def get_capture_session_reconstructions(session: AsyncSession, id: UUID) -> list[UUID]:
    row = await session.get(CaptureSession, id)

    if not row:
        raise NotFoundException(f"Capture session with id {id} not found")

    result = await session.execute(select(Reconstruction.id).where(Reconstruction.capture_session_id == id))

    return [r[0] for r in result.all()]


@delete("/{id:uuid}", raises=[CaptureDeleteRefusedException, NotFoundException])
async def delete_capture_session(session: AsyncSession, id: UUID) -> None:
    row = await session.get(CaptureSession, id)

    if not row:
        raise NotFoundException(f"Capture session with id {id} not found")

    result = await session.execute(select(Reconstruction.id).where(Reconstruction.capture_session_id == id))
    if result.first() is not None:
        raise CaptureDeleteRefusedException(
            detail=f"Capture session with id {id} has reconstructions and cannot be deleted"
        )

    # Delete the tar before the row
    delete_prefix(s3_client, settings.captures_bucket, f"{id}.tar")

    await session.delete(row)

    await session.flush()
    return None


@patch("/{id:uuid}")
async def update_capture_session(session: AsyncSession, id: UUID, data: CaptureSessionUpdate) -> CaptureSessionRead:
    row = await session.get(CaptureSession, id)

    if not row:
        raise NotFoundException(f"Capture session with id {id} not found")

    capture_session_apply_dto(row, data)

    await session.flush()
    await session.refresh(row)
    return capture_session_to_dto(row)


@patch("")
async def update_capture_sessions(
    session: AsyncSession, data: list[CaptureSessionBatchUpdate], allow_missing: bool = False
) -> list[CaptureSessionRead]:
    rows: list[CaptureSession] = []
    for capture in data:
        row = await session.get(CaptureSession, capture.id)

        if row is None and not allow_missing:
            raise NotFoundException(f"Capture session with id {capture.id} not found")
        if row is None:
            continue

        capture_session_apply_batch_update_dto(row, capture)
        rows.append(row)

    await session.flush()
    for row in rows:
        await session.refresh(row)
    return [capture_session_to_dto(r) for r in rows]


@get(
    "/{id:uuid}/tar",
    media_type="application/x-tar",
    content_encoding="binary",
    content_media_type="application/x-tar",
)
async def download_capture_session_tar(session: AsyncSession, id: UUID) -> Stream:
    # Validate capture session exists
    if await session.get(CaptureSession, id) is None:
        raise NotFoundException(f"Capture session {id} not found")

    try:
        obj = get_object(s3_client, settings.captures_bucket, f"{id}.tar")
        body = obj["Body"]
    except ReadTimeoutError as e:
        raise HTTPException(status_code=HTTP_504_GATEWAY_TIMEOUT, detail="Download failed: storage timeout") from e
    except Exception as e:
        raise InternalServerException("Download failed") from e

    return Stream(
        body.iter_chunks(chunk_size=1024 * 1024),
        media_type="application/x-tar",
        headers={"Content-Disposition": f'attachment; filename="{id}.tar"'},
    )


@get(
    "/{id:uuid}/manifest.json",
    media_type="application/json",
    content_encoding="binary",
    content_media_type="application/json",
)
async def get_capture_session_manifest_file(session: AsyncSession, id: UUID) -> Stream:
    if await session.get(CaptureSession, id) is None:
        raise NotFoundException(f"Capture session {id} not found")

    contents = _extract_member_bytes(id, "manifest.json")
    return Stream(iter([contents]), media_type="application/json")


@get(
    "/{id:uuid}/frames.csv",
    media_type="text/csv",
    content_encoding="binary",
    content_media_type="text/csv",
)
async def get_capture_session_frames_csv(session: AsyncSession, id: UUID) -> Stream:
    if await session.get(CaptureSession, id) is None:
        raise NotFoundException(f"Capture session {id} not found")

    contents = _extract_member_bytes(id, "rig0/frames.csv")
    return Stream(iter([contents]), media_type="text/csv")


@get(
    "/{id:uuid}/images/{frame_timestamp:int}",
    media_type="image/jpeg",
    content_encoding="binary",
    content_media_type="image/jpeg",
)
async def get_capture_session_image(session: AsyncSession, id: UUID, frame_timestamp: int) -> Stream:
    if await session.get(CaptureSession, id) is None:
        raise NotFoundException(f"Capture session {id} not found")

    contents = _extract_member_bytes(id, f"rig0/camera0/{frame_timestamp}.jpg")
    return Stream(iter([contents]), media_type="image/jpeg")


# Dummy route that exists only to put RigConfig in the OpenAPI schema
@get("/{id:uuid}/rig_config")
async def get_capture_session_rig_config(session: AsyncSession, id: UUID) -> CaptureSessionManifest:
    rig_config = CaptureSessionManifest(axis_convention=AxisConvention.OPENCV, rigs=[])

    return rig_config


def _frame_timestamps(tf: tarfile.TarFile) -> list[int]:
    frames_member = next((candidate for candidate in tf.getmembers() if candidate.name == "rig0/frames.csv"), None)
    if frames_member is None:
        return []
    frames_file = tf.extractfile(frames_member)
    if frames_file is None:
        return []

    return [frame.timestamp_ms for frame in parse_frames_csv(frames_file)]


async def _create_capture(session: AsyncSession, capture: CaptureSessionCreate, overwrite: bool) -> CaptureSession:
    existing_row = None
    if capture.id is not None:
        result = await session.execute(select(CaptureSession).where(CaptureSession.id == capture.id))
        existing_row = result.scalar_one_or_none()

    if existing_row is None:
        return capture_session_from_dto(capture)

    if not overwrite:
        raise HTTPException(status_code=HTTP_409_CONFLICT, detail=f"Capture with id {capture.id} already exists")

    capture_session_from_dto_overwrite(existing_row, capture)
    return existing_row


def _extract_member_bytes(capture_id: UUID, member_name: str) -> bytes:
    try:
        obj = get_object(s3_client, settings.captures_bucket, f"{capture_id}.tar")
        body = obj["Body"]
    except ReadTimeoutError as e:
        raise HTTPException(status_code=HTTP_504_GATEWAY_TIMEOUT, detail="Download failed: storage timeout") from e
    except Exception as e:
        raise InternalServerException("Download failed") from e

    contents = next(
        (member.read() for name, member in iter_tar_file_members(cast(IO[bytes], body)) if name == member_name), None
    )
    if contents is None:
        raise NotFoundException(f"{member_name} not found in capture {capture_id} tar")
    return contents


router = Router(
    "/capture_sessions",
    tags=["Capture Sessions"],
    dependencies={"session": Provide(get_session)},
    route_handlers=[
        create_capture_session,
        create_capture_sessions,
        get_capture_sessions,
        get_capture_sessions_expanded,
        get_capture_session,
        get_capture_session_reconstructions,
        delete_capture_session,
        update_capture_session,
        update_capture_sessions,
        download_capture_session_tar,
        get_capture_session_manifest_file,
        get_capture_session_frames_csv,
        get_capture_session_image,
        get_capture_session_rig_config,
    ],
)
