from __future__ import annotations

from collections.abc import Mapping, Sequence
from threading import Event

import pytest
from gpu_orchestrator import orchestrator as orchestrator_module
from gpu_orchestrator.compose import (
    COMPOSE_PROJECT_LABEL,
    COMPOSE_SERVICE_LABEL,
    CONTAINER_NUMBER_LABEL,
    LOCALIZER,
    RECONSTRUCTOR,
)
from gpu_orchestrator.orchestrator import (
    OrchestratorState,
    Policy,
)
from gpu_orchestrator.settings import Settings
from placeframe_lease_server_client import Queue

SERVICE_LABEL_PREFIX = "com.docker.compose.service="
PROJECT_LABEL_PREFIX = "com.docker.compose.project="
COMPOSE_PROJECT = "placeframe-core-cuda"

BASE_VALUES = {
    "gpu_slots": 1,
    "pinned_localizers": 0,
    "pinned_reconstructors": 0,
    "idle_window_seconds": 600,
    "poll_interval_seconds": 15,
    "retry_after_s": 60,
    "compose_project": COMPOSE_PROJECT,
    "lease_server_url": "http://lease-server:8000",
    "localizer_url": "http://localizer:8000",
}


class FakeContainer:
    def __init__(
        self,
        service_name: str,
        status: str,
        events: list[str],
        project: str = COMPOSE_PROJECT,
        container_number: int = 1,
        health_status: str = "healthy",
    ) -> None:
        self.service_name = service_name
        self.status = status
        self.events = events
        self.project = project
        self.container_number = container_number
        self.name = f"{project}-{service_name}-{container_number}"
        self.attrs: dict[str, object] = {
            "Config": {
                "Labels": {
                    COMPOSE_SERVICE_LABEL: service_name,
                    COMPOSE_PROJECT_LABEL: project,
                    CONTAINER_NUMBER_LABEL: str(container_number),
                }
            },
            "State": {"Health": {"Status": health_status}},
        }

    def start(self) -> None:
        self.events.append(f"{self.service_name}-{self.container_number}:start")
        self.status = "running"

    def stop(self, timeout: int | None = None) -> None:
        spelling = (
            f"{self.service_name}-{self.container_number}:stop"
            if timeout is None
            else f"{self.service_name}-{self.container_number}:stop(timeout={timeout})"
        )
        self.events.append(spelling)
        self.status = "exited"

    def wait(self) -> int:
        self.events.append(f"{self.service_name}-{self.container_number}:wait")
        return 0

    def reload(self) -> None:
        return None


def make_containers(service_name: str, status: str, events: list[str], count: int) -> list[FakeContainer]:
    return [FakeContainer(service_name, status, events, container_number=number) for number in range(1, count + 1)]


class FakeContainerCollection:
    def __init__(self, containers: Mapping[str, Sequence[FakeContainer]]) -> None:
        self._containers = [
            container for containers_of_service in containers.values() for container in containers_of_service
        ]

    def list(self, *, filters: dict[str, list[str]], **_options: object) -> list[FakeContainer]:
        service = None
        project = None
        for label in filters["label"]:
            if label.startswith(SERVICE_LABEL_PREFIX):
                service = label.removeprefix(SERVICE_LABEL_PREFIX)
            elif label.startswith(PROJECT_LABEL_PREFIX):
                project = label.removeprefix(PROJECT_LABEL_PREFIX)
            else:
                raise AssertionError(f"list() filtered on unexpected label {label!r}")
        matches = [container for container in self._containers if container.service_name == service]
        if project is not None:
            matches = [container for container in matches if container.project == project]
        return matches


class FakeDockerClient:
    def __init__(self, containers: Mapping[str, Sequence[FakeContainer]]) -> None:
        self.containers = FakeContainerCollection(containers)


class BlockingStopContainer(FakeContainer):
    def __init__(self, service_name: str, status: str, events: list[str], entered: Event, release: Event) -> None:
        super().__init__(service_name, status, events)
        self._entered = entered
        self._release = release

    def stop(self, timeout: int | None = None) -> None:
        self._entered.set()
        self._release.wait()
        super().stop(timeout)


class FakeQueueApi:
    def __init__(self, script: list[Queue | Exception] | None = None) -> None:
        self.calls = 0
        self.timeouts: list[float | None] = []
        self._script = list(script) if script is not None else []

    async def get_queue(self, _request_timeout: float | None = None) -> Queue:
        self.calls += 1
        self.timeouts.append(_request_timeout)
        if self._script:
            outcome = self._script.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome
        return Queue(queued=0, in_flight=0, paused=0)


class SleepRecorder:
    def __init__(self, events: list[str]) -> None:
        self.events = events

    def __call__(self, seconds: float) -> None:
        self.events.append(f"sleep:{seconds}")


class FakeClock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def boot_the_loop(
    events: list[str],
    script: list[Queue | Exception] | None = None,
    containers: Mapping[str, Sequence[FakeContainer]] | None = None,
    **overrides: object,
) -> tuple[OrchestratorState, FakeQueueApi, FakeClock]:
    values: dict[str, object] = {**BASE_VALUES, **overrides}
    settings = Settings.model_validate(values)
    if containers is None:
        containers = {
            LOCALIZER: make_containers(LOCALIZER, "exited", events, 1),
            RECONSTRUCTOR: make_containers(RECONSTRUCTOR, "exited", events, 1),
        }
    queue_api = FakeQueueApi(script)
    clock = FakeClock()
    orchestrator = OrchestratorState(
        docker=FakeDockerClient(containers),
        compose_project=settings.compose_project,
        queue_api=queue_api,
        localizer_url=settings.localizer_url,
        retry_after_s=settings.retry_after_s,
        policy=Policy(
            gpu_slots=settings.gpu_slots,
            pinned_localizers=settings.pinned_localizers,
            pinned_reconstructors=settings.pinned_reconstructors,
            idle_window_seconds=settings.idle_window_seconds,
            poll_interval_seconds=settings.poll_interval_seconds,
        ),
        clock=clock,
    )
    return orchestrator, queue_api, clock


def install_orchestrator(monkeypatch: pytest.MonkeyPatch, orchestrator: OrchestratorState) -> None:
    monkeypatch.setattr(orchestrator_module, "_state", orchestrator)
