from __future__ import annotations

import logging
from asyncio import CancelledError
from contextlib import suppress

import pytest
from gpu_orchestrator import orchestrator as orchestrator_module
from gpu_orchestrator.main import get_localizer_address, get_state, patch_policy
from gpu_orchestrator.orchestrator import OrchestratorState, start, state_or_raise
from litestar import Litestar
from litestar.openapi.config import OpenAPIConfig
from litestar.testing import TestClient
from placeframe_common.litestar import create_litestar_app
from placeframe_lease_server_client import Queue

from fakes import (
    COMPOSE_PROJECT,
    FakeContainer,
    FakeDockerClient,
    boot_the_loop,
    install_orchestrator,
    make_containers,
)

COMPLETED_AT_STAMP = "2026-11-21T00:00:00+00:00"
START_ENV = {
    "COMPOSE_PROJECT_NAME": COMPOSE_PROJECT,
    "LEASE_SERVER_URL": "http://lease-server:8000",
    "LOCALIZER_URL": "http://localizer:8000",
}


def seed_observations(orchestrator: OrchestratorState, containers: dict[str, list[FakeContainer]]) -> None:
    # The routes answer from the loop's cached observations, so HTTP tests seed the cache directly
    running_healthy = [
        container
        for container in containers.get("localizer", [])
        if container.status == "running"
        and container.attrs.get("State", {}).get("Health", {}).get("Status") == "healthy"
    ]
    orchestrator.containers = containers
    orchestrator.healthy_localizers = running_healthy


@pytest.fixture
def booted(monkeypatch: pytest.MonkeyPatch) -> OrchestratorState:
    events: list[str] = []
    containers = {
        "localizer": [
            FakeContainer("localizer", "running", events),
            FakeContainer("localizer", "exited", events, container_number=2),
        ],
        "reconstructor": [FakeContainer("reconstructor", "exited", events)],
    }
    orchestrator, _, _ = boot_the_loop(events, containers=containers)
    seed_observations(orchestrator, containers)
    install_orchestrator(monkeypatch, orchestrator)
    return orchestrator


def make_app() -> Litestar:
    return create_litestar_app(
        [get_localizer_address, get_state, patch_policy],
        OpenAPIConfig("Placeframe GPU Orchestrator", "0.1.0"),
        service_name="gpu-orchestrator",
    )


def make_test_client() -> TestClient[Litestar]:
    return TestClient(app=make_app())


def install_start_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in (
        "GPU_SLOTS",
        "PINNED_LOCALIZERS",
        "PINNED_RECONSTRUCTORS",
        "GPU_IDLE_WINDOW_S",
        "GPU_POLL_INTERVAL_S",
        "GPU_RETRY_AFTER_SECONDS",
    ):
        monkeypatch.delenv(name, raising=False)
    for name, value in START_ENV.items():
        monkeypatch.setenv(name, value)


def test_endpoints_before_start_raise_the_unconfigured_guard() -> None:
    # The app converts the unhandled guard RuntimeError into a bare 500 response,
    # so assert on the status the TestClient actually surfaces
    with make_test_client() as client:
        assert client.get("/localizer-address").status_code == 500
        assert client.get("/state").status_code == 500
        assert client.patch("/policy", json={}).status_code == 500


def test_localizer_address_non_null_answers_zero_retry(booted: OrchestratorState) -> None:
    with make_test_client() as client:
        response = client.get("/localizer-address")

    assert response.status_code == 200
    assert response.json() == {"address": "http://placeframe-core-cuda-localizer-1:8000", "retry_after_seconds": 0}
    assert booted.poke.is_set()


def test_localizer_address_null_with_a_retry_hint_when_no_replica_is_healthy_yet(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    containers = {
        "localizer": [FakeContainer("localizer", "running", events, health_status="starting")],
        "reconstructor": [FakeContainer("reconstructor", "exited", events)],
    }
    orchestrator, _, _ = boot_the_loop(events, containers=containers)
    seed_observations(orchestrator, containers)
    install_orchestrator(monkeypatch, orchestrator)
    with make_test_client() as client:
        response = client.get("/localizer-address")

    assert response.status_code == 200
    assert response.json() == {"address": None, "retry_after_seconds": 60}
    assert orchestrator.poke.is_set()


def test_localizer_address_null_with_no_retry_hint_when_pinned_out(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, pinned_reconstructors=1)
    install_orchestrator(monkeypatch, orchestrator)
    with make_test_client() as client:
        response = client.get("/localizer-address")

    assert response.status_code == 200
    assert response.json() == {"address": None, "retry_after_seconds": None}


def test_localizer_address_rotates_across_healthy_replicas(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    containers = {
        "localizer": [
            FakeContainer("localizer", "running", events),
            FakeContainer("localizer", "running", events, container_number=2),
        ],
        "reconstructor": [FakeContainer("reconstructor", "exited", events)],
    }
    orchestrator, _, _ = boot_the_loop(events, containers=containers)
    seed_observations(orchestrator, containers)
    install_orchestrator(monkeypatch, orchestrator)

    with make_test_client() as client:
        first = client.get("/localizer-address").json()
        second = client.get("/localizer-address").json()
        third = client.get("/localizer-address").json()

    assert first == {"address": "http://placeframe-core-cuda-localizer-1:8000", "retry_after_seconds": 0}
    assert second == {"address": "http://placeframe-core-cuda-localizer-2:8000", "retry_after_seconds": 0}
    assert third == first


def test_localizer_address_never_leaves_the_healthy_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    containers = {
        "localizer": [
            FakeContainer("localizer", "running", events),
            FakeContainer("localizer", "running", events, container_number=2, health_status="starting"),
        ],
        "reconstructor": [FakeContainer("reconstructor", "exited", events)],
    }
    orchestrator, _, _ = boot_the_loop(events, containers=containers)
    seed_observations(orchestrator, containers)
    install_orchestrator(monkeypatch, orchestrator)

    with make_test_client() as client:
        first = client.get("/localizer-address").json()
        second = client.get("/localizer-address").json()

    assert first == {"address": "http://placeframe-core-cuda-localizer-1:8000", "retry_after_seconds": 0}
    assert second == first


def test_state_reports_demand_counts_and_availability(booted: OrchestratorState) -> None:
    booted.queue = Queue(queued=4, in_flight=1, paused=0)
    booted.desired_localizers = 1
    booted.desired_reconstructors = 0
    booted.last_pass_at = COMPLETED_AT_STAMP
    with make_test_client() as client:
        # The address query is the heartbeat that activates localization demand
        assert client.get("/localizer-address").status_code == 200
        response = client.get("/state")

    assert response.status_code == 200
    body = response.json()
    assert body["running_localizers"] == 1
    assert body["running_reconstructors"] == 0
    assert body["healthy_localizers"] == 1
    assert body["desired_localizers"] == 1
    assert body["desired_reconstructors"] == 0
    assert body["localization_demand_active"] is True
    assert body["reconstruction_demand_active"] is True
    assert body["queued"] == 4
    assert body["in_flight"] == 1
    assert body["localization_available"] is True
    assert body["reconstruction_available"] is True
    assert body["gpu_slots"] == 1
    assert body["pinned_localizers"] == 0
    assert body["pinned_reconstructors"] == 0
    assert body["idle_window_seconds"] == 600
    assert body["poll_interval_seconds"] == 15
    assert body["last_pass_at"] == COMPLETED_AT_STAMP


def test_state_reports_a_full_pin_as_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    containers = {
        "localizer": [FakeContainer("localizer", "exited", events)],
        "reconstructor": [FakeContainer("reconstructor", "running", events)],
    }
    orchestrator, _, _ = boot_the_loop(events, containers=containers, pinned_localizers=1)
    seed_observations(orchestrator, containers)
    install_orchestrator(monkeypatch, orchestrator)

    with make_test_client() as client:
        response = client.get("/state")

    body = response.json()
    assert body["localization_available"] is True
    assert body["reconstruction_available"] is False
    assert body["pinned_localizers"] == 1
    assert body["running_reconstructors"] == 1


def test_patch_policy_applies_valid_values_and_logs_old_to_new(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[str] = []
    containers = {
        "localizer": make_containers("localizer", "exited", events, 3),
        "reconstructor": make_containers("reconstructor", "exited", events, 3),
    }
    orchestrator, _, _ = boot_the_loop(
        events,
        containers=containers,
        gpu_slots=3,
        pinned_localizers=1,
        pinned_reconstructors=1,
    )
    install_orchestrator(monkeypatch, orchestrator)

    with caplog.at_level(logging.INFO, logger="gpu_orchestrator.orchestrator"):
        with make_test_client() as client:
            response = client.patch(
                "/policy",
                json={
                    "idle_window_seconds": 120,
                    "poll_interval_seconds": 30,
                    "pinned_localizers": 2,
                    "pinned_reconstructors": 0,
                },
            )

    assert response.status_code == 200
    assert response.json() == {
        "gpu_slots": 3,
        "pinned_localizers": 2,
        "pinned_reconstructors": 0,
        "idle_window_seconds": 120,
        "poll_interval_seconds": 30,
    }
    assert orchestrator.policy.pinned_localizers == 2
    assert orchestrator.policy.pinned_reconstructors == 0
    assert orchestrator.policy.idle_window_seconds == 120
    assert orchestrator.policy.poll_interval_seconds == 30
    assert "idle window old=600s new=120s" in caplog.text
    assert "poll interval old=15s new=30s" in caplog.text
    assert "pinned localizers old=1 new=2" in caplog.text
    assert "pinned reconstructors old=1 new=0" in caplog.text


def test_patch_policy_rejects_a_pin_sum_above_the_slots(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, gpu_slots=2, pinned_localizers=1)
    install_orchestrator(monkeypatch, orchestrator)

    with make_test_client() as client:
        response = client.patch("/policy", json={"pinned_reconstructors": 2})

    assert response.status_code == 400
    assert "pinned_localizers=1 plus pinned_reconstructors=2 exceeds gpu_slots=2" in response.json()["detail"]
    assert orchestrator.policy.pinned_reconstructors == 0


def test_patch_policy_rejects_values_below_the_floors(booted: OrchestratorState) -> None:
    with make_test_client() as client:
        idle = client.patch("/policy", json={"idle_window_seconds": 30})
        poll = client.patch("/policy", json={"poll_interval_seconds": 1})
        localizer_pins = client.patch("/policy", json={"pinned_localizers": -1})
        reconstructor_pins = client.patch("/policy", json={"pinned_reconstructors": -1})

    assert idle.status_code == 400
    assert poll.status_code == 400
    assert localizer_pins.status_code == 400
    assert reconstructor_pins.status_code == 400
    assert booted.policy.idle_window_seconds == 600
    assert booted.policy.poll_interval_seconds == 15
    assert booted.policy.pinned_localizers == 0
    assert booted.policy.pinned_reconstructors == 0


def test_patch_policy_logs_an_error_when_a_full_pin_strands_queued_work(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, script=[Queue(queued=2, in_flight=1, paused=0)])
    # The route reads the loop's cached queue; HTTP tests have no loop, so seed the cache
    orchestrator.queue = Queue(queued=2, in_flight=1, paused=0)
    install_orchestrator(monkeypatch, orchestrator)

    with caplog.at_level(logging.ERROR, logger="gpu_orchestrator.main"):
        with make_test_client() as client:
            response = client.patch("/policy", json={"pinned_localizers": 1})

    assert response.status_code == 200
    strand_errors = [record for record in caplog.records if "strands" in record.message]
    assert len(strand_errors) == 1
    assert "strands 3 queued jobs" in strand_errors[0].message
    assert "PATCH /policy to release a pin" in strand_errors[0].message


def test_patch_policy_without_fields_changes_nothing(booted: OrchestratorState) -> None:
    with make_test_client() as client:
        response = client.patch("/policy", json={})

    assert response.status_code == 200
    assert response.json() == {
        "gpu_slots": 1,
        "pinned_localizers": 0,
        "pinned_reconstructors": 0,
        "idle_window_seconds": 600,
        "poll_interval_seconds": 15,
    }


@pytest.mark.asyncio
async def test_start_accepts_the_managed_pair_and_seeds_the_observations(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    containers = {
        "localizer": [FakeContainer("localizer", "created", events)],
        "reconstructor": [FakeContainer("reconstructor", "created", events)],
    }
    install_start_env(monkeypatch)
    monkeypatch.setattr(orchestrator_module, "from_env", lambda: FakeDockerClient(containers))
    monkeypatch.setattr(orchestrator_module, "_state", None)
    application = make_app()
    try:
        await start(application)
        assert application.state.reconcile_loop is not None
        assert state_or_raise().containers["localizer"][0] is containers["localizer"][0]
    finally:
        application.state.reconcile_loop.cancel()
        with suppress(CancelledError):
            await application.state.reconcile_loop


@pytest.mark.asyncio
async def test_start_refuses_a_pool_that_disagrees_with_the_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    containers = {
        "localizer": [FakeContainer("localizer", "created", events)],
        "reconstructor": [FakeContainer("reconstructor", "created", events)],
    }
    install_start_env(monkeypatch)
    monkeypatch.setenv("GPU_SLOTS", "4")
    monkeypatch.setattr(orchestrator_module, "from_env", lambda: FakeDockerClient(containers))
    monkeypatch.setattr(orchestrator_module, "_state", None)

    with pytest.raises(ValueError, match="localizer pool holds 1 containers but GPU_SLOTS=4"):
        await start(make_app())


@pytest.mark.asyncio
async def test_start_without_a_reconstructor_container_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    containers = {"localizer": [FakeContainer("localizer", "created", [])]}
    install_start_env(monkeypatch)
    monkeypatch.setattr(orchestrator_module, "from_env", lambda: FakeDockerClient(containers))

    with pytest.raises(ValueError, match="no reconstructor container in compose project"):
        await start(make_app())


@pytest.mark.asyncio
async def test_start_ignores_foreign_project_containers(monkeypatch: pytest.MonkeyPatch) -> None:
    containers = {
        "localizer": [FakeContainer("localizer", "created", [], project="placeframe-core-rocm")],
        "reconstructor": [FakeContainer("reconstructor", "created", [], project="placeframe-core-rocm")],
    }
    install_start_env(monkeypatch)
    monkeypatch.setattr(orchestrator_module, "from_env", lambda: FakeDockerClient(containers))

    with pytest.raises(ValueError, match="no localizer container in compose project placeframe-core-cuda"):
        await start(make_app())
