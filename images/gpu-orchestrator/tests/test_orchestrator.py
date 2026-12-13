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
from placeframe_lease_server_client import Queue

from fakes import BlockingStopContainer, FakeContainer, SleepRecorder, boot_the_loop, make_containers

LOOP_LOGGER = "gpu_orchestrator.orchestrator"
SETTINGS_LOGGER = "gpu_orchestrator.settings"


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
    ("heartbeat", "queued", "in_flight", "expected_localizers", "expected_reconstructors", "expected_events"),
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
    expected_localizers: int,
    expected_reconstructors: int,
    expected_events: list[str],
) -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, script=[Queue(queued=queued, in_flight=in_flight, paused=0)])
    if heartbeat:
        simulate_heartbeat(orchestrator)

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_localizers == expected_localizers
        assert orchestrator.desired_reconstructors == expected_reconstructors
        assert events == expected_events
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("heartbeat", "queued", "expected_localizers", "expected_reconstructors", "expected_events"),
    [
        (True, 5, 2, 0, ["localizer-1:start", "localizer-2:start"]),
        (True, 0, 2, 0, ["localizer-1:start", "localizer-2:start"]),
        (False, 5, 0, 2, ["reconstructor-1:start", "reconstructor-2:start"]),
        (False, 0, 1, 0, ["localizer-1:start"]),
    ],
)
async def test_k2_floating_cells(
    heartbeat: bool,
    queued: int,
    expected_localizers: int,
    expected_reconstructors: int,
    expected_events: list[str],
) -> None:
    events: list[str] = []
    containers = {
        "localizer": make_containers("localizer", "exited", events, 2),
        "reconstructor": make_containers("reconstructor", "exited", events, 2),
    }
    orchestrator, _, _ = boot_the_loop(
        events, script=[Queue(queued=queued, in_flight=0, paused=0)], containers=containers, gpu_slots=2
    )
    if heartbeat:
        simulate_heartbeat(orchestrator)

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_localizers == expected_localizers
        assert orchestrator.desired_reconstructors == expected_reconstructors
        assert events == expected_events
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_pins_hold_their_reservations_under_demand() -> None:
    events: list[str] = []
    containers = {
        "localizer": make_containers("localizer", "exited", events, 3),
        "reconstructor": make_containers("reconstructor", "exited", events, 3),
    }
    orchestrator, _, _ = boot_the_loop(
        events,
        script=[Queue(queued=10, in_flight=0, paused=0)],
        containers=containers,
        gpu_slots=3,
        pinned_localizers=2,
        pinned_reconstructors=1,
    )
    simulate_heartbeat(orchestrator)

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_localizers == 2
        assert orchestrator.desired_reconstructors == 1
        assert events == ["localizer-1:start", "localizer-2:start", "reconstructor-1:start"]
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_pins_run_unconditionally_on_an_empty_queue() -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, pinned_reconstructors=1)

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_localizers == 0
        assert orchestrator.desired_reconstructors == 1
        assert events == ["reconstructor-1:start"]
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_a_full_pin_to_the_localizer_never_runs_reconstruction() -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, script=[Queue(queued=5, in_flight=0, paused=0)], pinned_localizers=1)

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_localizers == 1
        assert orchestrator.desired_reconstructors == 0
        assert events == ["localizer-1:start"]

        simulate_heartbeat(orchestrator)
        await poke_for_a_pass(orchestrator)
        assert orchestrator.desired_reconstructors == 0
        assert orchestrator.desired_localizers == 1
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_localization_demand_does_not_starve_a_pinned_reconstructor() -> None:
    events: list[str] = []
    containers = {
        "localizer": make_containers("localizer", "exited", events, 2),
        "reconstructor": make_containers("reconstructor", "exited", events, 2),
    }
    orchestrator, _, _ = boot_the_loop(
        events,
        script=[Queue(queued=5, in_flight=0, paused=0)],
        containers=containers,
        gpu_slots=2,
        pinned_reconstructors=1,
    )
    simulate_heartbeat(orchestrator)

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_localizers == 1
        assert orchestrator.desired_reconstructors == 1
        assert events == ["localizer-1:start", "reconstructor-1:start"]
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_a_pin_holds_the_warm_door_so_no_floating_warm_replica_starts() -> None:
    events: list[str] = []
    containers = {
        "localizer": make_containers("localizer", "exited", events, 2),
        "reconstructor": make_containers("reconstructor", "exited", events, 2),
    }
    orchestrator, _, _ = boot_the_loop(events, containers=containers, gpu_slots=2, pinned_localizers=1)

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_localizers == 1
        assert orchestrator.desired_reconstructors == 0
        assert events == ["localizer-1:start"]
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    (
        "heartbeat",
        "queued",
        "gpu_slots",
        "pinned_localizers",
        "pinned_reconstructors",
        "expected_localizers",
        "expected_reconstructors",
        "expected_events",
    ),
    [
        (
            True,
            5,
            4,
            0,
            0,
            2,
            2,
            ["localizer-1:start", "localizer-2:start", "reconstructor-1:start", "reconstructor-2:start"],
        ),
        (True, 0, 4, 0, 0, 2, 0, ["localizer-1:start", "localizer-2:start"]),
        (
            False,
            5,
            4,
            0,
            0,
            0,
            4,
            [
                "reconstructor-1:start",
                "reconstructor-2:start",
                "reconstructor-3:start",
                "reconstructor-4:start",
            ],
        ),
        (False, 0, 4, 0, 0, 1, 0, ["localizer-1:start"]),
        (
            True,
            5,
            6,
            1,
            1,
            3,
            3,
            [
                "localizer-1:start",
                "localizer-2:start",
                "localizer-3:start",
                "reconstructor-1:start",
                "reconstructor-2:start",
                "reconstructor-3:start",
            ],
        ),
        (True, 5, 3, 0, 0, 2, 1, ["localizer-1:start", "localizer-2:start", "reconstructor-1:start"]),
    ],
)
async def test_k3_split_cells(
    heartbeat: bool,
    queued: int,
    gpu_slots: int,
    pinned_localizers: int,
    pinned_reconstructors: int,
    expected_localizers: int,
    expected_reconstructors: int,
    expected_events: list[str],
) -> None:
    events: list[str] = []
    containers = {
        "localizer": make_containers("localizer", "exited", events, gpu_slots),
        "reconstructor": make_containers("reconstructor", "exited", events, gpu_slots),
    }
    orchestrator, _, _ = boot_the_loop(
        events,
        script=[Queue(queued=queued, in_flight=0, paused=0)],
        containers=containers,
        gpu_slots=gpu_slots,
        pinned_localizers=pinned_localizers,
        pinned_reconstructors=pinned_reconstructors,
    )
    if heartbeat:
        simulate_heartbeat(orchestrator)

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_localizers == expected_localizers
        assert orchestrator.desired_reconstructors == expected_reconstructors
        assert events == expected_events
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_a_localizer_started_beyond_the_slice_yields_to_batch_demand(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    events: list[str] = []
    monkeypatch.setattr(orchestrator_module, "sleep", SleepRecorder(events))
    containers = {
        "localizer": make_containers("localizer", "exited", events, 4),
        "reconstructor": make_containers("reconstructor", "exited", events, 4),
    }
    idle = Queue(queued=0, in_flight=0, paused=0)
    busy = Queue(queued=5, in_flight=0, paused=0)
    orchestrator, _, clock = boot_the_loop(
        events, script=[idle, busy], containers=containers, gpu_slots=4
    )
    simulate_heartbeat(orchestrator)

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_localizers == 2
        clock.advance(601)
        await poke_for_a_pass(orchestrator)
        assert orchestrator.desired_localizers == 0
        assert orchestrator.desired_reconstructors == 4
        assert events == [
            "localizer-1:start",
            "localizer-2:start",
            f"sleep:{LOCALIZATION_DRAIN_SECONDS}",
            "localizer-2:stop",
            "localizer-2:wait",
            f"sleep:{LOCALIZATION_DRAIN_SECONDS}",
            "localizer-1:stop",
            "localizer-1:wait",
            "reconstructor-1:start",
            "reconstructor-2:start",
            "reconstructor-3:start",
            "reconstructor-4:start",
        ]
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_the_warm_door_yields_to_batch_demand() -> None:
    events: list[str] = []
    containers = {
        "localizer": make_containers("localizer", "exited", events, 2),
        "reconstructor": make_containers("reconstructor", "exited", events, 2),
    }
    orchestrator, _, _ = boot_the_loop(
        events, script=[Queue(queued=5, in_flight=0, paused=0)], containers=containers, gpu_slots=2
    )

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_localizers == 0
        assert orchestrator.desired_reconstructors == 2
        assert events == ["reconstructor-1:start", "reconstructor-2:start"]
    finally:
        await stop_the_loop(task)


def test_boot_pins_above_the_slots_clamp_to_their_sum(caplog: pytest.LogCaptureFixture) -> None:
    events: list[str] = []
    with caplog.at_level(logging.ERROR, logger=SETTINGS_LOGGER):
        orchestrator, _, _ = boot_the_loop(events, gpu_slots=2, pinned_localizers=2, pinned_reconstructors=2)

    assert orchestrator.policy.pinned_localizers == 2
    assert orchestrator.policy.pinned_reconstructors == 0
    assert "exceeds GPU_SLOTS" in caplog.text


def test_boot_pins_below_the_floor_clamp_to_the_floor(caplog: pytest.LogCaptureFixture) -> None:
    events: list[str] = []
    with caplog.at_level(logging.ERROR, logger=SETTINGS_LOGGER):
        orchestrator, _, _ = boot_the_loop(events, pinned_localizers=-1, pinned_reconstructors=-3)

    assert orchestrator.policy.pinned_localizers == 0
    assert orchestrator.policy.pinned_reconstructors == 0
    assert "PINNED_LOCALIZERS=-1 below floor" in caplog.text
    assert "PINNED_RECONSTRUCTORS=-3 below floor" in caplog.text


@pytest.mark.asyncio
async def test_the_pass_publishes_the_observations_to_the_state() -> None:
    events: list[str] = []
    containers = {
        "localizer": [
            FakeContainer("localizer", "running", events),
            FakeContainer("localizer", "running", events, container_number=2, health_status="starting"),
            FakeContainer("localizer", "exited", events, container_number=3),
        ],
        "reconstructor": [FakeContainer("reconstructor", "exited", events)],
    }
    orchestrator, _, _ = boot_the_loop(events, containers=containers, gpu_slots=3)
    # Stamp the heartbeat without the poke: a poke would run a second pass whose
    # observation sees the containers the first pass started
    orchestrator.heartbeat_at = orchestrator.clock()

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.containers["localizer"][0] is containers["localizer"][0]
        assert orchestrator.containers["reconstructor"][0] is containers["reconstructor"][0]
        assert len(orchestrator.healthy_localizers) == 1
        assert orchestrator.healthy_localizers[0] is containers["localizer"][0]
    finally:
        await stop_the_loop(task)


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
async def test_a_poke_pass_reuses_the_cached_queue() -> None:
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
async def test_a_failed_poll_keeps_the_previous_queue(caplog: pytest.LogCaptureFixture) -> None:
    events: list[str] = []
    orchestrator, _, clock = boot_the_loop(
        events, script=[Queue(queued=2, in_flight=1, paused=0), ConnectError("unreachable")]
    )

    with caplog.at_level(logging.INFO, logger=LOOP_LOGGER):
        task = await start_the_loop(orchestrator)
        try:
            clock.advance(15)
            await poke_for_a_pass(orchestrator)
        finally:
            await stop_the_loop(task)

    assert orchestrator.queue == Queue(queued=2, in_flight=1, paused=0)
    assert "queue poll failed" in caplog.text


@pytest.mark.asyncio
async def test_localization_demand_beats_queue_demand() -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(
        events,
        script=[Queue(queued=3, in_flight=0, paused=0)],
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
    busy = Queue(queued=3, in_flight=0, paused=0)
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
    orchestrator, _, _ = boot_the_loop(events, script=[Queue(queued=0, in_flight=1, paused=0)])

    task = await start_the_loop(orchestrator)
    try:
        assert events == ["reconstructor-1:start"]
    finally:
        await stop_the_loop(task)


@pytest.mark.asyncio
async def test_a_paused_queue_exerts_no_batch_demand() -> None:
    events: list[str] = []
    orchestrator, _, _ = boot_the_loop(events, script=[Queue(queued=0, in_flight=0, paused=3)])

    task = await start_the_loop(orchestrator)
    try:
        assert orchestrator.desired_reconstructors == 0
        assert events == ["localizer-1:start"]
    finally:
        await stop_the_loop(task)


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
        script=[Queue(queued=1, in_flight=0, paused=0)],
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
    orchestrator, _, _ = boot_the_loop(events, poll_interval_seconds=3600)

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
