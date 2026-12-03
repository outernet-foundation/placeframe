from __future__ import annotations

from asyncio import create_task, to_thread
from logging import getLogger

from docker import DockerClient, from_env
from litestar import Litestar, get, patch
from litestar.exceptions import HTTPException
from litestar.openapi.config import OpenAPIConfig
from litestar.openapi.spec import Server
from placeframe_common.litestar import create_litestar_app
from placeframe_common.logging_config import configure_logging
from placeframe_lease_server_client import ApiClient, Configuration, DefaultApi
from pydantic import BaseModel

from .orchestrator import (
    LOCALIZER,
    MANAGED_SERVICES,
    RECONSTRUCTOR,
    OrchestratorState,
    healthy_localizer_containers,
    instances_by_service,
    localizer_address,
    localization_demand_active,
    make_state,
    reconstruction_demand_active,
    run_forever,
    running_counts,
)
from .settings import (
    GPU_SLOTS_FLOOR,
    IDLE_WINDOW_FLOOR_S,
    POLL_INTERVAL_FLOOR_S,
    PROVISION_FLOOR,
    Settings,
)

configure_logging("gpu-orchestrator")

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
    effective_slots: int
    boot_gpu_slots: int
    boot_localizer_provision: int
    boot_reconstructor_provision: int
    boot_idle_window_seconds: int
    boot_poll_interval_seconds: int
    gpu_slots: int
    localizer_provision: int
    reconstructor_provision: int
    idle_window_seconds: int
    poll_interval_seconds: int
    last_pass_at: str | None


class LocalizerAddressResponse(BaseModel):
    address: str | None
    retry_after_seconds: int


class PolicyUpdate(BaseModel):
    idle_window_seconds: int | None = None
    poll_interval_seconds: int | None = None
    gpu_slots: int | None = None
    localizer_provision: int | None = None
    reconstructor_provision: int | None = None


class PolicyResponse(BaseModel):
    idle_window_seconds: int
    poll_interval_seconds: int
    gpu_slots: int
    localizer_provision: int
    reconstructor_provision: int


@get("/localizer-address")
async def get_localizer_address() -> LocalizerAddressResponse:
    state = _state_or_raise()
    state.heartbeat_at = state.clock()
    state.poke.set()
    address = await to_thread(localizer_address, state)
    return LocalizerAddressResponse(
        address=address,
        retry_after_seconds=0 if address is not None else state.retry_after_s,
    )


@get("/state")
async def get_state() -> StateReport:
    state = _state_or_raise()
    running = await to_thread(running_counts, state)
    healthy = await to_thread(healthy_localizer_containers, state)
    return StateReport(
        running_localizers=running[LOCALIZER],
        running_reconstructors=running[RECONSTRUCTOR],
        healthy_localizers=len(healthy),
        desired_localizers=state.desired_local,
        desired_reconstructors=state.desired_recon,
        localization_demand_active=localization_demand_active(state),
        reconstruction_demand_active=reconstruction_demand_active(state),
        queued=state.queue_sample.queued,
        in_flight=state.queue_sample.in_flight,
        effective_slots=state.effective_slots,
        boot_gpu_slots=state.boot_gpu_slots,
        boot_localizer_provision=state.boot_localizer_provision,
        boot_reconstructor_provision=state.boot_reconstructor_provision,
        boot_idle_window_seconds=state.boot_idle_window_s,
        boot_poll_interval_seconds=state.boot_poll_interval_s,
        gpu_slots=state.gpu_slots,
        localizer_provision=state.localizer_provision,
        reconstructor_provision=state.reconstructor_provision,
        idle_window_seconds=state.idle_window_s,
        poll_interval_seconds=state.poll_interval_s,
        last_pass_at=state.last_pass_at,
    )


@patch("/policy", sync_to_thread=False)
def patch_policy(data: PolicyUpdate) -> PolicyResponse:
    state = _state_or_raise()
    if data.idle_window_seconds is not None and data.idle_window_seconds < IDLE_WINDOW_FLOOR_S:
        raise HTTPException(status_code=400, detail=f"idle_window_seconds must be at least {IDLE_WINDOW_FLOOR_S}")
    if data.poll_interval_seconds is not None and data.poll_interval_seconds < POLL_INTERVAL_FLOOR_S:
        raise HTTPException(status_code=400, detail=f"poll_interval_seconds must be at least {POLL_INTERVAL_FLOOR_S}")
    if data.gpu_slots is not None and data.gpu_slots < GPU_SLOTS_FLOOR:
        raise HTTPException(status_code=400, detail=f"gpu_slots must be at least {GPU_SLOTS_FLOOR}")

    gpu_slots = data.gpu_slots if data.gpu_slots is not None else state.gpu_slots
    if gpu_slots > state.boot_gpu_slots:
        logger.error(
            "PATCH gpu_slots=%d above boot gpu_slots=%d, clamping to the boot value, raising K cannot create instances",
            gpu_slots,
            state.boot_gpu_slots,
        )
        gpu_slots = state.boot_gpu_slots

    localizer_provision = (
        data.localizer_provision if data.localizer_provision is not None else state.localizer_provision
    )
    localizer_provision = min(max(localizer_provision, PROVISION_FLOOR), gpu_slots)
    reconstructor_provision = (
        data.reconstructor_provision if data.reconstructor_provision is not None else state.reconstructor_provision
    )
    reconstructor_provision = min(max(reconstructor_provision, PROVISION_FLOOR), gpu_slots)
    idle_window_s = data.idle_window_seconds if data.idle_window_seconds is not None else state.idle_window_s
    poll_interval_s = data.poll_interval_seconds if data.poll_interval_seconds is not None else state.poll_interval_s

    if idle_window_s != state.idle_window_s:
        logger.info("idle window old=%ds new=%ds", state.idle_window_s, idle_window_s)
        state.idle_window_s = idle_window_s
    if poll_interval_s != state.poll_interval_s:
        logger.info("poll interval old=%ds new=%ds", state.poll_interval_s, poll_interval_s)
        state.poll_interval_s = poll_interval_s
    if gpu_slots != state.gpu_slots:
        logger.info("gpu slots old=%d new=%d", state.gpu_slots, gpu_slots)
        state.gpu_slots = gpu_slots
    if localizer_provision != state.localizer_provision:
        logger.info("localizer provision old=%d new=%d", state.localizer_provision, localizer_provision)
        state.localizer_provision = localizer_provision
    if reconstructor_provision != state.reconstructor_provision:
        logger.info("reconstructor provision old=%d new=%d", state.reconstructor_provision, reconstructor_provision)
        state.reconstructor_provision = reconstructor_provision

    return PolicyResponse(
        idle_window_seconds=state.idle_window_s,
        poll_interval_seconds=state.poll_interval_s,
        gpu_slots=state.gpu_slots,
        localizer_provision=state.localizer_provision,
        reconstructor_provision=state.reconstructor_provision,
    )


_state: OrchestratorState | None = None


def _state_or_raise() -> OrchestratorState:
    if _state is None:
        raise RuntimeError("gpu orchestrator is unconfigured, bootstrap must run first")
    return _state


async def bootstrap(app: Litestar) -> None:
    global _state
    settings = Settings.model_validate({})
    docker_client = await to_thread(from_env)
    await to_thread(require_managed_pair, docker_client, settings.compose_project)

    _state = make_state(
        docker=docker_client,
        compose_project=settings.compose_project,
        queue_api=DefaultApi(ApiClient(Configuration(host=str(settings.lease_server_url)))),
        localizer_url=settings.localizer_url,
        gpu_slots=settings.gpu_slots,
        localizer_provision=settings.localizer_provision,
        reconstructor_provision=settings.reconstructor_provision,
        retry_after_s=settings.retry_after_s,
        idle_window_s=settings.idle_window_s,
        poll_interval_s=settings.poll_interval_s,
    )
    app.state.reconcile_loop = create_task(run_forever(_state))


def require_managed_pair(client: DockerClient, project: str) -> None:
    # Validate the platform-injected project against the actuation targets
    instances = instances_by_service(client, project)
    for service_name in sorted(MANAGED_SERVICES):
        if not instances[service_name]:
            raise ValueError(f"no {service_name} container in compose project {project}, run boatyard up")


app = create_litestar_app([get_localizer_address, get_state, patch_policy], openapi_config, logging_config=None)
app.on_startup.append(bootstrap)
