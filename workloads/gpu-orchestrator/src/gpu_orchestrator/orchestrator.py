from __future__ import annotations
from asyncio import Event, to_thread, wait_for
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from logging import getLogger
from math import inf
from time import monotonic, sleep
from urllib.parse import urlsplit, urlunsplit
from docker import DockerClient
from docker.models.containers import Container
from httpx import HTTPError
from placeframe_lease_server_client import ApiException, DefaultApi, QueueState

LOCALIZER = "localizer"
RECONSTRUCTOR = "reconstructor"
MANAGED_SERVICES = frozenset({LOCALIZER, RECONSTRUCTOR})
COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
COMPOSE_SERVICE_LABEL = "com.docker.compose.service"
CONTAINER_NUMBER_LABEL = "com.docker.compose.container-number"
LOCALIZATION_DRAIN_SECONDS = 0.7
RECONSTRUCTOR_STOP_TIMEOUT_S = 60
QUEUE_POLL_TIMEOUT_S = 10.0

logger = getLogger(__name__)


@dataclass
class OrchestratorState:
    docker: DockerClient
    compose_project: str
    queue_api: DefaultApi
    localizer_url: str
    gpu_slots: int
    localizer_provision: int
    reconstructor_provision: int
    retry_after_s: int
    idle_window_s: int
    poll_interval_s: int
    clock: Callable[[], float]
    boot_gpu_slots: int
    boot_localizer_provision: int
    boot_reconstructor_provision: int
    boot_idle_window_s: int
    boot_poll_interval_s: int
    queue_sample: QueueState
    heartbeat_at: float
    last_poll_at: float
    effective_slots: int
    desired_local: int
    desired_recon: int
    last_pass_at: str | None
    hint_edge: bool
    clamp_edge: bool
    address_rotation: int
    poke: Event


def make_state(
    docker: DockerClient,
    compose_project: str,
    queue_api: DefaultApi,
    localizer_url: str,
    gpu_slots: int,
    localizer_provision: int,
    reconstructor_provision: int,
    retry_after_s: int,
    idle_window_s: int,
    poll_interval_s: int,
    clock: Callable[[], float] = monotonic,
) -> OrchestratorState:
    return OrchestratorState(
        docker=docker,
        compose_project=compose_project,
        queue_api=queue_api,
        localizer_url=localizer_url,
        gpu_slots=gpu_slots,
        localizer_provision=localizer_provision,
        reconstructor_provision=reconstructor_provision,
        retry_after_s=retry_after_s,
        idle_window_s=idle_window_s,
        poll_interval_s=poll_interval_s,
        clock=clock,
        boot_gpu_slots=gpu_slots,
        boot_localizer_provision=localizer_provision,
        boot_reconstructor_provision=reconstructor_provision,
        boot_idle_window_s=idle_window_s,
        boot_poll_interval_s=poll_interval_s,
        queue_sample=QueueState(queued=0, in_flight=0, paused=0),
        heartbeat_at=-inf,
        last_poll_at=-inf,
        effective_slots=1,
        desired_local=0,
        desired_recon=0,
        last_pass_at=None,
        hint_edge=False,
        clamp_edge=False,
        address_rotation=0,
        poke=Event(),
    )


async def run_forever(state: OrchestratorState) -> None:
    while True:
        try:
            # Refresh the queue sample on the poll cadence
            now = state.clock()
            if now - state.last_poll_at >= state.poll_interval_s:
                state.last_poll_at = now
                try:
                    state.queue_sample = await state.queue_api.get_queue_state(_request_timeout=QUEUE_POLL_TIMEOUT_S)

                # Hold the last sample when the poll fails
                except (ApiException, HTTPError):
                    logger.info("queue-state poll failed, holding the last sample sample=%s", state.queue_sample)

            # Read the localization and reconstruction demand
            localization_demand = localization_demand_active(state)
            reconstruction_demand = reconstruction_demand_active(state)

            # List the instance pools
            instances = await to_thread(instances_by_service, state.docker, state.compose_project)

            # Clamp the effective slots to the created pool counts
            state.effective_slots = min(
                state.gpu_slots,
                len(instances[LOCALIZER]),
                len(instances[RECONSTRUCTOR]),
            )

            # Log the clamped effective slots once per rising edge
            clamped = state.effective_slots < state.gpu_slots
            if clamped and not state.clamp_edge:
                logger.error(
                    "GPU_SLOTS=%d exceeds the created pool localizer=%d reconstructor=%d effective slots=%d, "
                    "raise the pool with a matching GPU_SLOTS at boatyard up or lower GPU_SLOTS in boatyard.values.yaml",
                    state.gpu_slots,
                    len(instances[LOCALIZER]),
                    len(instances[RECONSTRUCTOR]),
                    state.effective_slots,
                )
            state.clamp_edge = clamped

            # Cap the ceilings at provision and slots, the reconstructor at queue depth
            localizer_ceiling = min(state.localizer_provision, state.effective_slots)
            reconstructor_ceiling = min(
                state.reconstructor_provision,
                state.queue_sample.queued + state.queue_sample.in_flight,
                state.effective_slots,
            )

            # Set the localizer count, full under demand, none under batch, one warm idle
            desired_local = (
                localizer_ceiling if localization_demand else 0 if reconstruction_demand else min(1, localizer_ceiling)
            )

            # Give the reconstructor the remaining slots and record both counts
            desired_recon = min(reconstructor_ceiling, state.effective_slots - desired_local)
            state.desired_local = desired_local
            state.desired_recon = desired_recon

            # Log held-out demand once per rising edge
            held_out = (localization_demand and desired_local < localizer_ceiling) or (
                reconstruction_demand and desired_recon < reconstructor_ceiling
            )
            if held_out and not state.hint_edge:
                logger.info(
                    "held-out GPU demand localizer %d of %d reconstructor %d of %d, raise GPU_SLOTS, "
                    "LOCALIZER_PROVISION, or RECONSTRUCTOR_PROVISION in boatyard.values.yaml",
                    desired_local,
                    localizer_ceiling,
                    desired_recon,
                    reconstructor_ceiling,
                )
            state.hint_edge = held_out

            # Converge the pools to the desired counts and stamp the pass
            await to_thread(converge, state, desired_local, desired_recon)
            state.last_pass_at = datetime.now(UTC).isoformat()

        # Log a failed pass and keep looping
        except Exception:
            logger.exception("reconcile pass failed")

        # Wait for a poke or the poll timeout and clear the poke
        try:
            await wait_for(state.poke.wait(), timeout=state.poll_interval_s)
        except TimeoutError:
            pass
        state.poke.clear()


def localization_demand_active(state: OrchestratorState) -> bool:
    return state.clock() - state.heartbeat_at <= state.idle_window_s


def reconstruction_demand_active(state: OrchestratorState) -> bool:
    return state.queue_sample.queued > 0 or state.queue_sample.in_flight > 0


def localizer_address(state: OrchestratorState) -> str | None:
    # Answer one specific healthy replica, rotating among them, so a cold replica is never handed out
    healthy = healthy_localizer_containers(state)
    if not healthy:
        return None
    container = healthy[state.address_rotation % len(healthy)]
    state.address_rotation += 1
    parts = urlsplit(state.localizer_url)
    authority = container.name if parts.port is None else f"{container.name}:{parts.port}"
    return urlunsplit((parts.scheme, authority, parts.path, parts.query, parts.fragment))


def healthy_localizer_containers(state: OrchestratorState) -> list[Container]:
    # List the running localizer instances Docker reports healthy; only a named container is addressable
    healthy: list[Container] = []
    for container in instances_by_service(state.docker, state.compose_project)[LOCALIZER]:
        if container.status != "running":
            continue
        container.reload()
        health = container.attrs.get("State", {}).get("Health", {}).get("Status")
        if health != "healthy" or container.name is None:
            continue
        healthy.append(container)
    return healthy


def running_counts(state: OrchestratorState) -> dict[str, int]:
    instances = instances_by_service(state.docker, state.compose_project)
    return {
        service_name: sum(1 for container in instances[service_name] if container.status == "running")
        for service_name in sorted(MANAGED_SERVICES)
    }


def converge(state: OrchestratorState, desired_local: int, desired_recon: int) -> None:
    # List the pools and map each class to its desired count
    instances = instances_by_service(state.docker, state.compose_project)
    desired = {LOCALIZER: desired_local, RECONSTRUCTOR: desired_recon}

    # Refuse when a pool holds fewer instances than the desired count
    for service_name in sorted(MANAGED_SERVICES):
        if len(instances[service_name]) < desired[service_name]:
            raise ValueError(
                f"{service_name} pool holds {len(instances[service_name])} instances but {desired[service_name]} "
                f"are desired in compose project {state.compose_project}, run boatyard up"
            )

    # Stop the excess running instances, the highest-numbered first
    for service_name in sorted(MANAGED_SERVICES):
        running = [container for container in instances[service_name] if container.status == "running"]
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

    # Start the shortfall, the lowest-numbered stopped instances first
    for service_name in sorted(MANAGED_SERVICES):
        running = [container for container in instances[service_name] if container.status == "running"]
        shortfall = desired[service_name] - len(running)
        if shortfall <= 0:
            continue
        stopped = [container for container in instances[service_name] if container.status != "running"]
        for container in stopped[:shortfall]:
            logger.info(
                "starting %s container %s desired=%d",
                service_name,
                container.name,
                desired[service_name],
            )
            container.start()


def instances_by_service(client: DockerClient, project: str) -> dict[str, list[Container]]:
    # List each class's compose containers, stopped included, in instance-number order
    instances: dict[str, list[Container]] = {}
    for service_name in sorted(MANAGED_SERVICES):
        matches = client.containers.list(
            all=True,
            filters={
                "label": [
                    f"{COMPOSE_SERVICE_LABEL}={service_name}",
                    f"{COMPOSE_PROJECT_LABEL}={project}",
                ]
            },
        )
        instances[service_name] = sorted(matches, key=_instance_number)
    return instances


def _instance_number(container: Container) -> int:
    # Return the compose container-number label when it is present
    labels = container.attrs.get("Config", {}).get("Labels", {})
    number = labels.get(CONTAINER_NUMBER_LABEL)
    if number is not None:
        return int(number)

    # Fall back to the numeric suffix of the name, refusing containers with neither
    if container.name is None:
        raise ValueError(f"container carries neither {CONTAINER_NUMBER_LABEL} nor a name")
    return int(container.name.rsplit("-", 1)[-1])
