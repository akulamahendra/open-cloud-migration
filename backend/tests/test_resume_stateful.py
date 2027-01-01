"""Stateful property test: resume without re-transfer (task 4.14).

Feature: open-cloud-migration, Property 12: Resume without re-transfer.
For any job and any interruption point, resuming completes every remaining item and never
re-transfers an item that was already done.

**Validates: Requirements 2.13**

A Hypothesis state machine drives one storage job between two in-memory fakes, with a
queue standing in for Celery and a fake clock. Rules interleave dispatch, completed
transfers, worker crashes at several points (task lost before it runs, crash while reading
the source, crash before the destination write lands, crash after it lands but before the
status commit), redelivery of a crashed task (late acknowledgement), lease expiry with
``reset_stale_items``, slot reconciliation, re-enumeration (also interrupted by a crash),
and pause/resume. The destination fake records every write call per source item.
"""

from __future__ import annotations

import asyncio
import shutil
import tempfile
import uuid
from collections import Counter, deque
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
)
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

from ocm.connectors.client import ConnectorClient, ConnectorRef
from ocm.connectors.fakes import ROOT_ID, FakeStorage, SimulatedCrash
from ocm.connectors.interface import DestRef, ItemMeta, TokenSet, WriteOptions, WriteResult
from ocm.db import (
    DEFAULT_TENANT_ID,
    DEFAULT_TENANT_NAME,
    DEFAULT_TENANT_SLUG,
    Base,
    ConnectorInstance,
    ItemStatus,
    JobKind,
    JobStatus,
    MigrationItem,
    MigrationJob,
    Tenant,
)
from ocm.engine import tasks
from ocm.engine.control import pause_job, resume_job
from ocm.engine.control_store import InMemoryControlStore
from ocm.engine.dispatch import dispatch_job, reconcile_slots, reset_stale_items
from ocm.engine.enumerate import ENUMERABLE_STATUSES, ItemSource, enumerate_into
from ocm.engine.retry import RetryPolicy

T0 = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
LEASE = timedelta(minutes=10)
MAX_RETRIES = 10_000  # lease expiries count as failures; items must not run out of retries
CRASH_POINTS = ("lost", "read", "before_write", "after_write")

Task = tuple[uuid.UUID, int]  # (item_id, attempt), one transfer_item message


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


async def _no_sleep(_: float) -> None:
    return None


class RecordingStorage(FakeStorage):
    """Destination fake that counts write calls per source item.

    ``done`` is the set of source ids the database shows as ``done``; a write call for one
    of them is a re-transfer and is recorded in ``rewrites``. ``crash_after`` makes the
    next write of that source id land and then crash the worker before it can commit.
    """

    def __init__(self) -> None:
        super().__init__()
        self.landed: Counter[str] = Counter()
        self.done: frozenset[str] = frozenset()
        self.rewrites: list[str] = []
        self.crash_after: str | None = None

    async def write(
        self,
        parent: DestRef,
        meta: ItemMeta,
        data: AsyncIterator[bytes],
        opts: WriteOptions,
    ) -> WriteResult:
        if meta.source_id in self.done:
            self.rewrites.append(meta.source_id)
        result = await super().write(parent, meta, data, opts)
        self.landed[meta.source_id] += 1
        if self.crash_after == meta.source_id:
            self.crash_after = None
            raise SimulatedCrash
        return result


class Harness:
    def __init__(self, engine: Engine, source: FakeStorage, concurrency: int) -> None:
        self.engine, self.source, self.dest = engine, source, RecordingStorage()
        self.clock = Clock()
        self.store = InMemoryControlStore()
        self.queue: deque[Task] = deque()
        self.retry = RetryPolicy(clock=self.clock)
        self.runtime = tasks.EngineRuntime(
            store=self.store,
            enqueue_transfer=lambda item_id, attempt: self.queue.append((item_id, attempt)),
            schedule_dispatch=lambda _job_id: None,
            retry=self.retry,
            lease=LEASE,
        )
        with Session(engine) as session:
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
                concurrency_max=concurrency,
                max_retries=MAX_RETRIES,
            )
            session.add(job)
            session.commit()
            self.job_id = job.id
            self.clients = {
                conns[0].id: self._client(self.source),
                conns[1].id: self._client(self.dest),
            }
        self.enumerate()
        self._fix_claim_order()

    def _fix_claim_order(self) -> None:
        """Give items distinct ``created_at`` values in source-path order.

        Items enumerated in one batch share ``created_at``, so the dispatcher breaks ties by
        the random uuid4 id. Any order is valid for the engine, but Hypothesis needs the same
        choices to replay the same run.
        """
        with self.session() as session:
            items = session.scalars(
                select(MigrationItem)
                .where(MigrationItem.job_id == self.job_id)
                .order_by(MigrationItem.source_path)
            ).all()
            for rank, item in enumerate(items):
                item.created_at = T0 + timedelta(microseconds=rank)
            session.commit()

    @staticmethod
    def _client(fake: FakeStorage) -> ConnectorClient:
        ref = ConnectorRef(DEFAULT_TENANT_ID, uuid.uuid4())
        return ConnectorClient(fake, TokenSet("token"), ref, sleep=_no_sleep)

    def session(self) -> Session:
        return Session(self.engine)

    async def _resolve(self, session: Session, instance: ConnectorInstance) -> ItemSource:
        return self.clients[instance.id]

    def enumerate(self) -> None:
        with self.session() as session:
            job = session.get(MigrationJob, self.job_id)
            assert job is not None
            asyncio.run(enumerate_into(session, job, self.source, commit=True))

    def dispatch(self) -> None:
        with self.session() as session:
            dispatch_job(
                session, self.job_id, self.store, self.runtime.enqueue_transfer, clock=self.clock
            )

    def work(self, task: Task) -> None:
        """Run one transfer_item message; a SimulatedCrash propagates like a dying worker."""
        try:
            asyncio.run(tasks.run_transfer_item(*task, self.session, self._resolve, self.runtime))
        finally:
            self.refresh_done()

    def expire_leases(self) -> None:
        self.clock.advance(LEASE.total_seconds() + 1)
        with self.session() as session:
            reset_stale_items(session, self.store, lease=LEASE, retry=self.retry)
            reconcile_slots(session, self.store, [self.job_id], clock=self.clock)

    def statuses(self) -> dict[str, ItemStatus]:
        with self.session() as session:
            rows = session.execute(
                select(MigrationItem.source_id, MigrationItem.status).where(
                    MigrationItem.job_id == self.job_id
                )
            ).all()
        return {r.source_id: r.status for r in rows}

    def refresh_done(self) -> None:
        self.dest.done = frozenset(
            sid for sid, status in self.statuses().items() if status is ItemStatus.DONE
        )

    def job_status(self) -> JobStatus:
        with self.session() as session:
            status = session.scalar(
                select(MigrationJob.status).where(MigrationJob.id == self.job_id)
            )
        assert status is not None
        return status


# A source tree: entry i is a folder or a file under the root or an earlier folder.
tree_entries = st.lists(st.tuples(st.booleans(), st.integers(0, 7)), min_size=1, max_size=8)


def _build_source(entries: list[tuple[bool, int]]) -> FakeStorage:
    source = FakeStorage()
    parents = [ROOT_ID]
    for i, (is_folder, parent_pick) in enumerate(entries):
        parent = parents[parent_pick % len(parents)]
        if is_folder:
            parents.append(source.add_container(f"d{i}", parent).source_id)
        else:
            source.add_item(f"f{i}.txt", f"data-{i}".encode(), parent)
    return source


class ResumeMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.tmp = Path(tempfile.mkdtemp(prefix="ocm-resume-"))
        self.engine = create_engine(f"sqlite:///{(self.tmp / 'ocm.db').as_posix()}")
        Base.metadata.create_all(self.engine)
        with Session(self.engine) as session:
            session.add(
                Tenant(id=DEFAULT_TENANT_ID, name=DEFAULT_TENANT_NAME, slug=DEFAULT_TENANT_SLUG)
            )
            session.commit()
        self.h: Harness | None = None
        self.lost: list[Task] = []  # crashed or dropped messages, redeliverable (acks_late)
        self.extra_writes: Counter[str] = Counter()  # writes that landed, then the worker died

    @property
    def harness(self) -> Harness:
        assert self.h is not None
        return self.h

    @initialize(entries=tree_entries, concurrency=st.integers(1, 4))
    def setup(self, entries: list[tuple[bool, int]], concurrency: int) -> None:
        self.h = Harness(self.engine, _build_source(entries), concurrency)

    # ----- rules ------------------------------------------------------------------------

    @rule()
    def dispatch(self) -> None:
        self.harness.dispatch()

    @precondition(lambda self: self.h is not None and bool(self.h.queue))
    @rule(data=st.data())
    def complete_one(self, data: st.DataObject) -> None:
        queue = self.harness.queue
        index = data.draw(st.integers(0, len(queue) - 1), label="task")
        task = queue[index]
        del queue[index]
        self.harness.work(task)

    @precondition(lambda self: self.h is not None and bool(self.h.queue))
    @rule(data=st.data(), point=st.sampled_from(CRASH_POINTS))
    def crash_worker(self, data: st.DataObject, point: str) -> None:
        h = self.harness
        index = data.draw(st.integers(0, len(h.queue) - 1), label="task")
        task = h.queue[index]
        del h.queue[index]
        self.lost.append(task)
        if point == "lost":  # the worker died before it started the message
            return
        with h.session() as session:
            item = session.get(MigrationItem, task[0])
            assert item is not None
            sid = item.source_id
        if point == "read":
            h.source.faults.crash("read", item_id=sid)
        elif point == "before_write":
            h.dest.faults.crash("write", item_id=sid)
        else:
            h.dest.crash_after = sid
        try:
            h.work(task)
        except SimulatedCrash:
            if point == "after_write":
                self.extra_writes[sid] += 1
        else:  # stale message or no read for a folder: nothing crashed, nothing is lost
            self.lost.remove(task)
        finally:
            h.source.faults.clear()
            h.dest.faults.clear()
            h.dest.crash_after = None

    @precondition(lambda self: bool(self.lost))
    @rule(data=st.data())
    def redeliver(self, data: st.DataObject) -> None:
        index = data.draw(st.integers(0, len(self.lost) - 1), label="lost task")
        self.harness.work(self.lost.pop(index))

    @rule()
    def expire_leases(self) -> None:
        self.harness.expire_leases()

    @rule(seconds=st.integers(1, 300))
    def tick(self, seconds: int) -> None:
        self.harness.clock.advance(seconds)

    @precondition(lambda self: self.h is not None and self.h.job_status() in ENUMERABLE_STATUSES)
    @rule(crash_after=st.none() | st.integers(0, 8))
    def reenumerate(self, crash_after: int | None) -> None:
        h = self.harness
        if crash_after is not None:
            h.source.faults.crash("enumerate", after=crash_after)
        try:
            h.enumerate()
        except SimulatedCrash:
            pass  # job left enumerating; a later enumeration resumes it
        finally:
            h.source.faults.clear()

    @precondition(
        lambda self: (
            self.h is not None and self.h.job_status() in (JobStatus.RUNNING, JobStatus.ENUMERATING)
        )
    )
    @rule()
    def pause(self) -> None:
        with self.harness.session() as session:
            pause_job(session, self.harness.store, self.harness.job_id)

    @precondition(lambda self: self.h is not None and self.h.job_status() is JobStatus.PAUSED)
    @rule()
    def resume(self) -> None:
        with self.harness.session() as session:
            resume_job(session, self.harness.store, self.harness.job_id)

    # ----- invariants -------------------------------------------------------------------

    @invariant()
    def done_items_are_never_rewritten(self) -> None:
        if self.h is not None:
            assert self.h.dest.rewrites == [], f"re-transferred done items: {self.h.dest.rewrites}"

    # ----- end: resume until the job completes ------------------------------------------

    def teardown(self) -> None:
        try:
            if self.h is not None:
                self._drain_and_check(self.h)
        finally:
            self.engine.dispose()
            shutil.rmtree(self.tmp, ignore_errors=True)

    def _drain_and_check(self, h: Harness) -> None:
        h.source.faults.clear()
        h.dest.faults.clear()
        h.dest.crash_after = None
        if h.job_status() is JobStatus.PAUSED:
            with h.session() as session:
                resume_job(session, h.store, h.job_id)
        if h.job_status() in ENUMERABLE_STATUSES:
            h.enumerate()  # finishes an interrupted enumeration
        for _ in range(200):
            if h.job_status() is JobStatus.COMPLETED:
                break
            h.expire_leases()  # also passes any retry backoff
            h.dispatch()
            while h.queue or self.lost:
                h.work(h.queue.popleft() if h.queue else self.lost.pop())
        else:
            raise AssertionError(f"job did not complete: {h.statuses()}")

        while self.lost:  # late redeliveries after completion must change nothing
            h.work(self.lost.pop())

        statuses = h.statuses()
        source = h.source.snapshot()
        assert set(statuses) == {m.source_id for m in source.values()}
        assert all(s is ItemStatus.DONE for s in statuses.values()), statuses
        assert h.dest.rewrites == []
        assert set(h.dest.snapshot()) == set(source)  # each item exactly once, no duplicates
        for sid in statuses:
            # One write per item, plus one per attempt whose write landed but crashed.
            assert h.dest.landed[sid] == 1 + self.extra_writes[sid], (sid, h.dest.landed)


ResumeMachine.TestCase.settings = settings(
    deadline=None,
    stateful_step_count=30,
    suppress_health_check=[HealthCheck.too_slow],
)
TestResumeWithoutRetransfer = ResumeMachine.TestCase
