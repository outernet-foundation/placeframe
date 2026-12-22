from __future__ import annotations

from logging import getLogger
from urllib.parse import urlsplit, urlunsplit

from litestar import get, patch
from litestar.exceptions import HTTPException
from litestar.openapi.config import OpenAPIConfig
from litestar.openapi.spec import Server
from placeframe_common.litestar import create_litestar_app
from pydantic import BaseModel

from .compose import LOCALIZER, RECONSTRUCTOR
from .orchestrator import (
    OrchestratorState,
    Policy,
    localization_available,
    reconstruction_available,
    start,
    state_or_raise,
)
from .settings import (
    IDLE_WINDOW_FLOOR_S,
    PIN_FLOOR,
    POLL_INTERVAL_FLOOR_S,
)

logger = getLogger(__name__)

openapi_config = OpenAPIConfig(
    "Placeframe GPU Orchestrator",
    "0.1.0",
    servers=[Server(url="http://gpu-orchestrator:8000")],
)


class StateReport(BaseModel):
    running_localizers: int
    running_reconstructors: int
    healthy_localizers: int
    desired_localizers: int
    desired_reconstructors: int
    localization_demand_active: bool
    reconstruction_demand_active: bool
    queued: int
    in_flight: int
    localization_available: bool
    reconstruction_available: bool
    gpu_slots: int
    pinned_localizers: int
    pinned_reconstructors: int
    idle_window_seconds: int
    poll_interval_seconds: int
    last_pass_at: str | None


class LocalizerAddressResponse(BaseModel):
    address: str | None
    retry_after_seconds: int | None


class PolicyUpdate(BaseModel):
    idle_window_seconds: int | None = None
    poll_interval_seconds: int | None = None
    pinned_localizers: int | None = None
    pinned_reconstructors: int | None = None


class PolicyResponse(BaseModel):
    gpu_slots: int
    pinned_localizers: int
    pinned_reconstructors: int
    idle_window_seconds: int
    poll_interval_seconds: int


@get("/localizer-address")
async def get_localizer_address() -> LocalizerAddressResponse:
    state = state_or_raise()
    state.heartbeat_at = state.clock()
    state.poke.set()
    address = localizer_address(state)
    if address is not None:
        return LocalizerAddressResponse(address=address, retry_after_seconds=0)
    # A null answer with no retry hint means localization is pinned out and only an operator
    # change can fix it; with a hint it means a replica is switching in
    if not localization_available(state):
        return LocalizerAddressResponse(address=None, retry_after_seconds=None)
    return LocalizerAddressResponse(address=None, retry_after_seconds=state.retry_after_s)


@get("/state")
async def get_state() -> StateReport:
    state = state_or_raise()
    return StateReport(
        running_localizers=sum(1 for container in state.containers.get(LOCALIZER, []) if container.status == "running"),
        running_reconstructors=sum(
            1 for container in state.containers.get(RECONSTRUCTOR, []) if container.status == "running"
        ),
        healthy_localizers=len(state.healthy_localizers),
        desired_localizers=state.desired_localizers,
        desired_reconstructors=state.desired_reconstructors,
        localization_demand_active=state.clock() - state.heartbeat_at <= state.policy.idle_window_seconds,
        reconstruction_demand_active=state.queue.queued > 0 or state.queue.in_flight > 0,
        queued=state.queue.queued,
        in_flight=state.queue.in_flight,
        localization_available=localization_available(state),
        reconstruction_available=reconstruction_available(state),
        **policy_wire(state.policy),
        last_pass_at=state.last_pass_at,
    )


@patch("/policy")
async def patch_policy(data: PolicyUpdate) -> PolicyResponse:
    state = state_or_raise()
    if data.idle_window_seconds is not None and data.idle_window_seconds < IDLE_WINDOW_FLOOR_S:
        raise HTTPException(status_code=400, detail=f"idle_window_seconds must be at least {IDLE_WINDOW_FLOOR_S}")
    if data.poll_interval_seconds is not None and data.poll_interval_seconds < POLL_INTERVAL_FLOOR_S:
        raise HTTPException(status_code=400, detail=f"poll_interval_seconds must be at least {POLL_INTERVAL_FLOOR_S}")
    if data.pinned_localizers is not None and data.pinned_localizers < PIN_FLOOR:
        raise HTTPException(status_code=400, detail=f"pinned_localizers must be at least {PIN_FLOOR}")
    if data.pinned_reconstructors is not None and data.pinned_reconstructors < PIN_FLOOR:
        raise HTTPException(status_code=400, detail=f"pinned_reconstructors must be at least {PIN_FLOOR}")

    pinned_localizers = data.pinned_localizers if data.pinned_localizers is not None else state.policy.pinned_localizers
    pinned_reconstructors = (
        data.pinned_reconstructors if data.pinned_reconstructors is not None else state.policy.pinned_reconstructors
    )
    if pinned_localizers + pinned_reconstructors > state.policy.gpu_slots:
        raise HTTPException(
            status_code=400,
            detail=(
                f"pinned_localizers={pinned_localizers} plus pinned_reconstructors={pinned_reconstructors} "
                f"exceeds gpu_slots={state.policy.gpu_slots}"
            ),
        )

    idle_window_seconds = (
        data.idle_window_seconds if data.idle_window_seconds is not None else state.policy.idle_window_seconds
    )
    poll_interval_seconds = (
        data.poll_interval_seconds if data.poll_interval_seconds is not None else state.policy.poll_interval_seconds
    )

    if idle_window_seconds != state.policy.idle_window_seconds:
        logger.info("idle window old=%ds new=%ds", state.policy.idle_window_seconds, idle_window_seconds)
    if poll_interval_seconds != state.policy.poll_interval_seconds:
        logger.info("poll interval old=%ds new=%ds", state.policy.poll_interval_seconds, poll_interval_seconds)
    if pinned_localizers != state.policy.pinned_localizers:
        logger.info("pinned localizers old=%d new=%d", state.policy.pinned_localizers, pinned_localizers)
    if pinned_reconstructors != state.policy.pinned_reconstructors:
        logger.info(
            "pinned reconstructors old=%d new=%d",
            state.policy.pinned_reconstructors,
            pinned_reconstructors,
        )

    # If the applied pins strand queued work behind a full-card pin, say so at the write site
    if pinned_localizers == state.policy.gpu_slots and state.queue.queued + state.queue.in_flight > 0:
        logger.error(
            "pinning all %d slots to the localizer strands %d queued jobs, PATCH /policy to release a pin",
            state.policy.gpu_slots,
            state.queue.queued + state.queue.in_flight,
        )

    state.policy = Policy(
        gpu_slots=state.policy.gpu_slots,
        pinned_localizers=pinned_localizers,
        pinned_reconstructors=pinned_reconstructors,
        idle_window_seconds=idle_window_seconds,
        poll_interval_seconds=poll_interval_seconds,
    )
    return PolicyResponse(**policy_wire(state.policy))


def localizer_address(state: OrchestratorState) -> str | None:
    # Answer one specific healthy replica from the pass's cached observation, rotating among them
    healthy = state.healthy_localizers
    if not healthy:
        return None
    container = healthy[state.address_rotation % len(healthy)]
    state.address_rotation += 1
    parts = urlsplit(state.localizer_url)
    authority = container.name if parts.port is None else f"{container.name}:{parts.port}"
    return urlunsplit((parts.scheme, authority, parts.path, parts.query, parts.fragment))


def policy_wire(source: Policy, prefix: str = "") -> dict[str, int]:
    return {f"{prefix}{field}": value for field, value in vars(source).items()}


app = create_litestar_app(
    [get_localizer_address, get_state, patch_policy], openapi_config, service_name="gpu-orchestrator"
)
app.on_startup.append(start)
