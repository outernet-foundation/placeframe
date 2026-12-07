from __future__ import annotations

from asyncio import AbstractEventLoop, run_coroutine_threadsafe
from concurrent.futures import Future
from dataclasses import dataclass, field
from functools import partial
from json import loads
from threading import Event
from time import perf_counter
from uuid import UUID

from placeframe_core.reconstruction_metrics import PhaseTiming
from placeframe_lease_server_client import ApiException, DefaultApi, ProgressUpdate, ReconstructionPhase

REFUSAL_STATUSES = (404, 409)


class LeaseLostError(Exception):
    pass


@dataclass
class PublisherState:
    api: DefaultApi
    loop: AbstractEventLoop
    reconstruction_id: UUID
    lease_attempt: int
    phase: ReconstructionPhase | None = None
    progress_current: int | None = None
    progress_total: int | None = None
    progress_attempt: int | None = None
    last_emit: float = 0.0
    phase_start: float | None = None
    phase_timings: list[PhaseTiming] = field(default_factory=list)
    lease_lost_reason: str | None = None
    lease_paused: bool = False
    stop_event: Event = field(default_factory=Event)


def declare(state: PublisherState, phase: ReconstructionPhase, total: int | None, current: int | None) -> None:
    # Raise when the lease is lost
    raise_if_lease_lost(state)

    # Close the active phase's timing and start the new phase's
    now = perf_counter()
    close_active_phase(state, now)
    state.phase_start = now

    # Record the phase, the total, the starting count, and a fresh progress attempt
    state.phase = phase
    state.progress_total = total
    state.progress_current = current
    state.progress_attempt = 1

    # Flush the complete display state and reset the throttle clock
    flush(state)
    state.last_emit = now

    # Echo the bare phase when the declared numbers are absent
    if total is None or current is None:
        print(f"[{phase.value}]")
        return

    # Echo the declared bar
    print(f"[{phase.value}] {current}/{total}")


def on_progress(state: PublisherState, current: int, attempt: int = 1) -> None:
    # Drop the tick until a phase and a denominator exist
    if state.progress_total is None or state.phase is None:
        return

    # Record the tick's count and attempt
    state.progress_current = current
    state.progress_attempt = attempt

    # Echo the bar to the console
    print(f"[{state.phase.value}] {current}/{state.progress_total}")

    # Flush only when half a second has elapsed since the last emit
    now = perf_counter()
    if now - state.last_emit >= 0.5:
        flush(state)
        state.last_emit = now


def raise_if_lease_lost(state: PublisherState) -> None:
    if state.stop_event.is_set():
        raise LeaseLostError("worker stopping")
    if state.lease_lost_reason is not None:
        raise LeaseLostError(state.lease_lost_reason)


def raise_if_cancelled(state: PublisherState) -> None:
    # The per-item check: a paused refusal or a stopping worker aborts compute
    # within about one item, distinct from the shard-boundary lost check
    if state.lease_paused:
        raise LeaseLostError("paused")
    if state.stop_event.is_set():
        raise LeaseLostError("worker stopping")


def close_active_phase(state: PublisherState, now: float) -> None:
    # Append the active phase's elapsed time to the timing record
    if state.phase is None or state.phase_start is None:
        return
    state.phase_timings.append(PhaseTiming(phase=state.phase.value, duration_seconds=now - state.phase_start))


def flush(state: PublisherState) -> None:
    # Drop the flush until a phase exists
    if state.phase is None:
        return

    # Build the update from the phase, the progress numbers, and the lease attempt
    update = ProgressUpdate(
        phase=state.phase,
        progress_current=state.progress_current,
        progress_total=state.progress_total,
        progress_attempt=state.progress_attempt,
        lease_attempt=state.lease_attempt,
    )

    # Dispatch the update onto the event loop and route its result to the flush handler
    future = run_coroutine_threadsafe(state.api.update_progress(state.reconstruction_id, update), state.loop)
    future.add_done_callback(partial(_handle_flush_result, state))


def _handle_flush_result(state: PublisherState, future: Future[None]) -> None:
    # Return when the flush completed cleanly
    exception = future.exception()
    if exception is None:
        return

    # Route a refusal to the pause/lost flags; log every other failure as a flush failure
    reason = refusal_reason(exception)
    if reason is None:
        _log_flush_failure(exception)
        return
    if reason == "paused":
        mark_lease_paused(state)
        return
    mark_lease_lost(state, reason)


def refusal_reason(exception: BaseException) -> str | None:
    # Read the refusal reason from a lease-server exception; None means the failure was not a refusal
    if not isinstance(exception, ApiException):
        return None
    if exception.status not in REFUSAL_STATUSES:
        return None
    return _reason_from_body(exception.status, exception.body)


def _log_flush_failure(exception: BaseException) -> None:
    print(f"[progress write failed] {exception}")


def _reason_from_body(status_code: int, body: str | None) -> str:
    # Return the not-found reason when the row was deleted
    if status_code == 404:
        return "not-found"

    # Return the refused reason when the body is absent
    if body is None:
        return "refused"

    # Read the reason field from the body and take the refused reason when the read fails
    try:
        return str(loads(body)["reason"])
    except (ValueError, KeyError):
        return "refused"


def mark_lease_paused(state: PublisherState) -> None:
    # Record the pause only on the first refusal and echo the pause to the console
    if not state.lease_paused:
        state.lease_paused = True
        print("[lease paused]")


def mark_lease_lost(state: PublisherState, reason: str) -> None:
    # Record the reason only on the first loss and echo the loss to the console
    if state.lease_lost_reason is None:
        state.lease_lost_reason = reason
        print(f"[lease lost] reason={reason}")
