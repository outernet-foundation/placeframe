from __future__ import annotations
from asyncio import Event, create_task, to_thread, wait_for
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from logging import getLogger
from math import inf
from time import monotonic, sleep

from docker import DockerClient, from_env
from docker.models.containers import Container
from httpx import HTTPError
from litestar import Litestar
from placeframe_lease_server_client import ApiClient, ApiException, Configuration, DefaultApi, Queue

from .compose import LOCALIZER, MANAGED_SERVICES, RECONSTRUCTOR, container_number, containers_by_service
from .settings import Settings

LOCALIZATION_DRAIN_SECONDS = 0.7
RECONSTRUCTOR_STOP_TIMEOUT_S = 60
QUEUE_POLL_TIMEOUT_S = 10.0
LOCALIZATION_DEMAND_SLOTS = 2

logger = getLogger(__name__)


@dataclass
class Policy:
    gpu_slots: int
    pinned_localizers: int
    pinned_reconstructors: int
    idle_window_seconds: int
    poll_interval_seconds: int


@dataclass
class OrchestratorState:
    docker: DockerClient
    compose_project: str
    queue_api: DefaultApi
    localizer_url: str
    retry_after_s: int
    policy: Policy
    clock: Callable[[], float] = monotonic
    queue: Queue = field(default_factory=lambda: Queue(queued=0, in_flight=0, paused=0))
    heartbeat_at: float = -inf
    desired_localizers: int = 0
    desired_reconstructors: int = 0
    last_pass_at: str | None = None
    address_rotation: int = 0
    poke: Event = field(default_factory=Event)
    containers: dict[str, list[Container]] = field(default_factory=dict)
    healthy_localizers: list[Container] = field(default_factory=list)


_state: OrchestratorState | None = None


async def start(app: Litestar) -> None:
    global _state
    settings = Settings.model_validate({})
    docker_client = await to_thread(from_env)

    # Refuse to start when either managed class holds zero containers in the project
    containers = await to_thread(containers_by_service, docker_client, settings.compose_project)
    for service_name in sorted(MANAGED_SERVICES):
        if not containers[service_name]:
            raise ValueError(
                f"no {service_name} container in compose project {settings.compose_project}, run boatyard up"
            )

    # Refuse to start when either pool disagrees with GPU_SLOTS, a botched deploy rather than something to clamp
    for service_name in sorted(MANAGED_SERVICES):
        pool_size = len(containers[service_name])
        if pool_size != settings.gpu_slots:
            raise ValueError(
                f"{service_name} pool holds {pool_size} containers but GPU_SLOTS={settings.gpu_slots}, "
                "re-run boatyard up so the pool matches the values"
            )

    _state = OrchestratorState(
        docker=docker_client,
        compose_project=settings.compose_project,
        queue_api=DefaultApi(ApiClient(Configuration(host=str(settings.lease_server_url)))),
        localizer_url=settings.localizer_url,
        retry_after_s=settings.retry_after_s,
        policy=Policy(
            gpu_slots=settings.gpu_slots,
            pinned_localizers=settings.pinned_localizers,
            pinned_reconstructors=settings.pinned_reconstructors,
            idle_window_seconds=settings.idle_window_seconds,
            poll_interval_seconds=settings.poll_interval_seconds,
        ),
        containers=containers,
    )
    app.state.reconcile_loop = create_task(run_forever(_state))


def state_or_raise() -> OrchestratorState:
    if _state is None:
        raise RuntimeError("gpu orchestrator is unconfigured, start must run first")
    return _state


def localization_available(state: OrchestratorState) -> bool:
    # Localization can run unless the reconstructor holds every slot
    return state.policy.pinned_reconstructors < state.policy.gpu_slots


def reconstruction_available(state: OrchestratorState) -> bool:
    # Reconstruction can run unless the localizer holds every slot
    return state.policy.pinned_localizers < state.policy.gpu_slots


async def run_forever(state: OrchestratorState) -> None:
    # Carry the last queue-poll time across passes
    last_poll_at = -inf
    while True:
        try:
            # If the poll interval has elapsed since the last time we polled the lease server
            now = state.clock()
            if now - last_poll_at >= state.policy.poll_interval_seconds:
                # Poll the lease server queue, keeping the previous queue when the poll fails
                last_poll_at = now
                try:
                    state.queue = await state.queue_api.get_queue(_request_timeout=QUEUE_POLL_TIMEOUT_S)
                except (ApiException, HTTPError):
                    logger.info("queue poll failed, keeping the previous counts queue=%s", state.queue)

            # Treat localization demand as active while the most recent heartbeat is within the idle window
            localization_demand = state.clock() - state.heartbeat_at <= state.policy.idle_window_seconds
            # Treat reconstruction demand as active while the cached queue holds queued or in-flight jobs
            reconstruction_demand = state.queue.queued > 0 or state.queue.in_flight > 0

            # Observe the pools and the localizer health once, then publish both to the state for the routes
            containers = await to_thread(containers_by_service, state.docker, state.compose_project)
            state.containers = containers
            state.healthy_localizers = await to_thread(healthy_localizers, containers[LOCALIZER])

            # Split the slots the operator left unpinned, which demand then steers on or off
            floating = state.policy.gpu_slots - state.policy.pinned_localizers - state.policy.pinned_reconstructors
            # Localization demand claims a bounded slice of the floating remainder, never the whole card
            if localization_demand:
                floating_localizers = min(LOCALIZATION_DEMAND_SLOTS, floating)
            elif reconstruction_demand:
                floating_localizers = 0
            # With nothing demanded keep one warm front door, unless a pin already holds it open
            elif state.policy.pinned_localizers > 0:
                floating_localizers = 0
            else:
                floating_localizers = min(1, floating)
            # Reconstruction demand takes whatever localization demand left of the floating remainder
            floating_reconstructors = floating - floating_localizers if reconstruction_demand else 0
            desired_localizers = state.policy.pinned_localizers + floating_localizers
            desired_reconstructors = state.policy.pinned_reconstructors + floating_reconstructors
            state.desired_localizers = desired_localizers
            state.desired_reconstructors = desired_reconstructors

            # Start and stop containers until both pools hold the desired counts
            await to_thread(converge, containers, desired_localizers, desired_reconstructors)
            # Stamp the completion time of this pass onto the state
            state.last_pass_at = datetime.now(UTC).isoformat()

        # If the pass raised at any step above, log the failure as an exception
        except Exception:
            logger.exception("reconcile pass failed")

        # Wait until the loop is poked or the poll interval elapses, then clear the poke
        try:
            await wait_for(state.poke.wait(), timeout=state.policy.poll_interval_seconds)
        except TimeoutError:
            pass
        state.poke.clear()


def converge(containers: dict[str, list[Container]], desired_localizers: int, desired_reconstructors: int) -> None:
    # Pair each class with its desired count
    desired = {LOCALIZER: desired_localizers, RECONSTRUCTOR: desired_reconstructors}

    # Sort each class's containers into container-number order
    ordered: dict[str, list[Container]] = {
        service_name: sorted(containers[service_name], key=container_number)
        for service_name in sorted(MANAGED_SERVICES)
    }

    # Stop the excess running containers, the highest-numbered first
    for service_name in sorted(MANAGED_SERVICES):
        running = [container for container in ordered[service_name] if container.status == "running"]
        excess = len(running) - desired[service_name]
        if excess <= 0:
            continue

        # Drain the localizer, budget the reconstructor's stop, and wait for each exit
        for container in reversed(running[-excess:]):
            logger.info(
                "stopping %s container %s desired=%d",
                service_name,
                container.name,
                desired[service_name],
            )
            if service_name == LOCALIZER:
                sleep(LOCALIZATION_DRAIN_SECONDS)
                container.stop()
            if service_name == RECONSTRUCTOR:
                container.stop(timeout=RECONSTRUCTOR_STOP_TIMEOUT_S)
            container.wait()

    # Start the shortfall, the lowest-numbered stopped containers first
    for service_name in sorted(MANAGED_SERVICES):
        running = [container for container in ordered[service_name] if container.status == "running"]
        shortfall = desired[service_name] - len(running)
        if shortfall <= 0:
            continue
        stopped = [container for container in ordered[service_name] if container.status != "running"]
        for container in stopped[:shortfall]:
            logger.info(
                "starting %s container %s desired=%d",
                service_name,
                container.name,
                desired[service_name],
            )
            container.start()


def healthy_localizers(containers: list[Container]) -> list[Container]:
    # List the running containers Docker reports healthy; only a named container is addressable
    healthy: list[Container] = []
    for container in containers:
        if container.status != "running":
            continue
        container.reload()
        health = container.attrs.get("State", {}).get("Health", {}).get("Status")
        if health != "healthy" or container.name is None:
            continue
        healthy.append(container)
    return healthy
