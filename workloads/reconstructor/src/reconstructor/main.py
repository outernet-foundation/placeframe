import asyncio
import os
from asyncio import CancelledError, run, sleep
from dataclasses import dataclass
from logging import getLogger
from signal import SIGTERM
from threading import Thread
from typing import NoReturn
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
    ReconstructionPhase,
)
from placeframe_lease_server_client.models.reconstruction_metrics import ReconstructionMetrics

from reconstructor.progress_publisher import LeaseLostError, PublisherState, declare, flush, raise_if_lease_lost
from reconstructor.sequencer import run_reconstruction
from reconstructor.settings import get_settings
from reconstructor.stages.extract_features import load_extraction_models
from reconstructor.stages.match_features import load_matching_models
from reconstructor.uploader import UploaderState, compute_options_hash, delete_shard_prefix, drain_loop

configure_logging("reconstructor")
logger = getLogger(__name__)
POLL_INTERVAL_SECONDS = 5.0
settings = get_settings()


@dataclass
class WorkerState:
    active_lease_id: UUID | None = None
    active_lease_attempt: int | None = None
    active_uploader: UploaderState | None = None
    eviction_task: asyncio.Task[None] | None = None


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
    # Open the lease-server client and arm the eviction handler
    logger.info("Reconstructor worker started")
    configuration = Configuration(host=str(settings.lease_server_url))
    async with ApiClient(configuration) as api_client:
        api = DefaultApi(api_client)
        loop = asyncio.get_running_loop()
        state = WorkerState()
        loop.add_signal_handler(SIGTERM, _on_sigterm, api, state, loop)

        # Claim a lease or wait out the poll interval
        while True:
            lease: Lease | None = None
            try:
                response = await api.request_lease()
                lease = response.lease
            except (ApiException, HTTPError) as e:
                logger.info("request_lease failed: %s", e)
            if lease is None:
                await sleep(POLL_INTERVAL_SECONDS)
                continue

            # Build the job's uploader with its drain thread, publisher, and heartbeat
            reconstruction_options = CoreReconstructionOptions.model_validate(lease.options.model_dump())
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
            publisher = PublisherState(
                api=api,
                loop=loop,
                reconstruction_id=lease.reconstruction_id,
                lease_attempt=lease.lease_attempt,
            )
            # A remembered phase means a resume: declare the resuming window over the
            # remembered numbers; a fresh job declares nothing until its first stage
            if lease.phase is not None:
                declare(publisher, ReconstructionPhase.RESUMING, lease.progress_total, lease.progress_current)
            heartbeat_task = loop.create_task(_lease_heartbeat(publisher))

            # Run the reconstruction on a worker thread as the in-flight job
            metrics: CoreReconstructionMetrics | None = None
            error_text: str | None = None
            try:
                state.active_uploader = uploader
                state.active_lease_id = lease.reconstruction_id
                state.active_lease_attempt = lease.lease_attempt
                metrics = await loop.run_in_executor(
                    None,
                    run_reconstruction,
                    lease.capture_session_id,
                    reconstruction_options,
                    publisher,
                    uploader,
                )
            except LeaseLostError as e:
                # Abandon the job without reporting a result
                logger.info("Lease lost, abandoning job reconstruction_id=%s: %s", lease.reconstruction_id, e)
                continue
            except Exception as e:
                # Capture the raised exception as the error report
                error_text = str(e)
            finally:
                # Clear the in-flight job and stop the heartbeat
                state.active_uploader = None
                state.active_lease_id = None
                state.active_lease_attempt = None
                heartbeat_task.cancel()

            try:
                # Abandon the lost lease before reporting
                raise_if_lease_lost(publisher)

                # Report the raised exception on the error route
                if error_text is not None:
                    logger.info("Reconstruction raised reconstruction_id=%s: %s", lease.reconstruction_id, error_text)
                    await api.error_lease(lease.reconstruction_id, lease.lease_attempt, ErrorRequest(error=error_text))
                    continue

                # Report the unsuccessful run on the fail route
                assert metrics is not None
                client_metrics = ReconstructionMetrics.model_validate(metrics.model_dump())
                if not metrics.successful:
                    error = "Reconstruction produced no model"
                    logger.info("Reconstruction failed reconstruction_id=%s: %s", lease.reconstruction_id, error)
                    await api.fail_lease(
                        lease.reconstruction_id,
                        lease.lease_attempt,
                        FailLeaseRequest(error=error, metrics=client_metrics),
                    )
                    continue

                # Report the successful run on the succeed route
                logger.info("Reconstruction succeeded reconstruction_id=%s", lease.reconstruction_id)
                await api.succeed_lease(lease.reconstruction_id, lease.lease_attempt, client_metrics)

                # Delete the job's shards after the accepted succeed
                logger.info("Deleting shard artifacts reconstruction_id=%s", lease.reconstruction_id)
                s3_client = create_s3_client(
                    s3_endpoint_url=settings.s3_endpoint_url,
                    s3_access_key=settings.s3_access_key,
                    s3_secret_key=settings.s3_secret_key,
                )
                try:
                    await loop.run_in_executor(
                        None, delete_shard_prefix, s3_client, settings.reconstructions_bucket, lease.reconstruction_id
                    )
                except Exception as e:
                    # Log a failed shard cleanup and keep polling
                    logger.info("Shard cleanup failed reconstruction_id=%s: %s", lease.reconstruction_id, e)
            except LeaseLostError as e:
                # Abandon the job without reporting a result
                logger.info("Lease lost, abandoning job reconstruction_id=%s: %s", lease.reconstruction_id, e)
            except (ApiException, HTTPError) as e:
                # Log a failed report and keep polling
                logger.info(
                    "Failed to report reconstruction result reconstruction_id=%s: %s", lease.reconstruction_id, e
                )


def _on_sigterm(api: DefaultApi, state: WorkerState, loop: asyncio.AbstractEventLoop) -> None:
    if state.eviction_task is not None:
        return
    state.eviction_task = loop.create_task(_requeue_and_exit(api, state.active_lease_id))


async def _requeue_and_exit(api: DefaultApi, reconstruction_id: UUID | None) -> NoReturn:
    if reconstruction_id is not None:
        logger.info("Eviction (SIGTERM) received, requeuing lease reconstruction_id=%s", reconstruction_id)
        try:
            await api.requeue_lease(reconstruction_id)
        except Exception as e:
            logger.info("Requeue on eviction failed reconstruction_id=%s: %s", reconstruction_id, e)
    else:
        logger.info("Eviction (SIGTERM) received while idle, exiting")

    os._exit(0)


async def _lease_heartbeat(publisher: PublisherState) -> None:
    # Re-dispatch the last progress update on the heartbeat cadence
    while True:
        await sleep(settings.lease_heartbeat_cadence_s)
        flush(publisher)
