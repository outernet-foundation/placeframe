import asyncio
import os
from asyncio import CancelledError, run, sleep, wait
from dataclasses import dataclass
from logging import getLogger
from signal import SIGTERM
from threading import Event, Thread
from uuid import UUID

from httpx import HTTPError
from placeframe_common.boto_clients import create_s3_client
from placeframe_common.logging_config import configure_logging
from placeframe_core.reconstruction_metrics import ReconstructionMetrics as CoreReconstructionMetrics
from placeframe_core.reconstruction_options import ReconstructionOptions as CoreReconstructionOptions
from placeframe_lease_server_client import (
    ApiClient,
    ApiException,
    Configuration,
    DefaultApi,
    ErrorRequest,
    FailLeaseRequest,
    Lease,
    PreemptRequest,
    ReconstructionPhase,
)
from placeframe_lease_server_client.models.reconstruction_metrics import ReconstructionMetrics

from reconstructor.progress_publisher import LeaseLostError, PublisherState, declare, flush
from reconstructor.sequencer import run_reconstruction
from reconstructor.settings import get_settings
from reconstructor.stages.extract_features import load_extraction_models
from reconstructor.stages.match_features import load_matching_models
from reconstructor.uploader import UploaderState, compute_options_hash, delete_shard_record, drain, drain_loop

configure_logging("reconstructor")
logger = getLogger(__name__)
POLL_INTERVAL_SECONDS = 5.0
SIGTERM_DRAIN_TIMEOUT_SECONDS = 55.0
STOP_WAKE_SECONDS = 1.0
settings = get_settings()


@dataclass(frozen=True)
class _ActiveJob:
    lease_id: UUID
    lease_attempt: int
    uploader: UploaderState
    job: asyncio.Future[CoreReconstructionMetrics]


def main() -> None:
    # Load the extraction and matching models
    load_extraction_models()
    load_matching_models()

    # Run the worker and swallow the shutdown interrupts
    try:
        run(_run_worker())
    except (KeyboardInterrupt, CancelledError):
        pass
    logger.info("Worker stopped")


async def _run_worker() -> None:
    # Open the lease-server client and arm the stop event
    logger.info("Reconstructor worker started")
    configuration = Configuration(host=str(settings.lease_server_url))
    async with ApiClient(configuration) as api_client:
        api = DefaultApi(api_client)
        loop = asyncio.get_running_loop()
        active: _ActiveJob | None = None
        stop_event = Event()
        loop.add_signal_handler(SIGTERM, stop_event.set)

        # While the container is not stopping
        while not stop_event.is_set():
            # Request a job lease
            lease: Lease | None = None
            try:
                response = await api.request_lease()
                lease = response.lease
            except (ApiException, HTTPError) as e:
                logger.info("request_lease failed: %s", e)

            # If there are no jobs, wait and try again
            if lease is None:
                await sleep(POLL_INTERVAL_SECONDS)
                continue

            # If the container began stopping while we were awaiting a lease
            if stop_event.is_set():
                # Give the lease back to the lease server
                logger.info("Preempting racing grant reconstruction_id=%s", lease.reconstruction_id)
                try:
                    await api.preempt_lease(lease.reconstruction_id, PreemptRequest(lease_attempt=lease.lease_attempt))
                except (ApiException, HTTPError) as e:
                    logger.info("Racing-grant preempt refused reconstruction_id=%s: %s", lease.reconstruction_id, e)
                break

            # Get the reconstruction options for this job
            reconstruction_options = CoreReconstructionOptions.model_validate(lease.options.model_dump())

            # Create the artifact uploader for this job
            uploader = UploaderState(
                s3_client=create_s3_client(
                    s3_endpoint_url=settings.s3_endpoint_url,
                    s3_access_key=settings.s3_access_key,
                    s3_secret_key=settings.s3_secret_key,
                ),
                bucket=settings.reconstructions_bucket,
                reconstruction_id=lease.reconstruction_id,
                pipeline_version=os.environ["RECONSTRUCTOR_SHA"],
                options_hash=compute_options_hash(reconstruction_options),
            )
            Thread(
                target=drain_loop,
                args=(uploader,),
                name=f"artifact-uploader-{lease.reconstruction_id}",
                daemon=True,
            ).start()

            # Create the progress reporter for this job
            publisher = PublisherState(
                api=api,
                loop=loop,
                reconstruction_id=lease.reconstruction_id,
                lease_attempt=lease.lease_attempt,
                stop_event=stop_event,
            )

            # If this job has saved progress from an earlier run
            if lease.phase is not None:
                # Mark the job as resuming in the progress reporter
                declare(publisher, ReconstructionPhase.RESUMING, lease.progress_total, lease.progress_current)

            # Start the job heartbeat
            heartbeat_task = loop.create_task(_lease_heartbeat(publisher))

            # Start the job on a background thread
            metrics: CoreReconstructionMetrics | None = None
            error_text: str | None = None
            try:
                job = loop.run_in_executor(
                    None,
                    run_reconstruction,
                    lease.capture_session_id,
                    reconstruction_options,
                    publisher,
                    uploader,
                )
                active = _ActiveJob(lease.reconstruction_id, lease.lease_attempt, uploader, job)

                # Wait for the job to complete
                while not job.done() and not stop_event.is_set():
                    await wait({job}, timeout=STOP_WAKE_SECONDS)
                if job.done():
                    metrics = await job

            # If we lost our job lease for a reason other than the container stopping (the job was paused, cancelled, or superseded due to this job timing out)
            except LeaseLostError as e:
                if not stop_event.is_set():
                    # Abandon the job without reporting a result
                    logger.info("Lease lost, abandoning job reconstruction_id=%s: %s", lease.reconstruction_id, e)
                    active = None
                    heartbeat_task.cancel()
                    continue

            except Exception as e:
                # Capture the raised exception as the error report
                error_text = str(e)

            # If the container is stopping
            if stop_event.is_set():
                logger.info("Evicting before reporting result reconstruction_id=%s", lease.reconstruction_id)
                break

            try:
                # If the job raised an error
                if error_text is not None:
                    # return the job lease as errored
                    logger.info("Reconstruction raised reconstruction_id=%s: %s", lease.reconstruction_id, error_text)
                    await api.error_lease(lease.reconstruction_id, lease.lease_attempt, ErrorRequest(error=error_text))
                    continue

                # If the job completed but failed to produce a reconstruction
                assert metrics is not None
                client_metrics = ReconstructionMetrics.model_validate(metrics.model_dump())
                if not metrics.successful:
                    # Return the job lease as failed
                    error = "Reconstruction produced no model"
                    logger.info("Reconstruction failed reconstruction_id=%s: %s", lease.reconstruction_id, error)
                    await api.fail_lease(
                        lease.reconstruction_id,
                        lease.lease_attempt,
                        FailLeaseRequest(error=error, metrics=client_metrics),
                    )

                    # Delete the job's shards
                    await delete_shard_record(lease.reconstruction_id)
                    continue

                # Report the successful run on the succeed route
                logger.info("Reconstruction succeeded reconstruction_id=%s", lease.reconstruction_id)
                await api.succeed_lease(lease.reconstruction_id, lease.lease_attempt, client_metrics)

                # Delete the job's shards
                await delete_shard_record(lease.reconstruction_id)
            except ApiException as e:
                # If we lost our job lease (the lease server return a 'not found' or 'conflict' status code)
                if e.status in {404, 409}:
                    logger.info("Lease lost, abandoning job reconstruction_id=%s: %s", lease.reconstruction_id, e)
                # Something else went wrong server-side; log it and keep polling
                else:
                    logger.info(
                        "Failed to report reconstruction result reconstruction_id=%s: %s", lease.reconstruction_id, e
                    )
            except HTTPError as e:
                logger.info(
                    "Failed to report reconstruction result reconstruction_id=%s: %s", lease.reconstruction_id, e
                )
            finally:
                # Clear the in-scope lease and stop the heartbeat once result routing releases it
                active = None
                heartbeat_task.cancel()

        # If no job is in progress
        if active is None:
            # Just exit
            return

        # Wait up to for the sigterm timeout period for the reconstruction thread to finish whatever step it is in the middle of
        deadline = loop.time() + SIGTERM_DRAIN_TIMEOUT_SECONDS
        await wait({active.job}, timeout=SIGTERM_DRAIN_TIMEOUT_SECONDS)
        remaining = deadline - loop.time()

        # Wait for pending uploads to finish, within whatever is left of the sigterm timeout period
        drain_completed = await loop.run_in_executor(None, drain, active.uploader, remaining)
        # If uploads do not finish in time, log that (we can still resume, but will redo more work)
        if not drain_completed:
            logger.info("Uploader drain timed out, exiting with unwritten shard markers")

        # Return the job lease as a preemption
        try:
            await api.preempt_lease(active.lease_id, PreemptRequest(lease_attempt=active.lease_attempt))
        except (ApiException, HTTPError) as e:
            # If that failed, someone already owns the job: fine
            logger.info("Preempt on eviction did not complete reconstruction_id=%s: %s", active.lease_id, e)

        # If the reconstruction thread is still running, hard exit
        if not active.job.done():
            os._exit(0)


async def _lease_heartbeat(publisher: PublisherState) -> None:
    # Re-dispatch the last progress update on the heartbeat cadence
    while True:
        await sleep(settings.lease_heartbeat_cadence_s)
        flush(publisher)
