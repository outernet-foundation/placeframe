from __future__ import annotations

import logging

import pytest
from gpu_orchestrator import orchestrator as orchestrator_module
from gpu_orchestrator.orchestrator import (
    LOCALIZATION_DRAIN_SECONDS,
    RECONSTRUCTOR_STOP_TIMEOUT_S,
    OrchestratorState,
    converge,
    running_counts,
)

from fakes import FakeContainer, SleepRecorder, boot_the_loop, make_instances


def boot_actuation(
    events: list[str], localizer_status: str, reconstructor_status: str
) -> tuple[OrchestratorState, FakeContainer, FakeContainer]:
    localizer = FakeContainer("localizer", localizer_status, events)
    reconstructor = FakeContainer("reconstructor", reconstructor_status, events)
    orchestrator, _, _ = boot_the_loop(events, containers={"localizer": [localizer], "reconstructor": [reconstructor]})
    return orchestrator, localizer, reconstructor


def test_converge_to_reconstructor_drains_before_the_interactive_stop(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(orchestrator_module, "sleep", SleepRecorder(events))
    orchestrator, _, _ = boot_actuation(events, localizer_status="running", reconstructor_status="exited")

    converge(orchestrator, 0, 1)

    assert events == [
        f"sleep:{LOCALIZATION_DRAIN_SECONDS}",
        "localizer-1:stop",
        "localizer-1:wait",
        "reconstructor-1:start",
    ]


def test_converge_to_localizer_stops_the_batch_class_with_an_explicit_timeout() -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_actuation(events, localizer_status="exited", reconstructor_status="running")

    converge(orchestrator, 1, 0)

    assert events == [
        f"reconstructor-1:stop(timeout={RECONSTRUCTOR_STOP_TIMEOUT_S})",
        "reconstructor-1:wait",
        "localizer-1:start",
    ]


def test_converge_on_the_desired_state_is_a_no_op() -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_actuation(events, localizer_status="running", reconstructor_status="exited")

    converge(orchestrator, 1, 0)

    assert events == []


def test_converge_logs_one_actuation_line_per_start_and_stop(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[str] = []
    monkeypatch.setattr(orchestrator_module, "sleep", SleepRecorder(events))
    orchestrator, _, _ = boot_actuation(events, localizer_status="running", reconstructor_status="exited")

    with caplog.at_level(logging.INFO, logger="gpu_orchestrator.orchestrator"):
        converge(orchestrator, 0, 1)

    actuations = [record.message for record in caplog.records if record.message.startswith(("stopping ", "starting "))]
    assert actuations == [
        "stopping localizer container placeframe-core-cuda-localizer-1 desired=0",
        "starting reconstructor container placeframe-core-cuda-reconstructor-1 desired=1",
    ]


def test_converge_on_the_desired_state_logs_no_actuation(caplog: pytest.LogCaptureFixture) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_actuation(events, localizer_status="running", reconstructor_status="exited")

    with caplog.at_level(logging.INFO, logger="gpu_orchestrator.orchestrator"):
        converge(orchestrator, 1, 0)

    actuations = [record.message for record in caplog.records if record.message.startswith(("stopping ", "starting "))]
    assert actuations == []


def test_converge_stops_the_extra_when_drift_started_both() -> None:
    events: list[str] = []
    orchestrator, _, reconstructor = boot_actuation(events, localizer_status="running", reconstructor_status="exited")
    reconstructor.start()

    converge(orchestrator, 1, 0)

    assert events == [
        "reconstructor-1:start",
        f"reconstructor-1:stop(timeout={RECONSTRUCTOR_STOP_TIMEOUT_S})",
        "reconstructor-1:wait",
    ]


def test_converge_repairs_an_externally_stopped_container() -> None:
    events: list[str] = []
    orchestrator, localizer, _ = boot_actuation(events, localizer_status="running", reconstructor_status="exited")
    localizer.stop()

    converge(orchestrator, 1, 0)

    assert events == ["localizer-1:stop", "localizer-1:start"]


def test_converge_starts_both_classes_at_count_one() -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_actuation(events, localizer_status="created", reconstructor_status="created")

    converge(orchestrator, 1, 1)

    assert events == ["localizer-1:start", "reconstructor-1:start"]


def test_converge_stops_the_highest_localizer_instances_first(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(orchestrator_module, "sleep", SleepRecorder(events))
    localizers = [
        FakeContainer("localizer", "running", events, instance_number=3),
        FakeContainer("localizer", "running", events, instance_number=1),
        FakeContainer("localizer", "running", events, instance_number=2),
    ]
    reconstructors = make_instances("reconstructor", "exited", events, 1)
    orchestrator, _, _ = boot_the_loop(events, containers={"localizer": localizers, "reconstructor": reconstructors})

    converge(orchestrator, 1, 0)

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


def test_converge_stops_the_highest_reconstructor_instances_first() -> None:
    events: list[str] = []
    reconstructors = [
        FakeContainer("reconstructor", "running", events, instance_number=2),
        FakeContainer("reconstructor", "running", events, instance_number=3),
        FakeContainer("reconstructor", "running", events, instance_number=1),
    ]
    localizers = make_instances("localizer", "exited", events, 1)
    orchestrator, _, _ = boot_the_loop(events, containers={"localizer": localizers, "reconstructor": reconstructors})

    converge(orchestrator, 0, 1)

    assert events == [
        f"reconstructor-3:stop(timeout={RECONSTRUCTOR_STOP_TIMEOUT_S})",
        "reconstructor-3:wait",
        f"reconstructor-2:stop(timeout={RECONSTRUCTOR_STOP_TIMEOUT_S})",
        "reconstructor-2:wait",
    ]
    assert reconstructors[0].status == "exited"
    assert reconstructors[1].status == "exited"
    assert reconstructors[2].status == "running"


def test_converge_starts_the_lowest_instances_first() -> None:
    events: list[str] = []
    localizers = [
        FakeContainer("localizer", "exited", events, instance_number=2),
        FakeContainer("localizer", "exited", events, instance_number=1),
        FakeContainer("localizer", "exited", events, instance_number=3),
    ]
    reconstructors = make_instances("reconstructor", "exited", events, 3)
    orchestrator, _, _ = boot_the_loop(events, containers={"localizer": localizers, "reconstructor": reconstructors})

    converge(orchestrator, 2, 1)

    assert events == ["localizer-1:start", "localizer-2:start", "reconstructor-1:start"]


def test_converge_with_a_missing_desired_container_raises() -> None:
    events: list[str] = []
    localizer = FakeContainer("localizer", "running", events)
    orchestrator, _, _ = boot_the_loop(events, containers={"localizer": [localizer]})

    with pytest.raises(ValueError, match="reconstructor pool holds 0 instances"):
        converge(orchestrator, 0, 1)


def test_converge_with_a_pool_smaller_than_the_desired_count_raises() -> None:
    events: list[str] = []
    localizers = make_instances("localizer", "exited", events, 2)
    orchestrator, _, _ = boot_the_loop(events, containers={"localizer": localizers})

    with pytest.raises(ValueError, match="localizer pool holds 2 instances but 3 are desired"):
        converge(orchestrator, 3, 0)


def test_running_counts_reports_the_running_total_per_class() -> None:
    events: list[str] = []
    localizers = [
        FakeContainer("localizer", "running", events, instance_number=1),
        FakeContainer("localizer", "exited", events, instance_number=2),
    ]
    reconstructors = make_instances("reconstructor", "exited", events, 1)
    orchestrator, _, _ = boot_the_loop(events, containers={"localizer": localizers, "reconstructor": reconstructors})

    assert running_counts(orchestrator) == {"localizer": 1, "reconstructor": 0}
