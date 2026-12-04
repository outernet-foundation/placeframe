from __future__ import annotations

from asyncio import create_task, to_thread
from logging import getLogger

from docker import DockerClient, from_env
from httpx import AsyncClient
from litestar import Litestar, get, patch
from litestar.exceptions import HTTPException
from litestar.openapi.config import OpenAPIConfig
from litestar.openapi.spec import Server
from placeframe_common.litestar import create_litestar_app
from placeframe_common.logging_config import configure_logging
from pydantic import BaseModel

from .orchestrator import (
    LOCALIZER,
    MANAGED_SERVICES,
    QUEUE_POLL_TIMEOUT_S,
    RECONSTRUCTOR,
    BootState,
    Orchestrator,
    instances_by_service,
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


_orchestrator: Orchestrator | None = None


@get("/localizer-address")
async def get_localizer_address() -> LocalizerAddressResponse:
    orchestrator = _orchestrator_or_raise()
    orchestrator.record_heartbeat()
    address = await to_thread(orchestrator.localizer_address)
    return LocalizerAddressResponse(
        address=address,
        retry_after_seconds=0 if address is not None else orchestrator.state.retry_after_s,
    )


@get("/state")
async def get_state() -> StateReport:
    orchestrator = _orchestrator_or_raise()
    running_counts = await to_thread(orchestrator.running_counts)
    healthy_localizers = await to_thread(orchestrator.healthy_localizer_count)
    return StateReport(
        running_localizers=running_counts[LOCALIZER],
        running_reconstructors=running_counts[RECONSTRUCTOR],
        healthy_localizers=healthy_localizers,
        desired_localizers=orchestrator.desired_local,
        desired_reconstructors=orchestrator.desired_recon,
        localization_demand_active=orchestrator.localization_demand_active(),
        reconstruction_demand_active=orchestrator.reconstruction_demand_active(),
        queued=orchestrator.queue_sample.queued,
        in_flight=orchestrator.queue_sample.in_flight,
        effective_slots=orchestrator.effective_slots,
        boot_gpu_slots=orchestrator.boot_gpu_slots,
        boot_localizer_provision=orchestrator.boot_localizer_provision,
        boot_reconstructor_provision=orchestrator.boot_reconstructor_provision,
        boot_idle_window_seconds=orchestrator.boot_idle_window_s,
        boot_poll_interval_seconds=orchestrator.boot_poll_interval_s,
        gpu_slots=orchestrator.state.gpu_slots,
        localizer_provision=orchestrator.state.localizer_provision,
        reconstructor_provision=orchestrator.state.reconstructor_provision,
        idle_window_seconds=orchestrator.state.idle_window_s,
        poll_interval_seconds=orchestrator.state.poll_interval_s,
        last_pass_at=orchestrator.last_pass_at,
    )


@patch("/policy", sync_to_thread=False)
def patch_policy(data: PolicyUpdate) -> PolicyResponse:
    orchestrator = _orchestrator_or_raise()
    if data.idle_window_seconds is not None and data.idle_window_seconds < IDLE_WINDOW_FLOOR_S:
        raise HTTPException(status_code=400, detail=f"idle_window_seconds must be at least {IDLE_WINDOW_FLOOR_S}")
    if data.poll_interval_seconds is not None and data.poll_interval_seconds < POLL_INTERVAL_FLOOR_S:
        raise HTTPException(status_code=400, detail=f"poll_interval_seconds must be at least {POLL_INTERVAL_FLOOR_S}")
    if data.gpu_slots is not None and data.gpu_slots < GPU_SLOTS_FLOOR:
        raise HTTPException(status_code=400, detail=f"gpu_slots must be at least {GPU_SLOTS_FLOOR}")

    gpu_slots = data.gpu_slots if data.gpu_slots is not None else orchestrator.state.gpu_slots
    if gpu_slots > orchestrator.boot_gpu_slots:
        logger.error(
            "PATCH gpu_slots=%d above boot gpu_slots=%d, clamping to the boot value, raising K cannot create instances",
            gpu_slots,
            orchestrator.boot_gpu_slots,
        )
        gpu_slots = orchestrator.boot_gpu_slots

    localizer_provision = (
        data.localizer_provision if data.localizer_provision is not None else orchestrator.state.localizer_provision
    )
    localizer_provision = min(max(localizer_provision, PROVISION_FLOOR), gpu_slots)
    reconstructor_provision = (
        data.reconstructor_provision
        if data.reconstructor_provision is not None
        else orchestrator.state.reconstructor_provision
    )
    reconstructor_provision = min(max(reconstructor_provision, PROVISION_FLOOR), gpu_slots)
    idle_window_s = (
        data.idle_window_seconds if data.idle_window_seconds is not None else orchestrator.state.idle_window_s
    )
    poll_interval_s = (
        data.poll_interval_seconds if data.poll_interval_seconds is not None else orchestrator.state.poll_interval_s
    )

    orchestrator.set_policy_values(
        idle_window_s, poll_interval_s, gpu_slots, localizer_provision, reconstructor_provision
    )
    return PolicyResponse(
        idle_window_seconds=orchestrator.state.idle_window_s,
        poll_interval_seconds=orchestrator.state.poll_interval_s,
        gpu_slots=orchestrator.state.gpu_slots,
        localizer_provision=orchestrator.state.localizer_provision,
        reconstructor_provision=orchestrator.state.reconstructor_provision,
    )


def _orchestrator_or_raise() -> Orchestrator:
    if _orchestrator is None:
        raise RuntimeError("gpu orchestrator is unconfigured, bootstrap must run first")
    return _orchestrator


async def bootstrap(app: Litestar) -> None:
    global _orchestrator
    settings = Settings.model_validate({})
    docker_client = await to_thread(from_env)
    await to_thread(require_managed_pair, docker_client, settings.compose_project)

    _orchestrator = Orchestrator(
        BootState(
            docker=docker_client,
            compose_project=settings.compose_project,
            http=AsyncClient(timeout=QUEUE_POLL_TIMEOUT_S),
            localizer_url=settings.localizer_url,
            lease_server_url=settings.lease_server_url,
            gpu_slots=settings.gpu_slots,
            localizer_provision=settings.localizer_provision,
            reconstructor_provision=settings.reconstructor_provision,
            retry_after_s=settings.retry_after_s,
            idle_window_s=settings.idle_window_s,
            poll_interval_s=settings.poll_interval_s,
        )
    )
    app.state.reconcile_loop = create_task(_orchestrator.run_forever())


def require_managed_pair(client: DockerClient, project: str) -> None:
    # Validate the platform-injected project against the actuation targets, because a scope
    # nobody verifies is a scope the reconcile loop silently misses
    instances = instances_by_service(client, project)
    for service_name in sorted(MANAGED_SERVICES):
        if not instances[service_name]:
            raise ValueError(f"no {service_name} container in compose project {project}, run boatyard up")


app = create_litestar_app([get_localizer_address, get_state, patch_policy], openapi_config, logging_config=None)
app.on_startup.append(bootstrap)
