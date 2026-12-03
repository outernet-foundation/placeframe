from __future__ import annotations

from gpu_orchestrator.orchestrator import (
    localization_demand_active,
    reconstruction_demand_active,
)
from placeframe_lease_server_client import QueueState

from fakes import boot_the_loop

IDLE_WINDOW = 600


def test_localization_demand_expires_with_the_idle_window() -> None:
    orchestrator, _, clock = boot_the_loop([])
    assert localization_demand_active(orchestrator) is False
    orchestrator.heartbeat_at = orchestrator.clock()
    orchestrator.poke.set()
    assert localization_demand_active(orchestrator) is True
    clock.advance(IDLE_WINDOW)
    assert localization_demand_active(orchestrator) is True
    clock.advance(0.001)
    assert localization_demand_active(orchestrator) is False


def test_reconstruction_demand_counts_queued_and_in_flight() -> None:
    orchestrator, _, _ = boot_the_loop([])
    orchestrator.queue_sample = QueueState(queued=1, in_flight=0, paused=0)
    assert reconstruction_demand_active(orchestrator) is True
    orchestrator.queue_sample = QueueState(queued=0, in_flight=1, paused=0)
    assert reconstruction_demand_active(orchestrator) is True
    orchestrator.queue_sample = QueueState(queued=0, in_flight=0, paused=3)
    assert reconstruction_demand_active(orchestrator) is False
    orchestrator.queue_sample = QueueState(queued=0, in_flight=0, paused=0)
    assert reconstruction_demand_active(orchestrator) is False
