from __future__ import annotations

from asyncio import AbstractEventLoop, run_coroutine_threadsafe
from concurrent.futures import Future
from dataclasses import dataclass, field
from functools import partial
from json import loads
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


def set_phase(state: PublisherState, phase: ReconstructionPhase) -> None:
    # Raise when the lease is lost
    raise_if_lease_lost(state)

    # Close the active phase's timing and start the new phase's
    now = perf_counter()
    close_active_phase(state, now)
    state.phase_start = now

    # Clear the remembered progress numbers only when the phase label changes
    if state.phase != phase:
        state.progress_total = None
        state.progress_current = None
        state.progress_attempt = None

    # Record the phase and flush the change past the throttle
    state.phase = phase
    flush(state)

    # Reset the throttle clock and echo the phase to the console
    state.last_emit = now
    print(f"[{phase.value}]")


def set_total(state: PublisherState, total: int, initial: int = 0) -> None:
    # Raise when the lease is lost
    raise_if_lease_lost(state)

    # Record the total, the resume offset as the starting count, and a fresh progress attempt
    state.progress_total = total
    state.progress_current = initial
    state.progress_attempt = 1

    # Flush the new numbers past the throttle and reset the throttle clock
    flush(state)
    state.last_emit = perf_counter()

    # Echo the starting bar to the console only when a phase is active
    if state.phase is not None:
        print(f"[{state.phase.value}] {initial}/{total}")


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
    if state.lease_lost_reason is not None:
        raise LeaseLostError(state.lease_lost_reason)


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

    # Log the exception unless it is a lease refusal
    if not isinstance(exception, ApiException):
        _log_flush_failure(exception)
        return
    status = exception.status
    if status not in REFUSAL_STATUSES:
        _log_flush_failure(exception)
        return

    # Mark the lease lost with the reason from the refusal body
    mark_lease_lost(state, _reason_from_body(status, exception.body))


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


def mark_lease_lost(state: PublisherState, reason: str) -> None:
    # Record the reason only on the first loss and echo the loss to the console
    if state.lease_lost_reason is None:
        state.lease_lost_reason = reason
        print(f"[lease lost] reason={reason}")
