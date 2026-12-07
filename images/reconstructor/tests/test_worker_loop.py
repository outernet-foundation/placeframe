from __future__ import annotations

import os
from asyncio import run
from dataclasses import dataclass
from importlib import import_module
from threading import Event
from time import sleep
from types import ModuleType
from typing import ClassVar, NoReturn
from uuid import UUID, uuid4

import pytest
from placeframe_core.reconstruction_metrics import ReconstructionMetrics as CoreReconstructionMetrics
from placeframe_core.reconstruction_options import ReconstructionOptions as CoreReconstructionOptions
from placeframe_lease_server_client import (
    ApiClient,
    ErrorRequest,
    FailLeaseRequest,
    Lease,
    LeaseResponse,
    PreemptRequest,
    ProgressUpdate,
    ReconstructionMetrics,
    ReconstructionOptions,
    ReconstructionPhase,
)

from reconstructor.progress_publisher import LeaseLostError, PublisherState, declare
from reconstructor.uploader import UploaderState

STOP_WAKE_SECONDS = 0.05
POLL_INTERVAL_SECONDS = 0.01
GENEROUS_DRAIN_SECONDS = 10.0


class ExitSentinelError(Exception):
    pass


class CapturingEvent(Event):
    instances: ClassVar[list[CapturingEvent]] = []

    def __init__(self) -> None:
        super().__init__()
        CapturingEvent.instances.append(self)


@dataclass(frozen=True)
class LeaseOutcome:
    lease: Lease | None = None
    set_stop: bool = False


class RecordingApi:
    def __init__(self, script: list[LeaseOutcome], timeline: list[str]) -> None:
        self.request_calls = 0
        self.preempts: list[tuple[UUID, int]] = []
        self.succeeds: list[tuple[UUID, int]] = []
        self.fails: list[tuple[UUID, int]] = []
        self.errors: list[tuple[UUID, int]] = []
        self.progress_updates: list[tuple[UUID, ProgressUpdate]] = []
        self._script = list(script)
        self._timeline = timeline

    async def request_lease(self) -> LeaseResponse:
        self.request_calls += 1
        outcome = self._script.pop(0)
        if outcome.set_stop:
            captured_stop_event().set()
        return LeaseResponse(lease=outcome.lease)

    async def preempt_lease(self, reconstruction_id: UUID, preempt_request: PreemptRequest) -> None:
        self._timeline.append(f"preempt:{reconstruction_id}:{preempt_request.lease_attempt}")
        self.preempts.append((reconstruction_id, preempt_request.lease_attempt))

    async def succeed_lease(self, reconstruction_id: UUID, lease_attempt: int, metrics: ReconstructionMetrics) -> None:
        self.succeeds.append((reconstruction_id, lease_attempt))

    async def fail_lease(
        self, reconstruction_id: UUID, lease_attempt: int, fail_lease_request: FailLeaseRequest
    ) -> None:
        self.fails.append((reconstruction_id, lease_attempt))

    async def error_lease(self, reconstruction_id: UUID, lease_attempt: int, error_request: ErrorRequest) -> None:
        self.errors.append((reconstruction_id, lease_attempt))

    async def update_progress(self, reconstruction_id: UUID, progress_update: ProgressUpdate) -> None:
        self.progress_updates.append((reconstruction_id, progress_update))


class RecordingApiFactory:
    def __init__(self, api: RecordingApi) -> None:
        self._api = api

    def __call__(self, api_client: ApiClient) -> RecordingApi:
        return self._api


class PipelineFake:
    def __init__(self) -> None:
        self.calls: list[tuple[UUID, int]] = []


class PausedAbandonPipeline(PipelineFake):
    def __call__(
        self,
        capture_session_id: UUID,
        options: CoreReconstructionOptions,
        publisher: PublisherState,
        uploader: UploaderState,
    ) -> NoReturn:
        self.calls.append((capture_session_id, publisher.lease_attempt))
        raise LeaseLostError("paused")


class UninterruptibleStagePipeline(PipelineFake):
    def __init__(self, release: Event) -> None:
        super().__init__()
        self.finished = False
        self._release = release

    def __call__(
        self,
        capture_session_id: UUID,
        options: CoreReconstructionOptions,
        publisher: PublisherState,
        uploader: UploaderState,
    ) -> CoreReconstructionMetrics:
        self.calls.append((capture_session_id, publisher.lease_attempt))
        captured_stop_event().set()
        self._release.wait()
        self.finished = True
        return CoreReconstructionMetrics(successful=False)


class NeverRunPipeline(PipelineFake):
    def __call__(
        self,
        capture_session_id: UUID,
        options: CoreReconstructionOptions,
        publisher: PublisherState,
        uploader: UploaderState,
    ) -> CoreReconstructionMetrics:
        self.calls.append((capture_session_id, publisher.lease_attempt))
        return CoreReconstructionMetrics(successful=False)


class PromptableUnwindPipeline(PipelineFake):
    def __init__(self, mid_stage_delay: float, pending_delay: float) -> None:
        super().__init__()
        self._mid_stage_delay = mid_stage_delay
        self._pending_delay = pending_delay

    def __call__(
        self,
        capture_session_id: UUID,
        options: CoreReconstructionOptions,
        publisher: PublisherState,
        uploader: UploaderState,
    ) -> NoReturn:
        self.calls.append((capture_session_id, publisher.lease_attempt))
        sleep(self._mid_stage_delay)
        captured_stop_event().set()
        sleep(self._pending_delay)
        raise LeaseLostError("worker stopping")


class SucceedingPipeline(PipelineFake):
    def __call__(
        self,
        capture_session_id: UUID,
        options: CoreReconstructionOptions,
        publisher: PublisherState,
        uploader: UploaderState,
    ) -> CoreReconstructionMetrics:
        self.calls.append((capture_session_id, publisher.lease_attempt))
        return CoreReconstructionMetrics(successful=True)


class StagePublishingPipeline(PipelineFake):
    def __call__(
        self,
        capture_session_id: UUID,
        options: CoreReconstructionOptions,
        publisher: PublisherState,
        uploader: UploaderState,
    ) -> CoreReconstructionMetrics:
        self.calls.append((capture_session_id, publisher.lease_attempt))
        declare(publisher, ReconstructionPhase.CANONICALIZING_IMAGES, 1968, 64)
        return CoreReconstructionMetrics(successful=False)


class ExitStub:
    def __init__(self, timeline: list[str], release: Event | None = None) -> None:
        self.calls: list[int] = []
        self._timeline = timeline
        self._release = release

    def __call__(self, status: int) -> NoReturn:
        self.calls.append(status)
        self._timeline.append(f"exit:{status}")
        if self._release is not None:
            self._release.set()
        raise ExitSentinelError


class ShardPrefixGcRecorder:
    def __init__(self) -> None:
        self.calls: list[UUID] = []

    async def __call__(self, reconstruction_id: UUID) -> None:
        self.calls.append(reconstruction_id)


def captured_stop_event() -> CapturingEvent:
    return CapturingEvent.instances[-1]


def build_lease(
    reconstruction_id: UUID,
    capture_session_id: UUID,
    lease_attempt: int,
    phase: ReconstructionPhase | None = None,
    progress_current: int | None = None,
    progress_total: int | None = None,
) -> Lease:
    return Lease(
        reconstruction_id=reconstruction_id,
        capture_session_id=capture_session_id,
        options=ReconstructionOptions(),
        lease_attempt=lease_attempt,
        phase=phase,
        progress_current=progress_current,
        progress_total=progress_total,
    )


@pytest.fixture()
def worker(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.setenv("LEASE_SERVER_URL", "http://lease-server:8000")
    monkeypatch.setenv("CAPTURES_BUCKET", "captures")
    monkeypatch.setenv("RECONSTRUCTIONS_BUCKET", "reconstructions")
    monkeypatch.setenv("RECONSTRUCTOR_SHA", "test-sha")
    return import_module("reconstructor.main")


def install_worker_harness(
    monkeypatch: pytest.MonkeyPatch,
    worker: ModuleType,
    recording_api: RecordingApi,
    pipeline: PipelineFake,
    timeline: list[str],
    drain_timeout_seconds: float,
    exit_release: Event | None,
) -> ExitStub:
    CapturingEvent.instances.clear()
    monkeypatch.setattr(worker, "Event", CapturingEvent)
    monkeypatch.setattr(worker, "DefaultApi", RecordingApiFactory(recording_api))
    monkeypatch.setattr(worker, "run_reconstruction", pipeline)
    monkeypatch.setattr(worker, "STOP_WAKE_SECONDS", STOP_WAKE_SECONDS)
    monkeypatch.setattr(worker, "POLL_INTERVAL_SECONDS", POLL_INTERVAL_SECONDS)
    monkeypatch.setattr(worker, "SIGTERM_DRAIN_TIMEOUT_SECONDS", drain_timeout_seconds)
    exit_stub = ExitStub(timeline, exit_release)
    monkeypatch.setattr(os, "_exit", exit_stub)
    return exit_stub


def run_worker_loop(worker: ModuleType) -> None:
    # Drive the loop's private entry point; __dict__ access keeps the private-member lint clean
    run(worker.__dict__["_run_worker"]())


def test_sigterm_while_paused_preempts_requeued_grant_and_exits_clean(
    worker: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    reconstruction_id = uuid4()
    capture_session_id = uuid4()
    abandoned_lease = build_lease(reconstruction_id, capture_session_id, lease_attempt=5)
    requeued_lease = build_lease(reconstruction_id, capture_session_id, lease_attempt=6)
    timeline: list[str] = []
    recording_api = RecordingApi(
        [LeaseOutcome(lease=abandoned_lease), LeaseOutcome(lease=requeued_lease, set_stop=True)],
        timeline,
    )
    pipeline = PausedAbandonPipeline()
    exit_stub = install_worker_harness(
        monkeypatch,
        worker,
        recording_api,
        pipeline,
        timeline,
        drain_timeout_seconds=GENEROUS_DRAIN_SECONDS,
        exit_release=None,
    )

    run_worker_loop(worker)

    assert pipeline.calls == [(capture_session_id, 5)]
    assert recording_api.request_calls == 2
    assert recording_api.preempts == [(reconstruction_id, 6)]
    assert exit_stub.calls == []


def test_sigterm_mid_uninterruptible_stage_preempts_from_loop_state_before_exit(
    worker: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    reconstruction_id = uuid4()
    capture_session_id = uuid4()
    lease = build_lease(reconstruction_id, capture_session_id, lease_attempt=1)
    release = Event()
    timeline: list[str] = []
    recording_api = RecordingApi([LeaseOutcome(lease=lease)], timeline)
    pipeline = UninterruptibleStagePipeline(release)
    exit_stub = install_worker_harness(
        monkeypatch,
        worker,
        recording_api,
        pipeline,
        timeline,
        drain_timeout_seconds=0.05,
        exit_release=release,
    )

    with pytest.raises(ExitSentinelError):
        run_worker_loop(worker)

    assert pipeline.finished is True
    assert timeline == [f"preempt:{reconstruction_id}:1", "exit:0"]
    assert exit_stub.calls == [0]


def test_racing_grant_is_preempted_inline_and_never_run(worker: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    reconstruction_id = uuid4()
    capture_session_id = uuid4()
    lease = build_lease(reconstruction_id, capture_session_id, lease_attempt=1)
    timeline: list[str] = []
    recording_api = RecordingApi([LeaseOutcome(lease=lease, set_stop=True)], timeline)
    pipeline = NeverRunPipeline()
    exit_stub = install_worker_harness(
        monkeypatch,
        worker,
        recording_api,
        pipeline,
        timeline,
        drain_timeout_seconds=GENEROUS_DRAIN_SECONDS,
        exit_release=None,
    )

    run_worker_loop(worker)

    assert pipeline.calls == []
    assert recording_api.request_calls == 1
    assert recording_api.preempts == [(reconstruction_id, 1)]
    assert exit_stub.calls == []


def test_promptable_abort_on_stop_preempts_from_the_exit_sequence(
    worker: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    reconstruction_id = uuid4()
    capture_session_id = uuid4()
    lease = build_lease(reconstruction_id, capture_session_id, lease_attempt=1)
    timeline: list[str] = []
    recording_api = RecordingApi([LeaseOutcome(lease=lease)], timeline)
    pipeline = PromptableUnwindPipeline(mid_stage_delay=0.1, pending_delay=0.0)
    exit_stub = install_worker_harness(
        monkeypatch,
        worker,
        recording_api,
        pipeline,
        timeline,
        drain_timeout_seconds=GENEROUS_DRAIN_SECONDS,
        exit_release=None,
    )
    # Production ordering: the pipeline aborts within one batch of the stop, before
    # the dispatch wake observes it, so the preempt must ride the exit sequence
    monkeypatch.setattr(worker, "STOP_WAKE_SECONDS", 5.0)

    run_worker_loop(worker)

    assert pipeline.calls == [(capture_session_id, 1)]
    assert recording_api.preempts == [(reconstruction_id, 1)]
    assert exit_stub.calls == []


def test_no_stop_run_succeeds_reports_and_gcs_shards(worker: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    reconstruction_id = uuid4()
    capture_session_id = uuid4()
    lease = build_lease(reconstruction_id, capture_session_id, lease_attempt=1)
    timeline: list[str] = []
    recording_api = RecordingApi(
        [LeaseOutcome(lease=lease), LeaseOutcome(lease=None, set_stop=True)],
        timeline,
    )
    pipeline = SucceedingPipeline()
    shard_gc = ShardPrefixGcRecorder()
    monkeypatch.setattr(worker, "delete_shard_record", shard_gc)
    exit_stub = install_worker_harness(
        monkeypatch,
        worker,
        recording_api,
        pipeline,
        timeline,
        drain_timeout_seconds=GENEROUS_DRAIN_SECONDS,
        exit_release=None,
    )

    run_worker_loop(worker)

    assert recording_api.succeeds == [(reconstruction_id, 1)]
    assert shard_gc.calls == [reconstruction_id]
    assert recording_api.request_calls == 2
    assert exit_stub.calls == []


def test_failed_run_reports_and_gcs_shards(worker: ModuleType, monkeypatch: pytest.MonkeyPatch) -> None:
    reconstruction_id = uuid4()
    capture_session_id = uuid4()
    lease = build_lease(reconstruction_id, capture_session_id, lease_attempt=1)
    timeline: list[str] = []
    recording_api = RecordingApi(
        [LeaseOutcome(lease=lease), LeaseOutcome(lease=None, set_stop=True)],
        timeline,
    )
    pipeline = StagePublishingPipeline()
    shard_gc = ShardPrefixGcRecorder()
    monkeypatch.setattr(worker, "delete_shard_record", shard_gc)
    exit_stub = install_worker_harness(
        monkeypatch,
        worker,
        recording_api,
        pipeline,
        timeline,
        drain_timeout_seconds=GENEROUS_DRAIN_SECONDS,
        exit_release=None,
    )

    run_worker_loop(worker)

    assert recording_api.fails == [(reconstruction_id, 1)]
    assert shard_gc.calls == [reconstruction_id]
    assert recording_api.request_calls == 2
    assert exit_stub.calls == []


def test_resuming_declaration_holds_through_the_reclaim_until_the_first_live_stage(
    worker: ModuleType, monkeypatch: pytest.MonkeyPatch
) -> None:
    capture_session_id = uuid4()
    resuming_reconstruction_id = uuid4()
    fresh_reconstruction_id = uuid4()
    resuming_lease = build_lease(
        resuming_reconstruction_id,
        capture_session_id,
        lease_attempt=2,
        phase=ReconstructionPhase.EXTRACTING_FEATURES,
        progress_current=704,
        progress_total=1968,
    )
    fresh_lease = build_lease(fresh_reconstruction_id, capture_session_id, lease_attempt=1)
    timeline: list[str] = []
    recording_api = RecordingApi(
        [
            LeaseOutcome(lease=resuming_lease),
            LeaseOutcome(lease=fresh_lease),
            LeaseOutcome(lease=None, set_stop=True),
        ],
        timeline,
    )
    pipeline = StagePublishingPipeline()
    exit_stub = install_worker_harness(
        monkeypatch,
        worker,
        recording_api,
        pipeline,
        timeline,
        drain_timeout_seconds=GENEROUS_DRAIN_SECONDS,
        exit_release=None,
    )

    run_worker_loop(worker)

    # The resuming grant: the grant-time declaration reports the resuming window over
    # the remembered numbers, and the first live declaration overwrites both together
    resuming_updates = [
        update
        for reconstruction_id, update in recording_api.progress_updates
        if reconstruction_id == resuming_reconstruction_id
    ]
    assert resuming_updates[0].phase == ReconstructionPhase.RESUMING
    assert resuming_updates[0].progress_current == 704
    assert resuming_updates[0].progress_total == 1968
    assert resuming_updates[1].phase == ReconstructionPhase.CANONICALIZING_IMAGES
    assert resuming_updates[1].progress_current == 64
    assert resuming_updates[1].progress_total == 1968

    # The fresh grant: no update precedes the pipeline's first live declaration
    fresh_updates = [
        update
        for reconstruction_id, update in recording_api.progress_updates
        if reconstruction_id == fresh_reconstruction_id
    ]
    assert len(fresh_updates) == 1
    assert fresh_updates[0].phase == ReconstructionPhase.CANONICALIZING_IMAGES

    assert pipeline.calls == [(capture_session_id, 2), (capture_session_id, 1)]
    assert recording_api.fails == [(resuming_reconstruction_id, 2), (fresh_reconstruction_id, 1)]
    assert recording_api.request_calls == 3
    assert exit_stub.calls == []
