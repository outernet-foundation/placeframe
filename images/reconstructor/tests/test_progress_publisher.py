from __future__ import annotations

from asyncio import new_event_loop
from collections.abc import Coroutine
from concurrent.futures import Future
from uuid import UUID, uuid4

import pytest
from placeframe_lease_server_client import ApiException, ProgressUpdate, ReconstructionPhase

from reconstructor import progress_publisher
from reconstructor.progress_publisher import (
    LeaseLostError,
    PublisherState,
    declare,
    flush,
    raise_if_cancelled,
)

_handle_flush_result = progress_publisher.__dict__["_handle_flush_result"]


class StubApi:
    def __init__(self) -> None:
        self.updates: list[ProgressUpdate] = []

    def update_progress(self, reconstruction_id: UUID, update: ProgressUpdate) -> Coroutine[None, None, None]:
        self.updates.append(update)

        async def recorded() -> None:
            pass

        return recorded()


def test_paused_refusal_sets_the_cancellation_flag_and_not_the_lost_flag() -> None:
    publisher = _build_publisher(StubApi())

    _handle_flush_result(publisher, _refusal_future(409, '{"reason": "paused"}'))

    assert publisher.lease_paused is True
    assert publisher.lease_lost_reason is None


def test_superseded_refusal_sets_the_lost_flag_and_not_the_cancellation_flag() -> None:
    publisher = _build_publisher(StubApi())

    _handle_flush_result(publisher, _refusal_future(409, '{"reason": "superseded"}'))

    assert publisher.lease_lost_reason == "superseded"
    assert publisher.lease_paused is False


def test_raise_if_cancelled_raises_on_each_flag() -> None:
    paused_publisher = _build_publisher(StubApi())
    paused_publisher.lease_paused = True

    with pytest.raises(LeaseLostError, match="paused"):
        raise_if_cancelled(paused_publisher)

    stopping_publisher = _build_publisher(StubApi())
    stopping_publisher.stop_event.set()

    with pytest.raises(LeaseLostError, match="worker stopping"):
        raise_if_cancelled(stopping_publisher)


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


def _refusal_future(status: int, body: str) -> Future[None]:
    future: Future[None] = Future()
    future.set_exception(ApiException(status=status, body=body))
    return future
