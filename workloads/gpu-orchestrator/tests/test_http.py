from __future__ import annotations

import logging

import pytest
from gpu_orchestrator.main import get_localizer_address, get_state, patch_policy, require_managed_pair
from gpu_orchestrator.orchestrator import OrchestratorState
from litestar import Litestar
from litestar.openapi.config import OpenAPIConfig
from litestar.testing import TestClient
from placeframe_common.litestar import create_litestar_app
from placeframe_lease_server_client import QueueState

from fakes import COMPOSE_PROJECT, FakeDockerClient, FakeContainer, boot_the_loop, install_orchestrator

COMPLETED_AT_STAMP = "2026-11-21T00:00:00+00:00"


@pytest.fixture
def booted(monkeypatch: pytest.MonkeyPatch) -> OrchestratorState:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(
        events,
        containers={
            "localizer": [FakeContainer("localizer", "running", events)],
            "reconstructor": [FakeContainer("reconstructor", "exited", events)],
        },
    )
    install_orchestrator(monkeypatch, orchestrator)
    return orchestrator


def make_test_client() -> TestClient[Litestar]:
    application = create_litestar_app(
        [get_localizer_address, get_state, patch_policy],
        OpenAPIConfig("Placeframe GPU Orchestrator", "0.1.0"),
        service_name="gpu-orchestrator",
    )
    return TestClient(app=application)


def test_endpoints_before_bootstrap_raise_the_unconfigured_guard() -> None:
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


def test_localizer_address_null_when_the_running_localizer_is_still_starting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(
        events,
        containers={
            "localizer": [FakeContainer("localizer", "running", events, health_status="starting")],
            "reconstructor": [FakeContainer("reconstructor", "exited", events)],
        },
    )
    install_orchestrator(monkeypatch, orchestrator)
    with make_test_client() as client:
        response = client.get("/localizer-address")

    assert response.status_code == 200
    assert response.json() == {"address": None, "retry_after_seconds": 60}
    assert orchestrator.poke.is_set()


def test_localizer_address_null_when_the_localizer_is_stopped(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(
        events,
        containers={
            "localizer": [FakeContainer("localizer", "exited", events)],
            "reconstructor": [FakeContainer("reconstructor", "running", events)],
        },
    )
    install_orchestrator(monkeypatch, orchestrator)
    with make_test_client() as client:
        response = client.get("/localizer-address")

    assert response.status_code == 200
    assert response.json() == {"address": None, "retry_after_seconds": 60}


def test_localizer_address_rotates_across_healthy_replicas(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(
        events,
        containers={
            "localizer": [
                FakeContainer("localizer", "running", events),
                FakeContainer("localizer", "running", events, instance_number=2),
            ],
            "reconstructor": [FakeContainer("reconstructor", "exited", events)],
        },
    )
    install_orchestrator(monkeypatch, orchestrator)

    with make_test_client() as client:
        first = client.get("/localizer-address").json()
        second = client.get("/localizer-address").json()
        third = client.get("/localizer-address").json()

    assert first == {"address": "http://placeframe-core-cuda-localizer-1:8000", "retry_after_seconds": 0}
    assert second == {"address": "http://placeframe-core-cuda-localizer-2:8000", "retry_after_seconds": 0}
    assert third == first


def test_localizer_address_never_answers_a_starting_replica(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(
        events,
        containers={
            "localizer": [
                FakeContainer("localizer", "running", events),
                FakeContainer("localizer", "running", events, instance_number=2, health_status="starting"),
            ],
            "reconstructor": [FakeContainer("reconstructor", "exited", events)],
        },
    )
    install_orchestrator(monkeypatch, orchestrator)

    with make_test_client() as client:
        first = client.get("/localizer-address").json()
        second = client.get("/localizer-address").json()

    assert first == {"address": "http://placeframe-core-cuda-localizer-1:8000", "retry_after_seconds": 0}
    assert second == first


def test_state_reports_demand_counts_and_boot_against_effective(booted: OrchestratorState) -> None:
    booted.queue_sample = QueueState(queued=4, in_flight=1, paused=0)
    booted.desired_local = 1
    booted.desired_recon = 0
    booted.effective_slots = 1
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
    assert body["effective_slots"] == 1
    assert body["boot_gpu_slots"] == 1
    assert body["boot_localizer_provision"] == 1
    assert body["boot_reconstructor_provision"] == 1
    assert body["boot_idle_window_seconds"] == 600
    assert body["boot_poll_interval_seconds"] == 15
    assert body["gpu_slots"] == 1
    assert body["localizer_provision"] == 1
    assert body["reconstructor_provision"] == 1
    assert body["idle_window_seconds"] == 600
    assert body["poll_interval_seconds"] == 15
    assert body["last_pass_at"] == COMPLETED_AT_STAMP


def test_patch_policy_applies_valid_values_and_logs_old_to_new(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(
        events,
        gpu_slots=3,
        localizer_provision=1,
        reconstructor_provision=2,
    )
    install_orchestrator(monkeypatch, orchestrator)

    with caplog.at_level(logging.INFO, logger="gpu_orchestrator.orchestrator"):
        with make_test_client() as client:
            response = client.patch(
                "/policy",
                json={
                    "idle_window_seconds": 120,
                    "poll_interval_seconds": 30,
                    "gpu_slots": 2,
                    "localizer_provision": 2,
                    "reconstructor_provision": 1,
                },
            )

    assert response.status_code == 200
    assert response.json() == {
        "idle_window_seconds": 120,
        "poll_interval_seconds": 30,
        "gpu_slots": 2,
        "localizer_provision": 2,
        "reconstructor_provision": 1,
    }
    assert orchestrator.idle_window_s == 120
    assert orchestrator.poll_interval_s == 30
    assert orchestrator.gpu_slots == 2
    assert orchestrator.localizer_provision == 2
    assert orchestrator.reconstructor_provision == 1
    assert "idle window old=600s new=120s" in caplog.text
    assert "poll interval old=15s new=30s" in caplog.text
    assert "gpu slots old=3 new=2" in caplog.text
    assert "localizer provision old=1 new=2" in caplog.text
    assert "reconstructor provision old=2 new=1" in caplog.text


def test_state_keeps_boot_values_beside_patched_effective_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(
        events,
        gpu_slots=3,
        localizer_provision=2,
        reconstructor_provision=2,
    )
    install_orchestrator(monkeypatch, orchestrator)

    with make_test_client() as client:
        patch_response = client.patch(
            "/policy",
            json={
                "gpu_slots": 2,
                "localizer_provision": 1,
                "reconstructor_provision": 1,
                "idle_window_seconds": 120,
                "poll_interval_seconds": 30,
            },
        )
        state_response = client.get("/state")

    assert patch_response.status_code == 200
    body = state_response.json()
    assert body["boot_gpu_slots"] == 3
    assert body["gpu_slots"] == 2
    assert body["boot_localizer_provision"] == 2
    assert body["localizer_provision"] == 1
    assert body["boot_reconstructor_provision"] == 2
    assert body["reconstructor_provision"] == 1
    assert body["boot_idle_window_seconds"] == 600
    assert body["idle_window_seconds"] == 120
    assert body["boot_poll_interval_seconds"] == 15
    assert body["poll_interval_seconds"] == 30


def test_patch_policy_rejects_values_below_the_floors(booted: OrchestratorState) -> None:
    with make_test_client() as client:
        idle = client.patch("/policy", json={"idle_window_seconds": 30})
        poll = client.patch("/policy", json={"poll_interval_seconds": 1})
        slots = client.patch("/policy", json={"gpu_slots": 0})

    assert idle.status_code == 400
    assert poll.status_code == 400
    assert slots.status_code == 400
    assert booted.idle_window_s == 600
    assert booted.poll_interval_s == 15
    assert booted.gpu_slots == 1


def test_patch_policy_clamps_gpu_slots_to_the_boot_value_with_an_error(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, gpu_slots=2)
    install_orchestrator(monkeypatch, orchestrator)

    with caplog.at_level(logging.ERROR, logger="gpu_orchestrator.main"):
        with make_test_client() as client:
            response = client.patch("/policy", json={"gpu_slots": 5})

    assert response.status_code == 200
    assert response.json()["gpu_slots"] == 2
    assert orchestrator.gpu_slots == 2
    assert "PATCH gpu_slots=5 above boot gpu_slots=2" in caplog.text
    assert "raising K cannot create instances" in caplog.text


def test_patch_policy_clamps_provisions_to_the_slot_range(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, gpu_slots=2)
    install_orchestrator(monkeypatch, orchestrator)

    with caplog.at_level(logging.INFO, logger="gpu_orchestrator.orchestrator"):
        with make_test_client() as client:
            above = client.patch("/policy", json={"localizer_provision": 99})
            below = client.patch("/policy", json={"reconstructor_provision": -1})

    assert above.status_code == 200
    assert above.json()["localizer_provision"] == 2
    assert below.status_code == 200
    assert below.json()["reconstructor_provision"] == 0
    assert "localizer provision old=1 new=2" in caplog.text
    assert "reconstructor provision old=1 new=0" in caplog.text


def test_patch_policy_without_fields_changes_nothing(booted: OrchestratorState) -> None:
    with make_test_client() as client:
        response = client.patch("/policy", json={})

    assert response.status_code == 200
    assert response.json() == {
        "idle_window_seconds": 600,
        "poll_interval_seconds": 15,
        "gpu_slots": 1,
        "localizer_provision": 1,
        "reconstructor_provision": 1,
    }


def test_require_managed_pair_accepts_the_pair_in_the_project() -> None:
    containers = {
        "localizer": [FakeContainer("localizer", "created", [])],
        "reconstructor": [FakeContainer("reconstructor", "created", [])],
    }

    require_managed_pair(FakeDockerClient(containers), COMPOSE_PROJECT)


def test_require_managed_pair_without_a_managed_container_raises() -> None:
    containers = {"localizer": [FakeContainer("localizer", "created", [])]}

    with pytest.raises(ValueError, match=r"no reconstructor container in compose project"):
        require_managed_pair(FakeDockerClient(containers), COMPOSE_PROJECT)


def test_require_managed_pair_ignores_foreign_project_containers() -> None:
    containers = {
        "localizer": [FakeContainer("localizer", "created", [], project="placeframe-core-rocm")],
        "reconstructor": [FakeContainer("reconstructor", "created", [], project="placeframe-core-rocm")],
    }

    with pytest.raises(ValueError, match=r"no localizer container in compose project placeframe-core-cuda"):
        require_managed_pair(FakeDockerClient(containers), COMPOSE_PROJECT)
