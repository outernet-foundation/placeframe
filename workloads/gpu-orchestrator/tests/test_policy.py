from __future__ import annotations

import logging

import pytest
from gpu_orchestrator.orchestrator import QueueSample

from fakes import boot_the_loop

IDLE_WINDOW = 600


def test_localization_demand_expires_with_the_idle_window() -> None:
    orchestrator, _, clock = boot_the_loop([])
    assert orchestrator.localization_demand_active() is False
    orchestrator.record_heartbeat()
    assert orchestrator.localization_demand_active() is True
    clock.advance(IDLE_WINDOW)
    assert orchestrator.localization_demand_active() is True
    clock.advance(0.001)
    assert orchestrator.localization_demand_active() is False


def test_reconstruction_demand_counts_queued_and_in_flight() -> None:
    orchestrator, _, _ = boot_the_loop([])
    orchestrator.queue_sample = QueueSample(queued=1, in_flight=0)
    assert orchestrator.reconstruction_demand_active() is True
    orchestrator.queue_sample = QueueSample(queued=0, in_flight=1)
    assert orchestrator.reconstruction_demand_active() is True
    orchestrator.queue_sample = QueueSample(queued=0, in_flight=0)
    assert orchestrator.reconstruction_demand_active() is False


def test_set_policy_values_mutates_the_five_knobs_with_old_to_new_logs(caplog: pytest.LogCaptureFixture) -> None:
    orchestrator, _, _ = boot_the_loop([])

    with caplog.at_level(logging.INFO, logger="gpu_orchestrator.orchestrator"):
        orchestrator.set_policy_values(
            idle_window_s=120,
            poll_interval_s=30,
            gpu_slots=2,
            localizer_provision=1,
            reconstructor_provision=0,
        )

    assert orchestrator.state.idle_window_s == 120
    assert orchestrator.state.poll_interval_s == 30
    assert orchestrator.state.gpu_slots == 2
    assert orchestrator.state.localizer_provision == 1
    assert orchestrator.state.reconstructor_provision == 0
    assert "idle window old=600s new=120s" in caplog.text
    assert "poll interval old=15s new=30s" in caplog.text
    assert "gpu slots old=1 new=2" in caplog.text
    assert "reconstructor provision old=1 new=0" in caplog.text
    assert "localizer provision" not in caplog.text


def test_boot_values_stay_fixed_while_the_effective_values_mutate() -> None:
    orchestrator, _, _ = boot_the_loop(
        [], gpu_slots=2, localizer_provision=0, reconstructor_provision=2, idle_window_s=120, poll_interval_s=30
    )

    orchestrator.set_policy_values(
        idle_window_s=600,
        poll_interval_s=15,
        gpu_slots=1,
        localizer_provision=1,
        reconstructor_provision=1,
    )

    assert orchestrator.boot_gpu_slots == 2
    assert orchestrator.boot_localizer_provision == 0
    assert orchestrator.boot_reconstructor_provision == 2
    assert orchestrator.boot_idle_window_s == 120
    assert orchestrator.boot_poll_interval_s == 30
    assert orchestrator.state.gpu_slots == 1
    assert orchestrator.state.localizer_provision == 1
    assert orchestrator.state.reconstructor_provision == 1
    assert orchestrator.state.idle_window_s == 600
    assert orchestrator.state.poll_interval_s == 15
