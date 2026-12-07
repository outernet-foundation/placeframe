from __future__ import annotations

from logging import getLogger
from time import monotonic

from httpx import AsyncClient, HTTPError
from pydantic import BaseModel, ValidationError

from .settings import get_settings

AVAILABILITY_TTL_S = 10.0
AVAILABILITY_TIMEOUT_S = 5.0

logger = getLogger(__name__)


class OrchestratorAvailability(BaseModel):
    # Defaults keep an orchestrator built before the availability bits reading as schedulable
    localization_available: bool = True
    reconstruction_available: bool = True


availability_cache: tuple[float, bool] | None = None


async def reconstruction_schedulable() -> bool:
    # True unless the orchestrator holds every GPU slot pinned away from reconstruction
    settings = get_settings()
    if not settings.localizer_router_managed:
        # Unmanaged deployments have no orchestrator; activation is the platform's business
        return True

    global availability_cache
    now = monotonic()
    if availability_cache is not None and now - availability_cache[0] < AVAILABILITY_TTL_S:
        return availability_cache[1]

    try:
        async with AsyncClient() as http:
            response = await http.get(f"{settings.localizer_router_address}/state", timeout=AVAILABILITY_TIMEOUT_S)
            response.raise_for_status()
        schedulable = OrchestratorAvailability.model_validate(response.json()).reconstruction_available
    except (HTTPError, ValidationError):
        # The orchestrator is actuation-only, so workers keep draining the queue while it is
        # unreachable; an unread state reads as schedulable rather than blocked
        logger.info("orchestrator availability poll failed, reporting reconstruction schedulable")
        schedulable = True

    availability_cache = (now, schedulable)
    return schedulable
