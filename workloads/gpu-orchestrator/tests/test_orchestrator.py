from __future__ import annotations

import asyncio
import logging
from asyncio import CancelledError
from contextlib import suppress
from threading import Event
from time import monotonic

import pytest
from gpu_orchestrator import orchestrator as orchestrator_module
from gpu_orchestrator.orchestrator import (
    LOCALIZATION_DRAIN_SECONDS,
    QUEUE_POLL_TIMEOUT_S,
    RECONSTRUCTOR_STOP_TIMEOUT_S,
    OrchestratorState,
    run_forever,
)
from httpx import ConnectError
from placeframe_lease_server_client import QueueState

from fakes import BlockingStopContainer, FakeContainer, SleepRecorder, boot_the_loop, make_instances

LOOP_LOGGER = "gpu_orchestrator.orchestrator"


async def a_pass_completes(orchestrator: OrchestratorState) -> None:
    # The loop stamps last_pass_at at the end of each pass
    deadline = monotonic() + 5.0
    while orchestrator.last_pass_at is None:
        assert monotonic() < deadline, "a reconcile pass did not complete"
        await asyncio.sleep(0.01)


async def start_the_loop(orchestrator: OrchestratorState) -> asyncio.Task[None]:
    task = asyncio.create_task(run_forever(orchestrator))
    await a_pass_completes(orchestrator)
    return task


async def poke_for_a_pass(orchestrator: OrchestratorState) -> None:
    orchestrator.last_pass_at = None
    orchestrator.poke.set()
    await a_pass_completes(orchestrator)


async def stop_the_loop(task: asyncio.Task[None]) -> None:
    task.cancel()
    with suppress(CancelledError):
        await task


def simulate_heartbeat(orchestrator: OrchestratorState) -> None:
    # Loop tests simulate the demand signal without the HTTP surface
    orchestrator.heartbeat_at = orchestrator.clock()
    orchestrator.poke.set()


async def await_a_failed_pass(caplog: pytest.LogCaptureFixture) -> None:
    deadline = monotonic() + 5.0
    while not any("reconcile pass failed" in record.message for record in caplog.records):
        assert monotonic() < deadline, "a reconcile pass did not fail"
        await asyncio.sleep(0.01)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("heartbeat", "queued", "in_flight", "expected_local", "expected_recon", "expected_events"),
    [
        (True, 0, 0, 1, 0, ["localizer-1:start"]),
        (True, 3, 0, 1, 0, ["localizer-1:start"]),
        (False, 3, 0, 0, 1, ["reconstructor-1:start"]),
        (False, 0, 1, 0, 1, ["reconstructor-1:start"]),
        (False, 0, 0, 1, 0, ["localizer-1:start"]),
    ],
)
async def test_k1_equivalence_matches_the_shipped_truth_table(
    heartbeat: bool,
    queued: int,
    in_flight: int,
    expected_local: int,
    expected_recon: int,
    expected_events: list[str],
) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, script=[QueueState(queued=queued, in_flight=in_flight, paused=0)])
    if heartbeat:
        simulate_heartbeat(orchestrator)

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_local == expected_local
        assert orchestrator.desired_recon == expected_recon
        assert events == expected_events
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("heartbeat", "queued", "expected_local", "expected_recon", "expected_events"),
    [
        (True, 5, 1, 1, ["localizer-1:start", "reconstructor-1:start"]),
        (True, 0, 1, 0, ["localizer-1:start"]),
        (False, 5, 0, 1, ["reconstructor-1:start"]),
        (False, 0, 1, 0, ["localizer-1:start"]),
    ],
)
async def test_k2_decision_cells(
    heartbeat: bool,
    queued: int,
    expected_local: int,
    expected_recon: int,
    expected_events: list[str],
) -> None:
    events: list[str] = []
    containers = {
        "localizer": make_instances("localizer", "exited", events, 2),
        "reconstructor": make_instances("reconstructor", "exited", events, 2),
    }
    orchestrator, _, _ = boot_the_loop(
        events, script=[QueueState(queued=queued, in_flight=0, paused=0)], containers=containers, gpu_slots=2
    )
    if heartbeat:
        simulate_heartbeat(orchestrator)

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_local == expected_local
        assert orchestrator.desired_recon == expected_recon
        assert events == expected_events
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_k3_provisions_two_one_split_ten_queued() -> None:
    events: list[str] = []
    containers = {
        "localizer": make_instances("localizer", "exited", events, 3),
        "reconstructor": make_instances("reconstructor", "exited", events, 3),
    }
    orchestrator, _, _ = boot_the_loop(
        events,
        script=[QueueState(queued=10, in_flight=0, paused=0)],
        containers=containers,
        gpu_slots=3,
        localizer_provision=2,
        reconstructor_provision=1,
    )
    simulate_heartbeat(orchestrator)

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_local == 2
        assert orchestrator.desired_recon == 1
        assert events == ["localizer-1:start", "localizer-2:start", "reconstructor-1:start"]
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_a_zero_localizer_provision_pauses_the_class_under_localization_demand() -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, localizer_provision=0)
    simulate_heartbeat(orchestrator)

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_local == 0
        assert orchestrator.desired_recon == 0
        assert events == []
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_a_zero_reconstructor_provision_pauses_the_class_under_batch_demand() -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(
        events, script=[QueueState(queued=5, in_flight=0, paused=0)], reconstructor_provision=0
    )

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_local == 0
        assert orchestrator.desired_recon == 0
        assert events == []
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_the_warm_door_yields_to_a_zero_localizer_provision() -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, localizer_provision=0)

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_local == 0
        assert orchestrator.desired_recon == 0
        assert events == []
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_a_shrunken_pool_clamps_effective_slots_with_one_error_per_rising_edge(
    caplog: pytest.LogCaptureFixture,
) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, script=[QueueState(queued=5, in_flight=0, paused=0)], gpu_slots=2)
    simulate_heartbeat(orchestrator)

    with caplog.at_level(logging.ERROR, logger=LOOP_LOGGER):
        task = await start_the_loop(orchestrator)
        try:
            await poke_for_a_pass(orchestrator)
        finally:
            await stop_the_loop(task)

    assert orchestrator.effective_slots == 1
    assert orchestrator.desired_local == 1
    assert orchestrator.desired_recon == 0
    clamp_errors = [record for record in caplog.records if "exceeds the created pool" in record.message]
    assert len(clamp_errors) == 1
    assert "GPU_SLOTS=2" in clamp_errors[0].message
    assert "localizer=1" in clamp_errors[0].message
    assert "reconstructor=1" in clamp_errors[0].message
    assert "effective slots=1" in clamp_errors[0].message
    assert "boatyard.values.yaml" in clamp_errors[0].message


@pytest.mark.asyncio
async def test_the_first_pass_polls_and_converges_the_resting_state() -> None:
    events: list[str] = []
    orchestrator, queue_api, _ = boot_the_loop(events)

    task = await start_the_loop(orchestrator)
    try:
        assert queue_api.calls == 1
        assert queue_api.timeouts == [QUEUE_POLL_TIMEOUT_S]
        assert events == ["localizer-1:start"]
        assert orchestrator.last_pass_at is not None
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_a_poke_pass_reuses_the_cached_queue_sample() -> None:
    events: list[str] = []
    orchestrator, queue_api, _ = boot_the_loop(events)

    task = await start_the_loop(orchestrator)
    try:
        await poke_for_a_pass(orchestrator)
        assert queue_api.calls == 1
        assert events == ["localizer-1:start"]
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_the_poll_cadence_refetches_the_sample() -> None:
    events: list[str] = []
    orchestrator, queue_api, clock = boot_the_loop(events)

    task = await start_the_loop(orchestrator)
    try:
        clock.advance(15)
        await poke_for_a_pass(orchestrator)
        assert queue_api.calls == 2
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_a_failed_poll_holds_the_last_sample(caplog: pytest.LogCaptureFixture) -> None:
    events: list[str] = []
    orchestrator, _, clock = boot_the_loop(
        events, script=[QueueState(queued=2, in_flight=1, paused=0), ConnectError("unreachable")]
    )

    with caplog.at_level(logging.INFO, logger=LOOP_LOGGER):
        task = await start_the_loop(orchestrator)
        try:
            clock.advance(15)
            await poke_for_a_pass(orchestrator)
        finally:
            await stop_the_loop(task)

    assert orchestrator.queue_sample == QueueState(queued=2, in_flight=1, paused=0)
    assert "queue-state poll failed" in caplog.text


@pytest.mark.asyncio
async def test_localization_demand_beats_queue_demand() -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(
        events,
        script=[QueueState(queued=3, in_flight=0, paused=0)],
        containers={
            "localizer": [FakeContainer("localizer", "exited", events)],
            "reconstructor": [FakeContainer("reconstructor", "running", events)],
        },
    )

    simulate_heartbeat(orchestrator)
    task = await start_the_loop(orchestrator)
    try:
        assert events == [
            f"reconstructor-1:stop(timeout={RECONSTRUCTOR_STOP_TIMEOUT_S})",
            "reconstructor-1:wait",
            "localizer-1:start",
        ]
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_heartbeat_expiry_hands_the_slot_back_to_reconstruction(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(orchestrator_module, "sleep", SleepRecorder(events))
    busy = QueueState(queued=3, in_flight=0, paused=0)
    orchestrator, _, clock = boot_the_loop(events, script=[busy, busy])

    simulate_heartbeat(orchestrator)
    task = await start_the_loop(orchestrator)
    try:
        clock.advance(601)
        await poke_for_a_pass(orchestrator)
        assert events == [
            "localizer-1:start",
            f"sleep:{LOCALIZATION_DRAIN_SECONDS}",
            "localizer-1:stop",
            "localizer-1:wait",
            "reconstructor-1:start",
        ]
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_in_flight_work_keeps_reconstruction_running() -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, script=[QueueState(queued=0, in_flight=1, paused=0)])

    task = await start_the_loop(orchestrator)
    try:
        assert events == ["reconstructor-1:start"]
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_held_out_hint_logs_once_per_rising_edge(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    events: list[str] = []
    monkeypatch.setattr(orchestrator_module, "sleep", SleepRecorder(events))
    busy = QueueState(queued=2, in_flight=0, paused=0)
    orchestrator, _, clock = boot_the_loop(events, script=[busy, busy])

    with caplog.at_level(logging.INFO, logger=LOOP_LOGGER):
        simulate_heartbeat(orchestrator)
        task = await start_the_loop(orchestrator)
        try:
            clock.advance(601)
            await poke_for_a_pass(orchestrator)
            simulate_heartbeat(orchestrator)
            await poke_for_a_pass(orchestrator)
        finally:
            await stop_the_loop(task)

    hints = [record for record in caplog.records if "held-out GPU demand" in record.message]
    assert len(hints) == 2
    assert all("GPU_SLOTS" in record.message for record in hints)
    assert "LOCALIZER_PROVISION" in hints[0].message
    assert "RECONSTRUCTOR_PROVISION" in hints[0].message
    assert "boatyard.values.yaml" in hints[0].message


@pytest.mark.asyncio
async def test_a_pass_awaits_the_full_transition_before_returning(monkeypatch: pytest.MonkeyPatch) -> None:
    events: list[str] = []
    monkeypatch.setattr(orchestrator_module, "sleep", SleepRecorder(events))
    entered = Event()
    release = Event()
    localizer = BlockingStopContainer("localizer", "running", events, entered, release)
    reconstructor = FakeContainer("reconstructor", "exited", events)
    orchestrator, _, _ = boot_the_loop(
        events,
        script=[QueueState(queued=1, in_flight=0, paused=0)],
        containers={"localizer": [localizer], "reconstructor": [reconstructor]},
    )

    task = asyncio.create_task(run_forever(orchestrator))
    try:
        # Offload the blocking wait: waiting on the loop thread would starve the very
        # task this test is observing
        assert await asyncio.to_thread(entered.wait, 5)
        assert not task.done()

        release.set()
        await a_pass_completes(orchestrator)
        assert events == [
            f"sleep:{LOCALIZATION_DRAIN_SECONDS}",
            "localizer-1:stop",
            "localizer-1:wait",
            "reconstructor-1:start",
        ]
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_run_forever_wakes_on_a_poke_before_the_poll_interval() -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, poll_interval_s=3600)

    task = await start_the_loop(orchestrator)
    try:
        orchestrator.last_pass_at = None
        simulate_heartbeat(orchestrator)
        await a_pass_completes(orchestrator)
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_run_forever_logs_a_failed_pass_and_keeps_going(caplog: pytest.LogCaptureFixture) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, script=[ValueError("boom")])

    with caplog.at_level(logging.INFO, logger=LOOP_LOGGER):
        task = asyncio.create_task(run_forever(orchestrator))
        try:
            await await_a_failed_pass(caplog)
            assert events == []

            await poke_for_a_pass(orchestrator)
            assert events == ["localizer-1:start"]
        finally:
            await stop_the_loop(task)

    failures = [record for record in caplog.records if "reconcile pass failed" in record.message]
    assert len(failures) == 1
