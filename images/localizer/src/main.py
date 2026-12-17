from __future__ import annotations

import logging
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from os import environ
from pathlib import Path
from threading import Lock
from typing import Annotated
from uuid import UUID

from placeframe_common.boto_clients import create_s3_client
from placeframe_common.litestar import create_litestar_app
from placeframe_common.multipart_requests import (
    MultipartRequestModel,
    MultipartRequestOperation,
    multipart_json,
    multipart_json_list,
)
from placeframe_core.axis_convention import AxisConvention
from placeframe_core.calibration import CalibrationArtifact
from placeframe_core.camera_config import CameraConfig
from placeframe_core.localization_metrics import CalibrationEstimate, DiagnosticLevel, LocalizationMetrics
from placeframe_core.reconstruction_metrics import ReconstructionMetrics
from placeframe_core.transform import Transform
from litestar import get, post
from litestar.datastructures import UploadFile
from litestar.enums import RequestEncodingType
from litestar.exceptions import HTTPException
from litestar.openapi.config import OpenAPIConfig
from litestar.openapi.spec import Server
from litestar.params import Body
from litestar.status_codes import HTTP_422_UNPROCESSABLE_ENTITY
from pydantic import BeforeValidator, Json, ValidationError, WrapValidator

from .map import Map, load_map
from .schemas import LoadState, Localization
from .settings import get_settings
from .state import decode_bundle, encode_seed, encode_state

logger = logging.getLogger(__name__)

RECONSTRUCTIONS_DIR = Path("/tmp/reconstructions")
CALIBRATION_GLOBAL_PATH = Path("/etc/placeframe/calibration/global.json")


_executor = ThreadPoolExecutor(max_workers=2)
_load_lock = Lock()
_load_state: dict[UUID, LoadState] = {}
_load_error: dict[UUID, str] = {}
_maps: dict[UUID, Map] = {}
pipeline_version: str = ""
calibration: CalibrationArtifact | None = None

settings = get_settings()
s3_client = create_s3_client(
    s3_endpoint_url=settings.s3_endpoint_url,
    s3_access_key=settings.s3_access_key,
    s3_secret_key=settings.s3_secret_key,
)


def _lenient_calibration_estimate(
    value: str | list[str], handler: Callable[[str | list[str]], CalibrationEstimate | None]
) -> CalibrationEstimate | None:
    try:
        estimate = handler(value)
    except ValidationError:
        logger.info("the echoed calibration estimate failed validation so the localizer treats it as no estimate")
        return None

    if estimate is None:
        return None

    return estimate.model_copy(update={"sample_count": min(max(estimate.sample_count, 0), 10**9)})


class LocalizationRequest(MultipartRequestModel):
    reconstruction_ids: Annotated[Json[list[UUID]], BeforeValidator(multipart_json_list)]
    metrics: Annotated[Json[dict[UUID, ReconstructionMetrics]], BeforeValidator(multipart_json)]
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


@post("/localization", operation_class=MultipartRequestOperation)
async def localize_image(
    data: Annotated[LocalizationRequest, Body(media_type=RequestEncodingType.MULTI_PART)],
) -> list[Localization]:
    if environ.get("CODEGEN"):
        raise

    # Import here to avoid importing torch during codegen
    from .localize import localize_frame, localize_image_against_reconstruction

    assert calibration is not None  # CODEGEN-guarded; runtime always has it

    # Refuse tracked requests that do not name exactly one reconstruction
    if data.vio_pose is not None and len(data.reconstruction_ids) != 1:
        raise HTTPException(
            status_code=HTTP_422_UNPROCESSABLE_ENTITY,
            detail="the tracked path accepts exactly one reconstruction id",
        )

    image = await data.image.read()

    localizations: list[Localization] = []

    for id in data.reconstruction_ids:
        if id not in _maps:
            _maps[id] = load_map(id, s3_client, settings.reconstructions_bucket, RECONSTRUCTIONS_DIR, data.metrics[id])

        # Route pose-carrying requests to the tracked path
        if data.vio_pose is not None:
            bundle = decode_bundle(data.state_bundle, id, settings)

            winner, metrics, updated_bundle, estimate = localize_frame(
                _maps[id],
                data.camera_config,
                data.axis_convention,
                image,
                data.vio_pose,
                bundle,
                pipeline_version,
                calibration,
            )

            localizations.append(
                Localization(
                    id=id,
                    transform=winner,
                    metrics=_diagnostics_stripped(metrics, data.diagnostics),
                    state_bundle=encode_state(updated_bundle, settings),
                    calibration_estimate=estimate if estimate is not None else data.calibration_estimate,
                )
            )
            continue

        transform, metrics = localize_image_against_reconstruction(
            _maps[id],
            data.camera_config,
            data.axis_convention,
            image,
            data.retrieval_top_k,
            data.ransac_threshold,
            pipeline_version,
            calibration,
        )

        # Return a null entry without metrics because no pose exists
        if transform is None or metrics is None:
            localizations.append(
                Localization(
                    id=id, state_bundle=encode_seed(id, settings), calibration_estimate=data.calibration_estimate
                )
            )
            continue

        # Return a null entry with the metrics because the gate refused the solved pose
        if metrics.confidence_loose < calibration.loose_min or metrics.confidence_tight < calibration.tight_min:
            localizations.append(
                Localization(
                    id=id,
                    metrics=_diagnostics_stripped(metrics, data.diagnostics),
                    state_bundle=encode_seed(id, settings),
                    calibration_estimate=data.calibration_estimate,
                )
            )
            continue

        localizations.append(
            Localization(
                id=id,
                transform=transform,
                metrics=_diagnostics_stripped(metrics, data.diagnostics),
                state_bundle=encode_seed(id, settings),
                calibration_estimate=data.calibration_estimate,
            )
        )

    return localizations


@get("/version")
async def get_localizer_version() -> str:
    return pipeline_version


def _diagnostics_stripped(
    metrics: LocalizationMetrics | None, level: DiagnosticLevel | None
) -> LocalizationMetrics | None:
    if metrics is None:
        return None

    if level == DiagnosticLevel.FULL:
        return metrics

    if level == DiagnosticLevel.SUMMARY:
        return metrics.model_copy(update={"measurement_covariance": None, "pnp_covariance": None})

    return metrics.model_copy(
        update={
            "measurement_covariance": None,
            "pnp_covariance": None,
            "hypothesis_count": None,
            "hypothesis_probability": None,
        }
    )


openapi_config = OpenAPIConfig("Localizer", "0.1.0", servers=[Server(url="http://localhost:8000")])

app = create_litestar_app([localize_image, get_localizer_version], openapi_config, service_name="localizer")

if not environ.get("CODEGEN"):
    from placeframe_core.calibration import load_global_calibration
    from . import localize

    localize.load_models()
    pipeline_version = environ["LOCALIZER_SHA"]
    calibration = load_global_calibration(CALIBRATION_GLOBAL_PATH, pipeline_version)
    logger.info("Loaded global calibration (pipeline_version=%s…)", pipeline_version[:12])
