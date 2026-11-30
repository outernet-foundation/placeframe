from __future__ import annotations

from asyncio import new_event_loop
from collections.abc import Coroutine
from uuid import UUID, uuid4

from placeframe_lease_server_client import ProgressUpdate, ReconstructionPhase

from reconstructor.progress_publisher import PublisherState, declare, flush


class StubApi:
    def __init__(self) -> None:
        self.updates: list[ProgressUpdate] = []

    def update_progress(self, reconstruction_id: UUID, update: ProgressUpdate) -> Coroutine[None, None, None]:
        self.updates.append(update)

        async def recorded() -> None:
            pass

        return recorded()


def test_declare_flushes_the_complete_display_state() -> None:
    stub = StubApi()
    publisher = _build_publisher(stub)

    declare(publisher, ReconstructionPhase.EXTRACTING_FEATURES, 1968, 64)

    assert len(stub.updates) == 1
    assert stub.updates[0].phase == ReconstructionPhase.EXTRACTING_FEATURES
    assert stub.updates[0].progress_current == 64
    assert stub.updates[0].progress_total == 1968
    assert stub.updates[0].progress_attempt == 1


def test_declare_overwrites_the_label_and_the_numbers_together() -> None:
    stub = StubApi()
    publisher = _build_publisher(stub)
    declare(publisher, ReconstructionPhase.EXTRACTING_FEATURES, 1968, 64)

    declare(publisher, ReconstructionPhase.CANONICALIZING_IMAGES, 5, 2)

    assert len(stub.updates) == 2
    assert stub.updates[1].phase == ReconstructionPhase.CANONICALIZING_IMAGES
    assert stub.updates[1].progress_current == 2
    assert stub.updates[1].progress_total == 5
    assert stub.updates[1].progress_attempt == 1


def test_declare_without_numbers_writes_the_phase_alone() -> None:
    stub = StubApi()
    publisher = _build_publisher(stub)

    declare(publisher, ReconstructionPhase.TRAINING_OPQ_MATRIX, None, None)

    assert len(stub.updates) == 1
    assert stub.updates[0].phase == ReconstructionPhase.TRAINING_OPQ_MATRIX
    assert stub.updates[0].progress_current is None
    assert stub.updates[0].progress_total is None


def test_fresh_job_flush_self_drops_without_a_phase() -> None:
    stub = StubApi()
    publisher = _build_publisher(stub)

    flush(publisher)

    assert stub.updates == []


def _build_publisher(stub: StubApi) -> PublisherState:
    return PublisherState(
        api=stub,
        loop=new_event_loop(),
        reconstruction_id=uuid4(),
        lease_attempt=1,
    )
