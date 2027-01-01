"""In-process pipeline for Phase 4 and 5 engine tests.

One job between two in-memory fake connectors on an in-memory SQLite database: the
initial pass (``run_enumerate_job``), dispatch and transfer through a queue standing in for
Celery, Delta_Passes, and Batch rollback. A manual clock drives both fakes and the engine,
and advances one second per reading so timestamps are strictly ordered.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import deque
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ocm.connectors.client import ConnectorClient, ConnectorRef
from ocm.connectors.fakes import FakeStorage
from ocm.connectors.interface import TokenSet
from ocm.db import (
    DEFAULT_TENANT_ID,
    DEFAULT_TENANT_NAME,
    DEFAULT_TENANT_SLUG,
    Base,
    Batch,
    ConnectorInstance,
    JobKind,
    JobStatus,
    MigrationItem,
    MigrationJob,
    Tenant,
)
from ocm.engine import tasks
from ocm.engine.control_store import ControlStore, InMemoryControlStore
from ocm.engine.delta import DeltaResult
from ocm.engine.dispatch import dispatch_job
from ocm.engine.enumerate import ItemSource
from ocm.engine.retry import RetryPolicy

__all__ = ["T0", "Pipeline", "TickClock", "memory_engine"]

T0 = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)


class TickClock:
    """Returns a strictly increasing time: each reading is one second after the last."""

    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        self.now += timedelta(seconds=1)
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


def memory_engine() -> Engine:
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            Tenant(id=DEFAULT_TENANT_ID, name=DEFAULT_TENANT_NAME, slug=DEFAULT_TENANT_SLUG)
        )
        session.commit()
    return engine


async def _no_sleep(_: float) -> None:
    return None


class Pipeline:
    def __init__(
        self,
        source: FakeStorage,
        dest: FakeStorage,
        *,
        options: dict[str, Any] | None = None,
        clock: TickClock | None = None,
        engine: Engine | None = None,
        store: ControlStore | None = None,
        concurrency: int = 8,
    ) -> None:
        self.source, self.dest = source, dest
        self.clock = clock or TickClock()
        self.engine = engine or memory_engine()
        self.store: ControlStore = store or InMemoryControlStore()
        self.queue: deque[tuple[uuid.UUID, int]] = deque()
        self.runtime = tasks.EngineRuntime(
            store=self.store,
            enqueue_transfer=lambda item_id, attempt: self.queue.append((item_id, attempt)),
            schedule_dispatch=lambda _job_id: None,
            retry=RetryPolicy(clock=self.clock),
        )
        with Session(self.engine) as session:
            conns = [
                ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=f"{n}-{uuid.uuid4()}", type="f")
                for n in ("src", "dst")
            ]
            session.add_all(conns)
            session.flush()
            job = MigrationJob(
                tenant_id=DEFAULT_TENANT_ID,
                kind=JobKind.STORAGE,
                source_conn=conns[0].id,
                dest_conn=conns[1].id,
                options_json=options or {},
                concurrency_max=concurrency,
                max_retries=0,
            )
            session.add(job)
            session.commit()
            self.job_id = job.id
            self.source_conn, self.dest_conn = conns[0].id, conns[1].id
        ref = ConnectorRef(DEFAULT_TENANT_ID, uuid.uuid4())
        dref = ConnectorRef(DEFAULT_TENANT_ID, uuid.uuid4())
        self.clients = {
            self.source_conn: ConnectorClient(source, TokenSet("s"), ref, sleep=_no_sleep),
            self.dest_conn: ConnectorClient(dest, TokenSet("d"), dref, sleep=_no_sleep),
        }

    def session(self) -> Session:
        return Session(self.engine, expire_on_commit=False)

    async def resolve(self, session: Session, instance: ConnectorInstance) -> ItemSource:
        return self.clients[instance.id]

    def initial_pass(self) -> None:
        asyncio.run(tasks.run_enumerate_job(self.job_id, self.session, self.resolve, self.clock))
        self.run_to_end()

    def delta(self) -> DeltaResult:
        result = asyncio.run(
            tasks.run_delta_pass(self.job_id, self.session, self.resolve, clock=self.clock)
        )
        self.run_to_end()
        return result

    def run_to_end(self, max_rounds: int = 100) -> None:
        for _ in range(max_rounds):
            with self.session() as session:
                result = dispatch_job(
                    session, self.job_id, self.store, self.runtime.enqueue_transfer,
                    clock=self.clock,
                )  # fmt: skip
            self.run_queue()
            if result.completed or self.job().status is JobStatus.COMPLETED:
                return
        raise AssertionError(f"job did not complete: {self.job().status}")

    def run_queue(self) -> None:
        """Run every enqueued transfer (the workers)."""
        while self.queue:
            item_id, attempt = self.queue.popleft()
            asyncio.run(
                tasks.run_transfer_item(item_id, attempt, self.session, self.resolve, self.runtime)
            )

    def job(self) -> MigrationJob:
        with self.session() as session:
            job = session.get(MigrationJob, self.job_id)
            assert job is not None
            session.expunge(job)
            return job

    def items(self) -> list[MigrationItem]:
        with self.session() as session:
            rows = list(
                session.scalars(
                    select(MigrationItem)
                    .where(MigrationItem.job_id == self.job_id)
                    .order_by(MigrationItem.source_path)
                )
            )
            for row in rows:
                session.expunge(row)
            return rows

    def batch_of_all(self, name: str = "all") -> uuid.UUID:
        with self.session() as session:
            batch = Batch(tenant_id=DEFAULT_TENANT_ID, job_id=self.job_id, name=name)
            session.add(batch)
            session.flush()
            for item in session.scalars(
                select(MigrationItem).where(MigrationItem.job_id == self.job_id)
            ):
                item.batch_id = batch.id
            session.commit()
            return batch.id
