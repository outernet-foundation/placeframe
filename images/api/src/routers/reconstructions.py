from __future__ import annotations

import tarfile
from collections.abc import Iterable, Iterator
from io import BytesIO
from logging import getLogger
from struct import pack
from time import perf_counter
from typing import Annotated, Any, BinaryIO, NoReturn, Optional, cast
from uuid import UUID

from placeframe_common.boto_clients import create_s3_client
from placeframe_common.multipart_requests import MultipartRequestModel, MultipartRequestOperation
from placeframe_common.s3 import delete_prefix, get_object, list_objects, upload_fileobj
from placeframe_common.tar import iter_tar_file_members
from placeframe_core.axis_convention import (
    AxisConvention,
    change_basis_unity_from_opencv_points,
    change_basis_unity_from_opencv_poses,
)
from placeframe_core.reconstruction_manifest import MANIFEST_VERSION, Manifest
from placeframe_core.reconstruction_metrics import ReconstructionMetrics
from placeframe_core.reconstruction_options import ReconstructionOptions
from placeframe_lease_server_client import ApiClient, ApiException, Configuration
from placeframe_lease_server_client.api.default_api import DefaultApi
from httpx import HTTPError
from datamodels.public_dtos import (
    CaptureSessionCreate,
    LocalizationMapCreate,
    ReconstructionCreate,
    ReconstructionRead,
    capture_session_from_dto,
    localization_map_from_dto,
    reconstruction_from_dto,
    reconstruction_to_dto,
)
from datamodels.public_tables import (
    CaptureSession,
    DeviceType,
    LocalizationMap,
    Reconstruction,
    ReconstructionStatus,
)
from litestar import Request, Router, delete, get, post
from litestar.datastructures import State, UploadFile
from litestar.di import Provide
from litestar.enums import RequestEncodingType
from litestar.exceptions import ClientException, HTTPException, NotFoundException
from litestar.params import Body, KwargDefinition, Parameter
from litestar.response import Stream
from litestar.status_codes import HTTP_409_CONFLICT, HTTP_422_UNPROCESSABLE_ENTITY, HTTP_503_SERVICE_UNAVAILABLE
from numpy import ascontiguousarray, float32, load, uint8
from pydantic import BaseModel, Field, ValidationError
from sqlalchemy import Select, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..camera_positions import sync_camera_positions
from ..database import get_session
from ..gpu_availability import reconstruction_schedulable
from ..settings import get_settings

settings = get_settings()
logger = getLogger(__name__)

TAR_VERSION = 1
METADATA_MEMBER = "metadata.json"
DATABASE_ARTIFACT = "database.db"
SHARD_ARTIFACT_PREFIX = "shards/"
TAR_BLOCK = 512
ARTIFACT_CHUNK = 1024 * 1024
ARBITER_UNREACHABLE_DETAIL = "Lifecycle arbiter unreachable"


class ReconstructionDeleteRefusedException(HTTPException):
    status_code = HTTP_409_CONFLICT


class ReconstructionCreateWithOptions(BaseModel):
    create: ReconstructionCreate
    options: Optional[ReconstructionOptions] = Field(
        default=None, description="Optional reconstruction options to use during reconstruction."
    )


# Extends the generated row DTO with queue fields, None unless the row is queued
class ReconstructionReadWithQueue(ReconstructionRead):
    queue_position: int | None = None
    queue_depth: int | None = None
    scheduler_blocked: bool | None = None


# Treat capture_session_id as a reference the import resolves
class ReconstructionTarManifest(BaseModel):
    tar_version: int = TAR_VERSION
    reconstruction: ReconstructionRead


class ReconstructionTarUploadRequest(MultipartRequestModel):
    data: UploadFile


QueuedReconstructionRow = tuple[Reconstruction, Optional[int], Optional[int]]


class LeaseRefusalBody(BaseModel):
    model_config = {"extra": "ignore"}
    detail: str | None = None


@post("")
async def create_reconstruction(
    session: AsyncSession, data: ReconstructionCreateWithOptions, request: Request[str, dict[str, Any], State]
) -> ReconstructionReadWithQueue:
    raw_body = await request.body()
    logger.info(
        "create_reconstruction raw_body=%s parsed_options=%s",
        raw_body.decode("utf-8", errors="replace"),
        data.options.model_dump() if data.options else None,
    )
    # If we were provided an ID, ensure it doesn't already exist
    existing_row = None
    if data.create.id is not None:
        result = await session.execute(select(Reconstruction).where(Reconstruction.id == data.create.id))
        existing_row = result.scalar_one_or_none()

    if existing_row is not None:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT, detail=f"Reconstruction with id {data.create.id} already exists"
        )

    capture_session = await session.get(CaptureSession, data.create.capture_session_id)
    if not capture_session:
        raise NotFoundException(f"Capture session with id {data.create.capture_session_id} not found")

    manifest = Manifest(options=data.options or ReconstructionOptions(), metrics=ReconstructionMetrics())

    row = reconstruction_from_dto(data.create)
    row.status = ReconstructionStatus.QUEUED
    row.manifest = manifest.model_dump(mode="json")
    row.manifest_version = MANIFEST_VERSION

    session.add(row)

    await session.flush()

    result = await session.execute(select_reconstructions_with_queue().where(Reconstruction.id == row.id))
    row, queue_position, queue_depth = result.one()
    schedulable = await reconstruction_schedulable()
    return to_reconstruction_with_queue(
        row, queue_position, queue_depth, scheduler_blocked=queued_row_blocked(row, schedulable)
    )


@delete("/{id:uuid}", raises=[ReconstructionDeleteRefusedException, NotFoundException])
async def delete_reconstruction(session: AsyncSession, id: UUID) -> None:
    row = await session.get(Reconstruction, id)

    if not row:
        raise NotFoundException(f"Reconstruction with id {id} not found")

    result = await session.execute(select(LocalizationMap).where(LocalizationMap.reconstruction_id == id))
    localization_map = result.scalar_one_or_none()

    if localization_map:
        raise ReconstructionDeleteRefusedException(
            detail=f"Reconstruction with id {id} has an associated localization map and cannot be deleted"
        )

    # Delete the S3 objects before the row
    prefix = f"{id}/"
    delete_prefix(s3_client, settings.reconstructions_bucket, prefix)

    await session.delete(row)

    await session.flush()
    return None


@get("")
async def get_reconstructions(
    session: AsyncSession,
    ids: Annotated[list[UUID] | None, Parameter(description="Optional list of Ids to filter by")] = None,
    capture_session_ids: Annotated[
        list[UUID] | None, Parameter(description="Optional list of capture session Ids to filter by")
    ] = None,
    capture_session_name: Annotated[
        Optional[str], Parameter(description="Optional capture session name to filter by")
    ] = None,
) -> list[ReconstructionReadWithQueue]:
    if capture_session_name and capture_session_ids:
        raise ClientException("Cannot provide both capture_session_ids and capture_session_name")

    query = select_reconstructions_with_queue()

    if ids:
        query = query.where(Reconstruction.id.in_(ids))

    if capture_session_ids:
        query = query.where(Reconstruction.capture_session_id.in_(capture_session_ids))

    capture_session_row = None
    if capture_session_name:
        result = await session.execute(select(CaptureSession.id).where(CaptureSession.name == capture_session_name))
        capture_session_row = result.scalar_one_or_none()

    if capture_session_name and capture_session_row is None:
        raise NotFoundException(f"Capture session with name {capture_session_name} not found")

    if capture_session_row is not None:
        query = query.where(Reconstruction.capture_session_id == capture_session_row)

    result = await session.execute(query)
    schedulable = await reconstruction_schedulable()

    return [
        to_reconstruction_with_queue(
            row, queue_position, queue_depth, scheduler_blocked=queued_row_blocked(row, schedulable)
        )
        for row, queue_position, queue_depth in result.all()
    ]


@get("/{id:uuid}")
async def get_reconstruction(session: AsyncSession, id: UUID) -> ReconstructionReadWithQueue:
    result = (await session.execute(select_reconstructions_with_queue().where(Reconstruction.id == id))).first()

    if not result:
        raise NotFoundException(f"Reconstruction with id {id} not found")

    row, queue_position, queue_depth = result
    schedulable = await reconstruction_schedulable()
    return to_reconstruction_with_queue(
        row, queue_position, queue_depth, scheduler_blocked=queued_row_blocked(row, schedulable)
    )


@get("/{id:uuid}/localization_map")
async def get_reconstruction_localization_map(session: AsyncSession, id: UUID) -> UUID:
    row = await session.get(Reconstruction, id)

    if not row:
        raise NotFoundException(f"Reconstruction with id {id} not found")

    result = await session.execute(select(LocalizationMap.id).where(LocalizationMap.reconstruction_id == id))

    localization_map = result.scalar_one_or_none()

    if localization_map is None:
        raise NotFoundException(f"Localization map for reconstruction with id {id} not found")

    return localization_map


@post("/{id:uuid}/pause")
async def pause_reconstruction(session: AsyncSession, id: UUID) -> ReconstructionReadWithQueue:
    try:
        async with ApiClient(Configuration(host=str(settings.lease_server_url))) as api_client:
            await DefaultApi(api_client).pause_reconstruction(id=id)
    except ApiException as e:
        raise_transition_refusal(e, id, f"Reconstruction with id {id} cannot be paused")
    except HTTPError as e:
        raise HTTPException(status_code=HTTP_503_SERVICE_UNAVAILABLE, detail=ARBITER_UNREACHABLE_DETAIL) from e

    result = await session.execute(select_reconstructions_with_queue().where(Reconstruction.id == id))
    row, queue_position, queue_depth = result.one()
    schedulable = await reconstruction_schedulable()
    return to_reconstruction_with_queue(
        row, queue_position, queue_depth, scheduler_blocked=queued_row_blocked(row, schedulable)
    )


@post("/{id:uuid}/resume")
async def resume_reconstruction(session: AsyncSession, id: UUID) -> ReconstructionReadWithQueue:
    try:
        async with ApiClient(Configuration(host=str(settings.lease_server_url))) as api_client:
            await DefaultApi(api_client).resume_reconstruction(id=id)
    except ApiException as e:
        raise_transition_refusal(e, id, f"Reconstruction with id {id} cannot be resumed")
    except HTTPError as e:
        raise HTTPException(status_code=HTTP_503_SERVICE_UNAVAILABLE, detail=ARBITER_UNREACHABLE_DETAIL) from e

    result = await session.execute(select_reconstructions_with_queue().where(Reconstruction.id == id))
    row, queue_position, queue_depth = result.one()
    schedulable = await reconstruction_schedulable()
    return to_reconstruction_with_queue(
        row, queue_position, queue_depth, scheduler_blocked=queued_row_blocked(row, schedulable)
    )


@get("/{id:uuid}/points", media_type="application/octet-stream")
async def get_reconstruction_points(
    session: AsyncSession,
    id: UUID,
    axis_convention: Annotated[AxisConvention, Parameter(description="List of Ids to delete")],
) -> Annotated[bytes, KwargDefinition(format="binary")]:
    row = await session.get(Reconstruction, id)
    if not row:
        raise NotFoundException(f"Reconstruction with id {id} not found")

    fetch_start = perf_counter()
    npz_bytes = get_object(s3_client, settings.reconstructions_bucket, f"{row.id}/sfm_model/points3D.npz")[
        "Body"
    ].read()
    fetch_ms = (perf_counter() - fetch_start) * 1000

    serialize_start = perf_counter()
    with load(BytesIO(npz_bytes)) as npz:
        point_cloud_positions = npz["positions"]
        point_cloud_colors = npz["colors"]

    if axis_convention == AxisConvention.UNITY:
        point_cloud_positions = change_basis_unity_from_opencv_points(point_cloud_positions)

    point_count = int(point_cloud_positions.shape[0])
    payload = (
        pack("<I", point_count)
        + ascontiguousarray(point_cloud_positions, dtype=float32).astype("<f4", copy=False).tobytes()
        + ascontiguousarray(point_cloud_colors, dtype=uint8).tobytes()
    )
    serialize_ms = (perf_counter() - serialize_start) * 1000

    logger.info(
        "GET reconstruction points id=%s axis=%s points=%d bytes=%d fetch_ms=%.1f serialize_ms=%.1f",
        id,
        axis_convention.value,
        point_count,
        len(payload),
        fetch_ms,
        serialize_ms,
    )

    return payload


@get("/{id:uuid}/frame_poses", media_type="application/octet-stream")
async def get_reconstruction_frame_poses(
    session: AsyncSession,
    id: UUID,
    axis_convention: Annotated[AxisConvention, Parameter(description="Axis convention for returned poses")],
) -> Annotated[bytes, KwargDefinition(format="binary")]:
    row = await session.get(Reconstruction, id)
    if not row:
        raise NotFoundException(f"Reconstruction with id {id} not found")

    fetch_start = perf_counter()
    npz_bytes = get_object(s3_client, settings.reconstructions_bucket, f"{row.id}/sfm_model/frame_poses.npz")[
        "Body"
    ].read()
    fetch_ms = (perf_counter() - fetch_start) * 1000

    serialize_start = perf_counter()
    with load(BytesIO(npz_bytes)) as npz:
        frame_positions = npz["positions"]
        frame_orientations = npz["orientations"]

    if axis_convention == AxisConvention.UNITY:
        frame_positions, frame_orientations = change_basis_unity_from_opencv_poses(frame_positions, frame_orientations)

    frame_count = int(frame_positions.shape[0])
    payload = (
        pack("<I", frame_count)
        + ascontiguousarray(frame_positions, dtype=float32).astype("<f4", copy=False).tobytes()
        + ascontiguousarray(frame_orientations, dtype=float32).astype("<f4", copy=False).tobytes()
    )
    serialize_ms = (perf_counter() - serialize_start) * 1000

    logger.info(
        "GET reconstruction frame_poses id=%s axis=%s frames=%d bytes=%d fetch_ms=%.1f serialize_ms=%.1f",
        id,
        axis_convention.value,
        frame_count,
        len(payload),
        fetch_ms,
        serialize_ms,
    )

    return payload


# Dummy route that exists only to put ReconstructionMetrics in the OpenAPI schema
@get("/{id:uuid}/metrics")
async def get_reconstruction_metrics(session: AsyncSession, id: UUID) -> ReconstructionMetrics:
    return ReconstructionMetrics()


@get(
    "/{id:uuid}/tar",
    media_type="application/x-tar",
    content_encoding="binary",
    content_media_type="application/x-tar",
)
async def export_reconstruction_tar(
    session: AsyncSession,
    id: UUID,
) -> Stream:
    reconstruction = await session.get(Reconstruction, id)
    if reconstruction is None:
        raise NotFoundException(f"Reconstruction with id {id} not found")

    if reconstruction.status != ReconstructionStatus.SUCCEEDED:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT,
            detail=f"Reconstruction with id {id} is in state {reconstruction.status.value};"
            " only succeeded reconstructions can be exported",
        )

    manifest = ReconstructionTarManifest(reconstruction=reconstruction_to_dto(reconstruction))
    metadata_bytes = manifest.model_dump_json().encode("utf-8")

    return Stream(
        iter_reconstruction_tar(id, metadata_bytes),
        media_type="application/x-tar",
        headers={"Content-Disposition": f'attachment; filename="reconstruction-{id}.tar"'},
    )


@post("/tar", operation_class=MultipartRequestOperation)
async def import_reconstruction_tar(
    session: AsyncSession,
    data: Annotated[ReconstructionTarUploadRequest, Body(media_type=RequestEncodingType.MULTI_PART)],
    allow_missing_capture_session: Annotated[
        bool,
        Parameter(
            description="Import the tar as a standalone map when the capture session it names is not on this backend"
        ),
    ] = False,
) -> ReconstructionReadWithQueue:
    fileobj = cast(BinaryIO, data.data.file)
    fileobj.seek(0)
    metadata_bytes = next(
        (member.read() for name, member in iter_tar_file_members(fileobj) if name == METADATA_MEMBER), None
    )
    if metadata_bytes is None:
        raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_ENTITY, detail=f"{METADATA_MEMBER} not found in tar")

    try:
        manifest = ReconstructionTarManifest.model_validate_json(metadata_bytes)
    except ValidationError as error:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_ENTITY, detail=f"Malformed tar metadata: {error}"
        ) from error

    if manifest.tar_version != TAR_VERSION:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Unsupported tar_version {manifest.tar_version}; expected {TAR_VERSION}",
        )

    reconstruction = manifest.reconstruction
    reconstruction_id = reconstruction.id

    existing = await session.get(Reconstruction, reconstruction_id)
    if existing is not None:
        raise HTTPException(
            status_code=HTTP_409_CONFLICT, detail=f"Reconstruction with id {reconstruction_id} already exists"
        )

    # Refuse a missing capture unless the caller allows a standalone import
    capture_session_row = await session.get(CaptureSession, reconstruction.capture_session_id)
    if capture_session_row is None and not allow_missing_capture_session:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                f"Tar names capture session {reconstruction.capture_session_id}, which is not on this backend,"
                " so import the capture first or pass allow_missing_capture_session=true to import standalone"
            ),
        )

    # Upload the artifacts before inserting the rows
    prefix = f"{reconstruction_id}/"
    fileobj.seek(0)
    for name, member in iter_tar_file_members(fileobj):
        if name == METADATA_MEMBER:
            continue

        upload_fileobj(
            s3_client,
            settings.reconstructions_bucket,
            f"{prefix}{name}",
            cast(BinaryIO, member),
            "application/octet-stream",
        )

    standalone = capture_session_row is None
    import_name = (data.data.filename or str(reconstruction_id)).removesuffix(".tar")
    inserted = False
    try:
        if capture_session_row is None:
            # Synthesize a stand-in capture session
            capture_session_row = capture_session_from_dto(
                CaptureSessionCreate(name=import_name, device_type=DeviceType.ZED)
            )
            session.add(capture_session_row)
            await session.flush()

        reconstruction_row = reconstruction_from_dto(
            ReconstructionCreate(id=reconstruction_id, capture_session_id=capture_session_row.id)
        )
        reconstruction_row.status = ReconstructionStatus.SUCCEEDED
        reconstruction_row.manifest = reconstruction.manifest
        reconstruction_row.manifest_version = reconstruction.manifest_version
        session.add(reconstruction_row)
        await session.flush()

        if standalone:
            # Synthesize an identity-pose map
            map_row = localization_map_from_dto(
                LocalizationMapCreate(
                    reconstruction_id=reconstruction_id,
                    name=import_name,
                    position_x=0.0,
                    position_y=0.0,
                    position_z=0.0,
                    rotation_x=0.0,
                    rotation_y=0.0,
                    rotation_z=0.0,
                    rotation_w=1.0,
                    color=0,
                )
            )
            session.add(map_row)
            await session.flush()
            await sync_camera_positions(session, map_row)
        inserted = True
    finally:
        if not inserted:
            delete_prefix(s3_client, settings.reconstructions_bucket, prefix)

    result = await session.execute(select_reconstructions_with_queue().where(Reconstruction.id == reconstruction_id))
    return to_reconstruction_with_queue(*result.one())


def select_reconstructions_with_queue() -> Select[QueuedReconstructionRow]:
    queued = (
        select(
            Reconstruction.id.label("id"),
            func.row_number().over(order_by=Reconstruction.created_at).label("position"),
            func.count().over().label("depth"),
        )
        .where(Reconstruction.status == ReconstructionStatus.QUEUED)
        .cte("queued")
    )
    stmt = select(Reconstruction, queued.c.position, queued.c.depth).outerjoin(queued, queued.c.id == Reconstruction.id)
    return cast("Select[QueuedReconstructionRow]", stmt)


def to_reconstruction_with_queue(
    row: Reconstruction,
    queue_position: int | None,
    queue_depth: int | None,
    scheduler_blocked: bool | None = None,
) -> ReconstructionReadWithQueue:
    base = reconstruction_to_dto(row)
    return ReconstructionReadWithQueue(
        **base.model_dump(),
        queue_position=queue_position,
        queue_depth=queue_depth,
        scheduler_blocked=scheduler_blocked,
    )


def queued_row_blocked(row: Reconstruction, schedulable: bool) -> bool | None:
    # Only queued rows carry the blocked flag; every other status reports None
    if row.status != ReconstructionStatus.QUEUED:
        return None
    return not schedulable


async def fetch_reconstruction_status(session: AsyncSession, id: UUID) -> ReconstructionStatus:
    row = await session.get(Reconstruction, id)

    if not row:
        raise NotFoundException(f"Reconstruction with id {id} not found")
    return row.status


def raise_transition_refusal(error: ApiException, id: UUID, generic_detail: str) -> NoReturn:
    status = error.status
    if status == 404:
        raise NotFoundException(f"Reconstruction with id {id} not found") from error
    if status == 409:
        body = error.body
        try:
            parsed_detail = LeaseRefusalBody.model_validate_json(body).detail if body is not None else None
        except ValidationError:
            parsed_detail = None
        detail = parsed_detail if parsed_detail is not None else generic_detail
        raise HTTPException(status_code=HTTP_409_CONFLICT, detail=detail) from error
    raise HTTPException(status_code=HTTP_503_SERVICE_UNAVAILABLE, detail=ARBITER_UNREACHABLE_DETAIL) from error


# Stream the members without buffering and run after the request transaction closes
def iter_reconstruction_tar(reconstruction_id: UUID, metadata_bytes: bytes) -> Iterator[bytes]:
    prefix = f"{reconstruction_id}/"

    yield from _tar_member(METADATA_MEMBER, len(metadata_bytes), [metadata_bytes])

    for key, size in list_objects(s3_client, settings.reconstructions_bucket, prefix):
        relative = key[len(prefix) :]
        if not relative or relative == DATABASE_ARTIFACT or relative.startswith(SHARD_ARTIFACT_PREFIX):
            continue

        body = get_object(s3_client, settings.reconstructions_bucket, key)["Body"]
        yield from _tar_member(relative, size, body.iter_chunks(ARTIFACT_CHUNK))

    yield b"\x00" * (TAR_BLOCK * 2)


def _tar_member(name: str, size: int, chunks: Iterable[bytes]) -> Iterator[bytes]:
    info = tarfile.TarInfo(name)
    info.size = size
    info.mtime = 0

    yield info.tobuf(format=tarfile.GNU_FORMAT)
    yield from chunks

    remainder = size % TAR_BLOCK
    if remainder:
        yield b"\x00" * (TAR_BLOCK - remainder)


s3_client = create_s3_client(
    s3_endpoint_url=settings.s3_endpoint_url,
    s3_access_key=settings.s3_access_key,
    s3_secret_key=settings.s3_secret_key,
)


router = Router(
    "/reconstructions",
    tags=["Reconstructions"],
    dependencies={"session": Provide(get_session)},
    route_handlers=[
        create_reconstruction,
        delete_reconstruction,
        get_reconstructions,
        get_reconstruction,
        get_reconstruction_localization_map,
        pause_reconstruction,
        resume_reconstruction,
        get_reconstruction_points,
        get_reconstruction_frame_poses,
        get_reconstruction_metrics,
        export_reconstruction_tar,
        import_reconstruction_tar,
    ],
)
