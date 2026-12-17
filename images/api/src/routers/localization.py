from collections.abc import Callable
from logging import getLogger
from typing import Annotated
from uuid import UUID

from placeframe_common.multipart_requests import (
    MultipartRequestModel,
    MultipartRequestOperation,
    multipart_json,
    multipart_json_list,
)
from placeframe_core.axis_convention import AxisConvention
from placeframe_core.camera_config import CameraConfig
from placeframe_core.localization_metrics import CalibrationEstimate, DiagnosticLevel, LocalizationMetrics
from placeframe_core.transform import Float3, Float4, Transform
from datamodels.public_tables import Reconstruction
from litestar import Router, get, post
from litestar.datastructures import UploadFile
from litestar.di import Provide
from litestar.enums import RequestEncodingType
from litestar.exceptions import HTTPException
from litestar.params import Body
from litestar.status_codes import HTTP_422_UNPROCESSABLE_ENTITY, HTTP_503_SERVICE_UNAVAILABLE
from placeframe_localizer_client import ApiClient, ApiException, Configuration
from placeframe_localizer_client.api.default_api import DefaultApi
from placeframe_localizer_client.models.axis_convention import AxisConvention as LocalizerAxisConvention
from placeframe_localizer_client.models.calibration_estimate import (
    CalibrationEstimate as LocalizerCalibrationEstimate,
)
from placeframe_localizer_client.models.camera_config import CameraConfig as LocalizerCameraConfig
from placeframe_localizer_client.models.diagnostic_level import DiagnosticLevel as LocalizerDiagnosticLevel
from placeframe_localizer_client.models.reconstruction_metrics import (
    ReconstructionMetrics as LocalizerReconstructionMetrics,
)
from placeframe_localizer_client.models.transform import Transform as LocalizerTransform
from httpx import AsyncClient, HTTPError
from pydantic import BaseModel, BeforeValidator, Json, ValidationError, WrapValidator
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..database import get_session
from ..settings import get_settings
from .localization_maps import fetch_localization_maps

logger = getLogger(__name__)

UNAVAILABLE_DETAIL = "Localization unavailable"

# Encode the localizer's 262144-byte decoded bundle cap as base64 without padding
STATE_BUNDLE_MAX_BASE64_CHARS = 349526


def _lenient_calibration_estimate(
    value: str | list[str], handler: Callable[[str | list[str]], CalibrationEstimate | None]
) -> CalibrationEstimate | None:
    try:
        estimate = handler(value)
    except ValidationError:
        logger.info("the echoed calibration estimate failed validation so the api forwards no estimate")
        return None
    return estimate


class LocalizationRequest(MultipartRequestModel):
    map_ids: Annotated[Json[list[UUID]], BeforeValidator(multipart_json_list)]
    camera_config: Annotated[Json[CameraConfig], BeforeValidator(multipart_json)]
    axis_convention: AxisConvention
    vio_pose: Annotated[Json[Transform | None], BeforeValidator(multipart_json)] = None
    state_bundle: str | None = None
    calibration_estimate: Annotated[
        Json[CalibrationEstimate | None], BeforeValidator(multipart_json), WrapValidator(_lenient_calibration_estimate)
    ] = None
    diagnostics: DiagnosticLevel | None = None
    retrieval_top_k: int | None = None
    ransac_threshold: float | None = None
    image: UploadFile


class MapLocalization(BaseModel):
    id: UUID
    camera_from_map_transform: Transform | None = None
    map_transform: Transform | None = None
    metrics: LocalizationMetrics | None = None
    state_bundle: str
    calibration_estimate: CalibrationEstimate | None = None


class LocalizerAddress(BaseModel):
    address: str | None
    retry_after_seconds: int | None


@post("/", operation_class=MultipartRequestOperation)
async def localize_image(
    session: AsyncSession, data: Annotated[LocalizationRequest, Body(media_type=RequestEncodingType.MULTI_PART)]
) -> list[MapLocalization]:
    if data.state_bundle is not None and len(data.state_bundle) > STATE_BUNDLE_MAX_BASE64_CHARS:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"the state bundle exceeds {STATE_BUNDLE_MAX_BASE64_CHARS} base64 characters",
        )

    reconstruction_id_to_map_id = {
        map.reconstruction_id: map for map in await fetch_localization_maps(session, data.map_ids)
    }
    manifest_rows = (
        await session.execute(
            select(Reconstruction.id, Reconstruction.manifest).where(
                Reconstruction.id.in_(reconstruction_id_to_map_id.keys())
            )
        )
    ).all()
    image = await data.image.read()
    localizer_address = await resolve_localizer_address()

    async with ApiClient(Configuration(host=localizer_address)) as api_client:
        try:
            localizations = await DefaultApi(api_client).localize_image(
                reconstruction_ids=list(reconstruction_id_to_map_id.keys()),
                metrics={
                    str(row_id): LocalizerReconstructionMetrics.model_validate(manifest["metrics"])
                    for row_id, manifest in manifest_rows
                },
                camera_config=LocalizerCameraConfig.model_validate(data.camera_config.model_dump()),
                axis_convention=LocalizerAxisConvention(data.axis_convention.value),
                image=image,
                vio_pose=(
                    LocalizerTransform.model_validate(data.vio_pose.model_dump()) if data.vio_pose is not None else None
                ),
                state_bundle=data.state_bundle,
                calibration_estimate=(
                    LocalizerCalibrationEstimate.model_validate(data.calibration_estimate.model_dump())
                    if data.calibration_estimate is not None
                    else None
                ),
                diagnostics=(
                    LocalizerDiagnosticLevel(data.diagnostics.value) if data.diagnostics is not None else None
                ),
                retrieval_top_k=data.retrieval_top_k,
                ransac_threshold=data.ransac_threshold,
            )
        except ApiException as e:
            status = e.status
            if status == 422:
                raise HTTPException(status_code=HTTP_422_UNPROCESSABLE_ENTITY) from e
            raise HTTPException(status_code=HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE_DETAIL) from e

        map_localizations: list[MapLocalization] = []
        for localization in localizations:
            localization_map = reconstruction_id_to_map_id[localization.id]
            metrics = (
                LocalizationMetrics.model_validate(localization.metrics.model_dump())
                if localization.metrics is not None
                else None
            )
            calibration_estimate = (
                CalibrationEstimate.model_validate(localization.calibration_estimate.model_dump())
                if localization.calibration_estimate is not None
                else None
            )

            # Null both api transforms because no pose exists to compose
            if localization.transform is None:
                map_localizations.append(
                    MapLocalization(
                        id=localization_map.id,
                        metrics=metrics,
                        state_bundle=localization.state_bundle,
                        calibration_estimate=calibration_estimate,
                    )
                )
                continue

            map_localizations.append(
                MapLocalization(
                    id=localization_map.id,
                    camera_from_map_transform=Transform.model_validate(localization.transform.model_dump()),
                    map_transform=Transform(
                        translation=Float3(
                            x=localization_map.position_x,
                            y=localization_map.position_y,
                            z=localization_map.position_z,
                        ),
                        rotation=Float4(
                            x=localization_map.rotation_x,
                            y=localization_map.rotation_y,
                            z=localization_map.rotation_z,
                            w=localization_map.rotation_w,
                        ),
                    ),
                    metrics=metrics,
                    state_bundle=localization.state_bundle,
                    calibration_estimate=calibration_estimate,
                )
            )

        return map_localizations


@get("/version")
async def get_localizer_version() -> str:
    async with ApiClient(Configuration(host=await resolve_localizer_address())) as api_client:
        return await DefaultApi(api_client).get_localizer_version()


async def resolve_localizer_address() -> str:
    # Query the router for the localizer address only when the router manages the GPU slot
    settings = get_settings()
    if not settings.localizer_router_managed:
        # Return the router address unchanged because unmanaged modes keep the localizer always on
        return str(settings.localizer_router_address)

    try:
        async with AsyncClient() as http:
            response = await http.get(f"{settings.localizer_router_address}/localizer-address")
            response.raise_for_status()
    except HTTPError as e:
        raise HTTPException(status_code=HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE_DETAIL) from e

    result = LocalizerAddress.model_validate(response.json())

    # If no localizer is running
    if result.address is None:
        # An absent retry hint means localization is pinned out: no replica is coming, and
        # only an operator policy change fixes it, so the 503 carries no Retry-After
        if result.retry_after_seconds is None:
            raise HTTPException(status_code=HTTP_503_SERVICE_UNAVAILABLE, detail=UNAVAILABLE_DETAIL)
        # Echo the orchestrator's warm-up hint in the Retry-After header
        raise HTTPException(
            status_code=HTTP_503_SERVICE_UNAVAILABLE,
            detail=UNAVAILABLE_DETAIL,
            headers={"Retry-After": str(result.retry_after_seconds)},
        )
    return result.address


router = Router(
    "/localize",
    tags=["Localization"],
    dependencies={"session": Provide(get_session)},
    route_handlers=[localize_image, get_localizer_version],
)
