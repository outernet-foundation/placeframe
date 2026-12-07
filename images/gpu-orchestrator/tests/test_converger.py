from __future__ import annotations

import logging

import pytest
from gpu_orchestrator import orchestrator as orchestrator_module
from gpu_orchestrator.orchestrator import (
    LOCALIZATION_DRAIN_SECONDS,
    RECONSTRUCTOR_STOP_TIMEOUT_S,
    converge,
)

from fakes import FakeContainer, SleepRecorder, make_containers


def boot_actuation(
    events: list[str], localizer_status: str, reconstructor_status: str
) -> tuple[dict[str, list[FakeContainer]], FakeContainer, FakeContainer]:
    localizer = FakeContainer("localizer", localizer_status, events)
    reconstructor = FakeContainer("reconstructor", reconstructor_status, events)
    containers = {"localizer": [localizer], "reconstructor": [reconstructor]}
    return containers, localizer, reconstructor


def test_converge_to_reconstructor_drains_before_the_interactive_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(orchestrator_module, "sleep", SleepRecorder(events))
    containers, _, _ = boot_actuation(events, localizer_status="running", reconstructor_status="exited")

    converge(containers, 0, 1)

    assert events == [
        f"sleep:{LOCALIZATION_DRAIN_SECONDS}",
        "localizer-1:stop",
        "localizer-1:wait",
        "reconstructor-1:start",
    ]


def test_converge_to_localizer_stops_the_batch_class_with_an_explicit_timeout() -> None:
    events: list[str] = []
    containers, _, _ = boot_actuation(events, localizer_status="exited", reconstructor_status="running")

    converge(containers, 1, 0)

    assert events == [
        f"reconstructor-1:stop(timeout={RECONSTRUCTOR_STOP_TIMEOUT_S})",
        "reconstructor-1:wait",
        "localizer-1:start",
    ]


def test_converge_on_the_desired_state_is_a_no_op() -> None:
    events: list[str] = []
    containers, _, _ = boot_actuation(events, localizer_status="running", reconstructor_status="exited")

    converge(containers, 1, 0)

    assert events == []


def test_converge_logs_one_actuation_line_per_start_and_stop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[str] = []
    monkeypatch.setattr(orchestrator_module, "sleep", SleepRecorder(events))
    containers, _, _ = boot_actuation(events, localizer_status="running", reconstructor_status="exited")

    with caplog.at_level(logging.INFO, logger="gpu_orchestrator.orchestrator"):
        converge(containers, 0, 1)

    actuations = [record.message for record in caplog.records if record.message.startswith(("stopping ", "starting "))]
    assert actuations == [
        "stopping localizer container placeframe-core-cuda-localizer-1 desired=0",
        "starting reconstructor container placeframe-core-cuda-reconstructor-1 desired=1",
    ]


def test_converge_on_the_desired_state_logs_no_actuation(caplog: pytest.LogCaptureFixture) -> None:
    events: list[str] = []
    containers, _, _ = boot_actuation(events, localizer_status="running", reconstructor_status="exited")

    with caplog.at_level(logging.INFO, logger="gpu_orchestrator.orchestrator"):
        converge(containers, 1, 0)

    actuations = [record.message for record in caplog.records if record.message.startswith(("stopping ", "starting "))]
    assert actuations == []


def test_converge_stops_the_extra_when_drift_started_both() -> None:
    events: list[str] = []
    containers, _, reconstructor = boot_actuation(events, localizer_status="running", reconstructor_status="exited")
    reconstructor.start()

    converge(containers, 1, 0)

    assert events == [
        "reconstructor-1:start",
        f"reconstructor-1:stop(timeout={RECONSTRUCTOR_STOP_TIMEOUT_S})",
        "reconstructor-1:wait",
    ]


def test_converge_repairs_an_externally_stopped_container() -> None:
    events: list[str] = []
    containers, localizer, _ = boot_actuation(events, localizer_status="running", reconstructor_status="exited")
    localizer.stop()

    converge(containers, 1, 0)

    assert events == ["localizer-1:stop", "localizer-1:start"]


def test_converge_starts_both_classes_at_count_one() -> None:
    events: list[str] = []
    containers, _, _ = boot_actuation(events, localizer_status="created", reconstructor_status="created")

    converge(containers, 1, 1)

    assert events == ["localizer-1:start", "reconstructor-1:start"]


def test_converge_stops_the_highest_localizer_containers_first(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(orchestrator_module, "sleep", SleepRecorder(events))
    localizers = [
        FakeContainer("localizer", "running", events, container_number=3),
        FakeContainer("localizer", "running", events, container_number=1),
        FakeContainer("localizer", "running", events, container_number=2),
    ]
    reconstructors = make_containers("reconstructor", "exited", events, 1)
    containers = {"localizer": localizers, "reconstructor": reconstructors}

    converge(containers, 1, 0)

    assert events == [
        f"sleep:{LOCALIZATION_DRAIN_SECONDS}",
        "localizer-3:stop",
        "localizer-3:wait",
        f"sleep:{LOCALIZATION_DRAIN_SECONDS}",
        "localizer-2:stop",
        "localizer-2:wait",
    ]
    assert localizers[0].status == "exited"
    assert localizers[1].status == "running"
    assert localizers[2].status == "exited"


def test_converge_stops_the_highest_reconstructor_containers_first() -> None:
    events: list[str] = []
    reconstructors = [
        FakeContainer("reconstructor", "running", events, container_number=2),
        FakeContainer("reconstructor", "running", events, container_number=3),
        FakeContainer("reconstructor", "running", events, container_number=1),
    ]
    localizers = make_containers("localizer", "exited", events, 1)
    containers = {"localizer": localizers, "reconstructor": reconstructors}

    converge(containers, 0, 1)

    assert events == [
        f"reconstructor-3:stop(timeout={RECONSTRUCTOR_STOP_TIMEOUT_S})",
        "reconstructor-3:wait",
        f"reconstructor-2:stop(timeout={RECONSTRUCTOR_STOP_TIMEOUT_S})",
        "reconstructor-2:wait",
    ]
    assert reconstructors[0].status == "exited"
    assert reconstructors[1].status == "exited"
    assert reconstructors[2].status == "running"


def test_converge_starts_the_lowest_containers_first() -> None:
    events: list[str] = []
    localizers = [
        FakeContainer("localizer", "exited", events, container_number=2),
        FakeContainer("localizer", "exited", events, container_number=1),
        FakeContainer("localizer", "exited", events, container_number=3),
    ]
    reconstructors = make_containers("reconstructor", "exited", events, 3)
    containers = {"localizer": localizers, "reconstructor": reconstructors}

    converge(containers, 2, 1)

    assert events == ["localizer-1:start", "localizer-2:start", "reconstructor-1:start"]
