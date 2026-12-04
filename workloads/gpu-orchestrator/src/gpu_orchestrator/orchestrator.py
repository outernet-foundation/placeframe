from __future__ import annotations

from asyncio import Event, to_thread, wait_for
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from logging import getLogger
from math import inf
from time import monotonic, sleep

from docker import DockerClient
from docker.models.containers import Container
from httpx import AsyncClient, HTTPError
from pydantic import BaseModel

LOCALIZER = "localizer"
RECONSTRUCTOR = "reconstructor"
MANAGED_SERVICES = frozenset({LOCALIZER, RECONSTRUCTOR})

COMPOSE_PROJECT_LABEL = "com.docker.compose.project"
COMPOSE_SERVICE_LABEL = "com.docker.compose.service"
CONTAINER_NUMBER_LABEL = "com.docker.compose.container-number"
# Drain real-time localization before the stop, because an interrupted localization is a failed client request
LOCALIZATION_DRAIN_SECONDS = 0.7
# Leave room for a future checkpoint-on-SIGTERM, because docker's 10 s default SIGKILLs mid-checkpoint
RECONSTRUCTOR_STOP_TIMEOUT_S = 60

QUEUE_POLL_TIMEOUT_S = 10.0

logger = getLogger(__name__)


class QueueSample(BaseModel):
    queued: int
    in_flight: int


@dataclass
class BootState:
    docker: DockerClient
    compose_project: str
    http: AsyncClient
    localizer_url: str
    lease_server_url: str
    gpu_slots: int
    localizer_provision: int
    reconstructor_provision: int
    retry_after_s: int
    idle_window_s: int
    poll_interval_s: int


class Orchestrator:
    def __init__(self, state: BootState, clock: Callable[[], float] = monotonic) -> None:
        self.state = state
        self.clock = clock

        # Capture the boot values here, because the state copy mutates at runtime
        self.boot_gpu_slots = state.gpu_slots
        self.boot_localizer_provision = state.localizer_provision
        self.boot_reconstructor_provision = state.reconstructor_provision
        self.boot_idle_window_s = state.idle_window_s
        self.boot_poll_interval_s = state.poll_interval_s

        # Start with an empty queue so batch demand is inactive until the first poll
        self.queue_sample = QueueSample(queued=0, in_flight=0)

        # Read never as -inf, so an unseen heartbeat ages out and the first pass polls immediately
        self.heartbeat_at = -inf
        self.last_poll_at = -inf

        self.effective_slots = 1
        self.desired_local = 0
        self.desired_recon = 0
        self.last_pass_at: str | None = None
        self.hint_edge = False
        self.clamp_edge = False
        self.poke = Event()

    async def run_forever(self) -> None:
        # Poll the queue on the interval, converge to the desired counts, and stamp each pass
        while True:
            try:
                now = self.clock()

                if now - self.last_poll_at >= self.state.poll_interval_s:
                    self.last_poll_at = now
                    await self._poll_queue_sample()

                localization_demand = self.localization_demand_active()
                reconstruction_demand = self.reconstruction_demand_active()

                # Run the listing in a thread, because the Docker SDK is synchronous
                instances = await to_thread(instances_by_service, self.state.docker, self.state.compose_project)
                self.effective_slots = min(
                    self.state.gpu_slots,
                    len(instances[LOCALIZER]),
                    len(instances[RECONSTRUCTOR]),
                )

                clamped = self.effective_slots < self.state.gpu_slots
                # If values name a K the created pool does not provide
                if clamped and not self.clamp_edge:
                    logger.error(
                        "GPU_SLOTS=%d exceeds the created pool localizer=%d reconstructor=%d effective slots=%d, "
                        "raise the pool with a matching GPU_SLOTS at boatyard up or lower GPU_SLOTS in boatyard.values.yaml",
                        self.state.gpu_slots,
                        len(instances[LOCALIZER]),
                        len(instances[RECONSTRUCTOR]),
                        self.effective_slots,
                    )
                self.clamp_edge = clamped

                # Localization wins when K forces a choice, batch takes the remainder, and the
                # warm door opens only when nothing is demanded
                localizer_ceiling = min(self.state.localizer_provision, self.effective_slots)
                reconstructor_ceiling = min(
                    self.state.reconstructor_provision,
                    self.queue_sample.queued + self.queue_sample.in_flight,
                    self.effective_slots,
                )
                desired_local = (
                    localizer_ceiling
                    if localization_demand
                    else 0
                    if reconstruction_demand
                    else min(1, localizer_ceiling)
                )
                desired_recon = min(reconstructor_ceiling, self.effective_slots - desired_local)
                self.desired_local = desired_local
                self.desired_recon = desired_recon

                held_out = (localization_demand and desired_local < localizer_ceiling) or (
                    reconstruction_demand and desired_recon < reconstructor_ceiling
                )
                # If held-out demand is new since the last pass
                if held_out and not self.hint_edge:
                    logger.info(
                        "held-out GPU demand localizer %d of %d reconstructor %d of %d, raise GPU_SLOTS, "
                        "LOCALIZER_PROVISION, or RECONSTRUCTOR_PROVISION in boatyard.values.yaml",
                        desired_local,
                        localizer_ceiling,
                        desired_recon,
                        reconstructor_ceiling,
                    )
                self.hint_edge = held_out

                # Run converge in a thread, because the Docker SDK is synchronous
                await to_thread(self.converge, desired_local, desired_recon)
                self.last_pass_at = datetime.now(UTC).isoformat()
            except Exception:
                logger.exception("reconcile pass failed")

            # Wait for a poke or the poll interval, whichever comes first
            try:
                await wait_for(self.poke.wait(), timeout=self.state.poll_interval_s)
            except TimeoutError:
                pass

            self.poke.clear()

    def record_heartbeat(self) -> None:
        self.heartbeat_at = self.clock()
        self.poke.set()

    def set_policy_values(
        self,
        idle_window_s: int,
        poll_interval_s: int,
        gpu_slots: int,
        localizer_provision: int,
        reconstructor_provision: int,
    ) -> None:
        if idle_window_s != self.state.idle_window_s:
            logger.info("idle window old=%ds new=%ds", self.state.idle_window_s, idle_window_s)
            self.state.idle_window_s = idle_window_s
        if poll_interval_s != self.state.poll_interval_s:
            logger.info("poll interval old=%ds new=%ds", self.state.poll_interval_s, poll_interval_s)
            self.state.poll_interval_s = poll_interval_s
        if gpu_slots != self.state.gpu_slots:
            logger.info("gpu slots old=%d new=%d", self.state.gpu_slots, gpu_slots)
            self.state.gpu_slots = gpu_slots
        if localizer_provision != self.state.localizer_provision:
            logger.info("localizer provision old=%d new=%d", self.state.localizer_provision, localizer_provision)
            self.state.localizer_provision = localizer_provision
        if reconstructor_provision != self.state.reconstructor_provision:
            logger.info(
                "reconstructor provision old=%d new=%d", self.state.reconstructor_provision, reconstructor_provision
            )
            self.state.reconstructor_provision = reconstructor_provision

    def localization_demand_active(self) -> bool:
        return self.clock() - self.heartbeat_at <= self.state.idle_window_s

    def reconstruction_demand_active(self) -> bool:
        return self.queue_sample.queued > 0 or self.queue_sample.in_flight > 0

    def localizer_address(self) -> str | None:
        # A starting replica is in DNS behind a closed door, so only a healthy localizer serves
        if self.healthy_localizer_count() < 1:
            return None
        return self.state.localizer_url

    def healthy_localizer_count(self) -> int:
        healthy = 0
        for container in instances_by_service(self.state.docker, self.state.compose_project)[LOCALIZER]:
            if container.status != "running":
                continue
            # Reload, because the listed attrs can predate a recent healthcheck transition
            container.reload()
            health = container.attrs.get("State", {}).get("Health", {}).get("Status")
            if health == "healthy":
                healthy += 1
        return healthy

    def running_counts(self) -> dict[str, int]:
        instances = instances_by_service(self.state.docker, self.state.compose_project)
        return {
            service_name: sum(1 for container in instances[service_name] if container.status == "running")
            for service_name in sorted(MANAGED_SERVICES)
        }

    def converge(self, desired_local: int, desired_recon: int) -> None:
        instances = instances_by_service(self.state.docker, self.state.compose_project)
        desired = {LOCALIZER: desired_local, RECONSTRUCTOR: desired_recon}

        # Refuse before actuating, because out-of-band deletion can shrink a pool below a desired count
        for service_name in sorted(MANAGED_SERVICES):
            if len(instances[service_name]) < desired[service_name]:
                raise ValueError(
                    f"{service_name} pool holds {len(instances[service_name])} instances but {desired[service_name]} "
                    f"are desired in compose project {self.state.compose_project}, run boatyard up"
                )

        # Stop before starting, so the slots the losers hold free up before the winners start
        for service_name in sorted(MANAGED_SERVICES):
            running = [container for container in instances[service_name] if container.status == "running"]
            excess = len(running) - desired[service_name]
            if excess <= 0:
                continue
            # Highest instance numbers stop first, because instance 1 keeps the warm map cache
            for container in reversed(running[-excess:]):
                # Exactly one arm fires, because the loop ranges over the managed classes
                if service_name == LOCALIZER:
                    sleep(LOCALIZATION_DRAIN_SECONDS)
                    container.stop()
                if service_name == RECONSTRUCTOR:
                    container.stop(timeout=RECONSTRUCTOR_STOP_TIMEOUT_S)
                container.wait()

        # Start the shortfall, lowest instance numbers first
        for service_name in sorted(MANAGED_SERVICES):
            running = [container for container in instances[service_name] if container.status == "running"]
            shortfall = desired[service_name] - len(running)
            if shortfall <= 0:
                continue
            stopped = [container for container in instances[service_name] if container.status != "running"]
            for container in stopped[:shortfall]:
                container.start()

    async def _poll_queue_sample(self) -> None:
        # Hold the last sample when the poll fails, because reading an unreachable lease-server
        # as no-demand would preempt a running reconstruction during every lease-server restart
        url = f"{self.state.lease_server_url.rstrip('/')}/queue-state"

        # Plain httpx rather than the generated client, because this is a one-endpoint attribute read
        try:
            response = await self.state.http.get(url)
            response.raise_for_status()
            self.queue_sample = QueueSample.model_validate(response.json())
        except HTTPError:
            logger.info("queue-state poll failed, holding the last sample sample=%s", self.queue_sample)


def instances_by_service(client: DockerClient, project: str) -> dict[str, list[Container]]:
    instances: dict[str, list[Container]] = {}
    for service_name in sorted(MANAGED_SERVICES):
        # List stopped containers too, because boatyard up creates the pool stopped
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
    # Fall back to the name suffix, because a compose version can omit the container-number label
    labels = container.attrs.get("Config", {}).get("Labels", {})
    number = labels.get(CONTAINER_NUMBER_LABEL)
    if number is not None:
        return int(number)
    if container.name is None:
        raise ValueError(f"container carries neither {CONTAINER_NUMBER_LABEL} nor a name")
    return int(container.name.rsplit("-", 1)[-1])
