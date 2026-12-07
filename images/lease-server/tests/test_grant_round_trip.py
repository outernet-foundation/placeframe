from __future__ import annotations

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from types import TracebackType
from typing import Self
from uuid import UUID, uuid4

import pytest
from datamodels.public_tables import Reconstruction, ReconstructionPhase, ReconstructionStatus
from lease_server.routers import leases
from lease_server.routers.leases import ProgressUpdate, request_lease, update_progress
from pytest_asyncio import fixture as asyncio_fixture
from sqlalchemy import Update
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

RECONSTRUCTIONS_DDL = """
CREATE TABLE public.reconstructions (
    id TEXT PRIMARY KEY,
    tenant_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    capture_session_id TEXT NOT NULL,
    status TEXT NOT NULL,
    phase TEXT,
    error_count INTEGER NOT NULL,
    lease_attempt INTEGER NOT NULL,
    manifest TEXT NOT NULL,
    manifest_version INTEGER NOT NULL,
    error TEXT,
    progress_current INTEGER,
    progress_total INTEGER,
    progress_attempt INTEGER,
    lease_heartbeat_at TEXT
)
"""


class NoopReaperSession:
    def begin(self) -> NoopReaperSession:
        return self

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc_value: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        return None

    async def execute(self, statement: Update) -> None:
        return None


class NoopSessionLocal:
    def __call__(self) -> NoopReaperSession:
        return NoopReaperSession()


@pytest.fixture
def reaper(monkeypatch: pytest.MonkeyPatch) -> NoopSessionLocal:
    stub = NoopSessionLocal()
    monkeypatch.setattr(leases, "SessionLocal", stub)
    return stub


@asyncio_fixture
async def engine() -> AsyncGenerator[AsyncEngine]:
    engine = create_async_engine("sqlite+aiosqlite://", poolclass=StaticPool)
    async with engine.begin() as connection:
        await connection.exec_driver_sql("ATTACH ':memory:' AS public")
        await connection.exec_driver_sql(RECONSTRUCTIONS_DDL)
    yield engine
    await engine.dispose()


async def _seed_queued_row(
    engine: AsyncEngine,
    phase: ReconstructionPhase | None = None,
    progress_current: int | None = None,
    progress_total: int | None = None,
) -> UUID:
    reconstruction_id = uuid4()
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    now = datetime.now(UTC)
    async with session_factory() as session:
        session.add(
            Reconstruction(
                id=reconstruction_id,
                tenant_id=uuid4(),
                created_at=now,
                updated_at=now,
                capture_session_id=uuid4(),
                status=ReconstructionStatus.QUEUED,
                phase=phase,
                progress_current=progress_current,
                progress_total=progress_total,
                error_count=0,
                lease_attempt=0,
                manifest={"options": {}, "metrics": {}},
                manifest_version=0,
            )
        )
        await session.commit()
    return reconstruction_id


@pytest.mark.asyncio
async def test_grant_echoes_the_attempt_a_fenced_write_accepts(engine: AsyncEngine, reaper: NoopSessionLocal) -> None:
    reconstruction_id = await _seed_queued_row(engine)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with session_factory() as session:
        response = await request_lease.fn(session=session)

    assert response.lease is not None

    async with session_factory() as session:
        await update_progress.fn(
            session=session,
            id=reconstruction_id,
            data=ProgressUpdate(
                phase=ReconstructionPhase.EXTRACTING_FEATURES,
                progress_current=0,
                progress_total=49,
                lease_attempt=response.lease.lease_attempt,
            ),
        )


@pytest.mark.asyncio
async def test_grant_stamps_working_and_the_first_write_keeps_the_remembered_position(
    engine: AsyncEngine, reaper: NoopSessionLocal
) -> None:
    reconstruction_id = await _seed_queued_row(
        engine,
        phase=ReconstructionPhase.EXTRACTING_FEATURES,
        progress_current=125,
        progress_total=1968,
    )
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with session_factory() as session:
        response = await request_lease.fn(session=session)

    assert response.lease is not None
    assert response.lease.phase == ReconstructionPhase.EXTRACTING_FEATURES
    assert response.lease.progress_current == 125
    assert response.lease.progress_total == 1968

    async with session_factory() as session:
        row = await session.get(Reconstruction, reconstruction_id)

    assert row is not None
    assert row.status == ReconstructionStatus.WORKING
    assert row.phase == ReconstructionPhase.EXTRACTING_FEATURES
    assert row.progress_current == 125
    assert row.progress_total == 1968

    async with session_factory() as session:
        await update_progress.fn(
            session=session,
            id=reconstruction_id,
            data=ProgressUpdate(
                phase=ReconstructionPhase.EXTRACTING_FEATURES,
                progress_current=125,
                progress_total=1968,
                lease_attempt=response.lease.lease_attempt,
            ),
        )

    async with session_factory() as session:
        row = await session.get(Reconstruction, reconstruction_id)

    assert row is not None
    assert row.status == ReconstructionStatus.WORKING
    assert row.phase == ReconstructionPhase.EXTRACTING_FEATURES
    assert row.progress_current == 125
    assert row.progress_total == 1968


@pytest.mark.asyncio
async def test_granted_attempt_matches_the_row(engine: AsyncEngine, reaper: NoopSessionLocal) -> None:
    await _seed_queued_row(engine)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)

    async with session_factory() as session:
        response = await request_lease.fn(session=session)

    assert response.lease is not None

    async with session_factory() as session:
        row = await session.get(Reconstruction, response.lease.reconstruction_id)

    assert row is not None
    assert row.lease_attempt == response.lease.lease_attempt
