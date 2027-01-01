"""Unit tests for dispatch, retries, lease reset, and control commands (task 4.12).

Requirements 2.12 (bounded retries), 2.13 (resume after a crash), 2.14 (per-job concurrency
limit), and 9.4 (pause, resume, cancel). Runs on SQLite with the in-memory fake connectors
and the in-memory control store; the Redis store runs against fakeredis.
"""

from __future__ import annotations

import asyncio
import uuid
from collections import deque
from collections.abc import Iterator
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import fakeredis
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import Engine, create_engine, select, update
from sqlalchemy.orm import Session

from ocm.celery_app import celery_app
from ocm.config import get_settings
from ocm.connectors.client import ConnectorClient, ConnectorRef
from ocm.connectors.fakes import FakeStorage
from ocm.connectors.interface import ConnectorError, TokenSet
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
from ocm.engine.control import (
    InvalidJobTransitionError,
    cancel_job,
    pause_job,
    resume_job,
)
from ocm.engine.control_store import (
    ControlStore,
    InMemoryControlStore,
    JobFlag,
    RedisControlStore,
    slot_token,
)
from ocm.engine.dispatch import (
    DispatchResult,
    JobNotFoundError,
    count_in_progress,
    dispatch_job,
    reconcile_slots,
    reset_stale_items,
)
from ocm.engine.enumerate import ItemSource, enumerate_into
from ocm.engine.path_policy import PATH_TOO_LONG
from ocm.engine.retry import LEASE_EXPIRED, HandoffEvent, RetryDecision, RetryPolicy
from ocm.engine.transfer import PARENT_FAILED, PARENT_PENDING, TransferOutcome

BACKEND_ROOT = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
LEASE = timedelta(minutes=10)


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)


async def _no_sleep(_: float) -> None:
    return None


def _client(fake: FakeStorage) -> ConnectorClient:
    return ConnectorClient(
        fake, TokenSet("token"), ConnectorRef(DEFAULT_TENANT_ID, uuid.uuid4()), sleep=_no_sleep
    )


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite:///{(tmp_path / 'ocm.db').as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            Tenant(id=DEFAULT_TENANT_ID, name=DEFAULT_TENANT_NAME, slug=DEFAULT_TENANT_SLUG)
        )
        session.commit()
    yield engine
    engine.dispose()


class Harness:
    """One job between two fakes, a queue standing in for Celery, and a fake clock."""

    def __init__(
        self,
        engine: Engine,
        source: FakeStorage,
        *,
        concurrency: int = 8,
        max_retries: int = 3,
        store: ControlStore | None = None,
        dest: FakeStorage | None = None,
    ) -> None:
        self.engine, self.source, self.dest = engine, source, dest or FakeStorage()
        self.clock = Clock()
        self.store: ControlStore = store or InMemoryControlStore()
        self.queue: deque[tuple[uuid.UUID, int]] = deque()
        self.dispatches: list[uuid.UUID] = []
        self.handoffs: list[HandoffEvent] = []
        self.runtime = tasks.EngineRuntime(
            store=self.store,
            enqueue_transfer=lambda item_id, attempt: self.queue.append((item_id, attempt)),
            schedule_dispatch=self.dispatches.append,
            retry=RetryPolicy(clock=self.clock),
            handoff=self.handoffs.append,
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
                max_retries=max_retries,
            )
            session.add(job)
            session.commit()
            self.job_id = job.id
            self.clients = {conns[0].id: _client(self.source), conns[1].id: _client(self.dest)}
        with Session(engine) as session:
            loaded = session.get(MigrationJob, self.job_id)
            assert loaded is not None
            asyncio.run(enumerate_into(session, loaded, self.source, commit=True))

    def session(self) -> Session:
        return Session(self.engine)

    async def _resolve(self, session: Session, instance: ConnectorInstance) -> ItemSource:
        return self.clients[instance.id]

    def dispatch(self, **kwargs: Any) -> DispatchResult:
        with self.session() as session:
            return dispatch_job(
                session, self.job_id, self.store, self.runtime.enqueue_transfer,
                clock=self.clock, **kwargs,
            )  # fmt: skip

    def work(self, item_id: uuid.UUID, attempt: int) -> TransferOutcome:
        return asyncio.run(
            tasks.run_transfer_item(item_id, attempt, self.session, self._resolve, self.runtime)
        )

    def work_all(self) -> list[TransferOutcome]:
        outcomes = []
        while self.queue:
            outcomes.append(self.work(*self.queue.popleft()))
        return outcomes

    def run_to_end(self, max_rounds: int = 50) -> None:
        for _ in range(max_rounds):
            result = self.dispatch()
            self.work_all()
            if result.completed or self.job().status is JobStatus.COMPLETED:
                return
            self.clock.advance(600)  # past any backoff
        raise AssertionError("job did not complete")

    def item(self, source_id: str) -> MigrationItem:
        with self.session() as session:
            item = session.scalars(
                select(MigrationItem).where(
                    MigrationItem.job_id == self.job_id, MigrationItem.source_id == source_id
                )
            ).one()
            session.expunge(item)
            return item

    def job(self) -> MigrationJob:
        with self.session() as session:
            job = session.get(MigrationJob, self.job_id)
            assert job is not None
            session.expunge(job)
            return job

    def in_progress(self) -> int:
        with self.session() as session:
            return count_in_progress(session, self.job_id)


def _files(n: int) -> FakeStorage:
    source = FakeStorage()
    for i in range(n):
        source.add_item(f"f{i}.txt", f"data-{i}".encode())
    return source


def _short_paths() -> FakeStorage:
    return FakeStorage(limits=replace(FakeStorage.default_limits, max_path_length=4))


# ----- dispatch -----------------------------------------------------------------------


def test_parents_are_dispatched_before_children(engine: Engine) -> None:
    source = FakeStorage()
    docs = source.add_container("Docs")
    sub = source.add_container("Sub", docs.source_id)
    a = source.add_item("a.txt", b"a", sub.source_id)
    h = Harness(engine, source)

    first = h.dispatch()
    assert [h.item(docs.source_id).id] == [i for i, _ in first.claimed]
    assert first.stopped == "idle" and not first.completed

    h.work_all()
    assert [i for i, _ in h.dispatch().claimed] == [h.item(sub.source_id).id]
    h.work_all()
    assert [i for i, _ in h.dispatch().claimed] == [h.item(a.source_id).id]
    h.work_all()

    final = h.dispatch()
    assert final.claimed == [] and final.completed
    assert h.job().status is JobStatus.COMPLETED
    assert set(h.dest.snapshot()) == {"/Docs", "/Docs/Sub", "/Docs/Sub/a.txt"}


def test_claim_sets_in_progress_increments_attempt_and_enqueues(engine: Engine) -> None:
    h = Harness(engine, _files(1))
    result = h.dispatch()
    ((item_id, attempt),) = result.claimed
    with h.session() as session:
        row = session.get(MigrationItem, item_id)
        assert row is not None
        assert (row.status, row.attempt) == (ItemStatus.IN_PROGRESS, 1)
        assert row.claimed_at is not None
    assert attempt == 1
    assert list(h.queue) == [(item_id, 1)]
    assert set(h.store.holders(h.job_id)) == {slot_token(item_id, 1)}


def test_concurrency_limit_bounds_in_flight_items(engine: Engine) -> None:
    h = Harness(engine, _files(5), concurrency=2)

    first = h.dispatch()
    assert len(first.claimed) == 2 and first.stopped == "limit"
    assert h.in_progress() == 2
    assert h.dispatch().claimed == []  # still at the limit

    # Finishing one item frees exactly one slot and schedules the next dispatch.
    h.work(*h.queue.popleft())
    assert h.dispatches == [h.job_id]
    assert len(h.dispatch().claimed) == 1
    assert h.in_progress() == 2

    # The Throughput_Controller's override replaces the configured limit.
    h.store.set_limit(h.job_id, 3)
    assert len(h.dispatch().claimed) == 1
    assert h.in_progress() == 3

    while h.job().status is not JobStatus.COMPLETED:
        h.work_all()
        h.dispatch()
        assert h.in_progress() <= 3
    assert len(h.dest.snapshot()) == 5


def test_max_claims_per_call(engine: Engine) -> None:
    h = Harness(engine, _files(3))
    result = h.dispatch(max_claims=2)
    assert len(result.claimed) == 2 and result.stopped == "max_claims"


def test_dispatch_unknown_job(engine: Engine) -> None:
    with Session(engine) as session, pytest.raises(JobNotFoundError):
        dispatch_job(session, uuid.uuid4(), InMemoryControlStore(), lambda _i, _a: None)


def test_enumerating_job_is_dispatched_but_not_completed(engine: Engine) -> None:
    h = Harness(engine, _files(1))
    with h.session() as session:
        session.execute(
            update(MigrationJob)
            .where(MigrationJob.id == h.job_id)
            .values(status=JobStatus.ENUMERATING)
        )
        session.commit()
    assert len(h.dispatch().claimed) == 1
    h.work_all()
    result = h.dispatch()
    assert not result.completed and h.job().status is JobStatus.ENUMERATING


# ----- retries ------------------------------------------------------------------------


def test_retry_policy_decisions() -> None:
    policy = RetryPolicy(backoff_base=5, backoff_max=12)
    assert policy.decide("FORBIDDEN", 0, 3) == RetryDecision(True, 1, 5)
    assert policy.decide("FORBIDDEN", 1, 3).delay_seconds == 10
    assert policy.decide("FORBIDDEN", 2, 3).delay_seconds == 12  # capped
    assert not policy.decide("FORBIDDEN", 3, 3).requeue  # 4th failure with N=3
    assert not policy.decide(PATH_TOO_LONG, 0, 3).requeue
    assert not policy.decide(PARENT_FAILED, 0, 3).requeue
    pending = policy.decide(PARENT_PENDING, 2, 3)
    assert pending.requeue and pending.failure_count == 2  # not counted as a failure
    assert not policy.decide(None, 0, 0).requeue  # max_retries=0: no retry


def test_retryable_failure_requeues_with_backoff_then_succeeds(engine: Engine) -> None:
    source = _files(1)
    h = Harness(engine, source)
    (meta,) = source.snapshot().values()
    h.dest.faults.fail("write", lambda: ConnectorError(code="FORBIDDEN"), item_id=meta.source_id)

    h.dispatch()
    (outcome,) = h.work_all()
    assert (outcome.status, outcome.applied) == (ItemStatus.PENDING, True)
    item = h.item(meta.source_id)
    assert (item.status, item.failure_count, item.error_code) == (
        ItemStatus.PENDING,
        1,
        "FORBIDDEN",
    )
    assert h.store.holders(h.job_id) == {}  # slot released on re-queue

    assert h.dispatch().claimed == []  # still backing off (5 s)
    h.clock.advance(5)
    assert [a for _, a in h.dispatch().claimed] == [2]
    h.work_all()
    item = h.item(meta.source_id)
    assert (item.status, item.attempt, item.failure_count) == (ItemStatus.DONE, 2, 1)
    assert h.dispatch().completed
    assert h.handoffs == []


def test_retries_exhausted_fail_the_item_and_hand_off(engine: Engine) -> None:
    source = _files(1)
    h = Harness(engine, source, max_retries=2)
    (meta,) = source.snapshot().values()
    h.dest.faults.fail("write", lambda: ConnectorError(code="FORBIDDEN"), times=10)

    h.run_to_end()

    item = h.item(meta.source_id)
    # N=2 retries: attempted N+1 = 3 times, then failed (Req 2.12).
    assert (item.status, item.attempt, item.failure_count) == (ItemStatus.FAILED, 3, 3)
    assert h.dest.calls["write"] == 3
    assert [(e.item_id, e.attempt, e.error_code) for e in h.handoffs] == [(item.id, 3, "FORBIDDEN")]
    assert h.job().status is JobStatus.COMPLETED


def test_non_retryable_failure_fails_at_once(engine: Engine) -> None:
    h = Harness(engine, _files(1), dest=_short_paths())
    h.dispatch()
    (outcome,) = h.work_all()
    assert (outcome.status, outcome.error_code) == (ItemStatus.FAILED, PATH_TOO_LONG)
    assert len(h.handoffs) == 1


def test_handoff_errors_do_not_break_settlement(engine: Engine) -> None:
    h = Harness(engine, _files(1), dest=_short_paths())

    def broken(_: HandoffEvent) -> None:
        raise RuntimeError("hook down")

    h.runtime = replace(h.runtime, handoff=broken)
    h.dispatch()
    (outcome,) = h.work_all()
    assert outcome.status is ItemStatus.FAILED
    assert h.store.holders(h.job_id) == {}


# ----- lease reset and resume ---------------------------------------------------------


def test_stale_in_progress_item_is_reset_and_resumed(engine: Engine) -> None:
    h = Harness(engine, _files(3))
    h.dispatch()
    first = h.queue.popleft()
    h.work(*first)
    h.queue.clear()  # the worker holding the other two claims dies

    with h.session() as session:  # within the lease nothing is reset
        assert reset_stale_items(session, h.store, lease=LEASE, retry=h.runtime.retry) == []
    h.clock.advance(LEASE.total_seconds() + 1)
    with h.session() as session:
        resets = reset_stale_items(session, h.store, lease=LEASE, retry=h.runtime.retry)
    assert {r.status for r in resets} == {ItemStatus.PENDING} and len(resets) == 2
    assert h.store.holders(h.job_id) == {}
    for r in resets:
        with h.session() as session:
            item = session.get(MigrationItem, r.item_id)
            assert item is not None
            assert (item.failure_count, item.error_code) == (1, LEASE_EXPIRED)

    h.run_to_end()
    # Completed items are never transferred again (Req 2.13).
    assert h.dest.calls["write"] == 3
    assert len(h.dest.snapshot()) == 3


def test_late_worker_after_lease_reset_does_not_apply(engine: Engine) -> None:
    h = Harness(engine, _files(1))
    h.dispatch()
    stale = h.queue.popleft()
    h.clock.advance(LEASE.total_seconds() + 1)
    with h.session() as session:
        reset_stale_items(session, h.store, lease=LEASE, retry=h.runtime.retry)
    h.clock.advance(600)
    h.dispatch()  # re-claimed at attempt 2
    assert set(h.store.holders(h.job_id)) == {slot_token(stale[0], 2)}

    late = h.work(*stale)
    assert not late.applied
    assert set(h.store.holders(h.job_id)) == {slot_token(stale[0], 2)}  # new claim keeps its slot
    assert h.work(*h.queue.popleft()).status is ItemStatus.DONE


def test_lease_expiry_counts_toward_retries(engine: Engine) -> None:
    h = Harness(engine, _files(1), max_retries=0)
    h.dispatch()
    h.clock.advance(LEASE.total_seconds() + 1)
    with h.session() as session:
        (reset,) = reset_stale_items(
            session, h.store, lease=LEASE, retry=h.runtime.retry, handoff=h.handoffs.append
        )
    assert reset.status is ItemStatus.FAILED
    assert [e.error_code for e in h.handoffs] == [LEASE_EXPIRED]


def test_reconcile_frees_leaked_slots_only(engine: Engine) -> None:
    h = Harness(engine, _files(2))
    h.dispatch()
    live, leaked = h.queue.popleft(), h.queue.popleft()
    with h.session() as session:  # done, but the worker died before releasing its slot
        session.execute(
            update(MigrationItem)
            .where(MigrationItem.id == leaked[0])
            .values(status=ItemStatus.DONE)
        )
        session.commit()
    h.store.try_acquire(h.job_id, "garbage", 10, h.clock().timestamp())

    with h.session() as session:  # inside the grace period nothing is freed
        assert reconcile_slots(session, h.store, [h.job_id], clock=h.clock) == 0
    h.clock.advance(120)
    with h.session() as session:
        assert reconcile_slots(session, h.store, [h.job_id], clock=h.clock) == 2
    assert set(h.store.holders(h.job_id)) == {slot_token(*live)}


def test_run_reset_stale_task_body(engine: Engine) -> None:
    h = Harness(engine, _files(1))
    h.dispatch()
    h.queue.clear()
    h.clock.advance(LEASE.total_seconds() + 1)
    resets = tasks.run_reset_stale(h.session, h.runtime)
    assert len(resets) == 1
    assert h.dispatches == [h.job_id]


# ----- control commands ---------------------------------------------------------------


def test_pause_resume_cancel(engine: Engine) -> None:
    h = Harness(engine, _files(4), concurrency=1)
    assert len(h.dispatch().claimed) == 1

    with h.session() as session:
        assert pause_job(session, h.store, h.job_id) is JobStatus.PAUSED
    assert h.store.get_flag(h.job_id) is JobFlag.PAUSED
    h.work_all()  # the in-flight item finishes
    paused = h.dispatch()
    assert (paused.claimed, paused.stopped) == ([], "paused")

    with h.session() as session:
        assert resume_job(session, h.store, h.job_id) is JobStatus.RUNNING
    assert h.store.get_flag(h.job_id) is None
    assert len(h.dispatch().claimed) == 1

    with h.session() as session:
        assert cancel_job(session, h.store, h.job_id) is JobStatus.CANCELLED
        with pytest.raises(InvalidJobTransitionError):
            resume_job(session, h.store, h.job_id)
        assert cancel_job(session, h.store, h.job_id) is JobStatus.CANCELLED  # idempotent
    h.work_all()
    cancelled = h.dispatch()
    assert (cancelled.claimed, cancelled.stopped, cancelled.completed) == ([], "cancelled", False)
    assert h.job().status is JobStatus.CANCELLED


@pytest.mark.parametrize("flag", list(JobFlag))
def test_store_flag_alone_stops_claims(engine: Engine, flag: JobFlag) -> None:
    """A flag in the store stops claims even before PostgreSQL shows the new status."""
    h = Harness(engine, _files(2))
    h.store.set_flag(h.job_id, flag)
    assert h.dispatch().stopped == flag.value


def test_status_alone_stops_claims(engine: Engine) -> None:
    """If the store lost the flag, the PostgreSQL status still stops claims."""
    h = Harness(engine, _files(2))
    with h.session() as session:
        pause_job(session, h.store, h.job_id)
    h.store.set_flag(h.job_id, None)
    assert h.dispatch().stopped == "paused"


def test_control_unknown_job(engine: Engine) -> None:
    with Session(engine) as session, pytest.raises(JobNotFoundError):
        pause_job(session, InMemoryControlStore(), uuid.uuid4())


def test_control_and_dispatch_celery_tasks(engine: Engine, monkeypatch: pytest.MonkeyPatch) -> None:
    h = Harness(engine, _files(1))
    monkeypatch.setattr(tasks, "_default_session_factory", h.session)
    tasks.set_engine_runtime(h.runtime)
    try:
        for name in ("dispatch", "dispatch_active_jobs", "reset_stale", "pause", "resume"):
            assert getattr(tasks, name).name in celery_app.tasks
        assert tasks.dispatch_active_jobs() == 1
        assert h.dispatches == [h.job_id]
        assert tasks.pause(str(h.job_id)) == "paused"
        assert tasks.dispatch(str(h.job_id)) == {
            "claimed": 0,
            "stopped": "paused",
            "completed": False,
        }
        assert tasks.resume(str(h.job_id)) == "running"
        assert h.dispatches == [h.job_id, h.job_id]
        assert tasks.dispatch(str(h.job_id))["claimed"] == 1
        assert tasks.reset_stale() == 0
        assert tasks.cancel(str(h.job_id)) == "cancelled"
    finally:
        tasks.set_engine_runtime(None)


def test_beat_schedules_sweeps_within_30_seconds() -> None:
    schedule = celery_app.conf.beat_schedule
    assert schedule["dispatch-active-jobs"]["task"] == "ocm.engine.dispatch_active_jobs"
    assert schedule["dispatch-active-jobs"]["schedule"] <= 30
    assert schedule["reset-stale-items"]["task"] == "ocm.engine.reset_stale"


# ----- Redis control store ------------------------------------------------------------


def test_redis_control_store_semantics() -> None:
    store = RedisControlStore(fakeredis.FakeRedis())
    job = uuid.uuid4()

    assert store.get_flag(job) is None
    store.set_flag(job, JobFlag.PAUSED)
    assert store.get_flag(job) is JobFlag.PAUSED
    store.set_flag(job, None)
    assert store.get_flag(job) is None

    assert store.get_limit(job) is None
    store.set_limit(job, 2)
    assert store.get_limit(job) == 2
    store.set_limit(job, None)
    assert store.get_limit(job) is None

    assert store.try_acquire(job, "a:1", 2, 1.0)
    assert store.try_acquire(job, "a:1", 2, 2.0)  # already held: no second slot
    assert store.try_acquire(job, "b:1", 2, 3.0)
    assert not store.try_acquire(job, "c:1", 2, 4.0)
    assert store.holders(job) == {"a:1": 1.0, "b:1": 3.0}
    store.release(job, "a:1")
    store.release(job, "a:1")  # idempotent
    assert store.try_acquire(job, "c:1", 2, 5.0)
    assert set(store.holders(job)) == {"b:1", "c:1"}
    assert store.holders(uuid.uuid4()) == {}


def test_dispatch_with_redis_store(engine: Engine) -> None:
    h = Harness(engine, _files(3), concurrency=2, store=RedisControlStore(fakeredis.FakeRedis()))
    assert len(h.dispatch().claimed) == 2
    h.run_to_end()
    assert len(h.dest.snapshot()) == 3


# ----- schema -------------------------------------------------------------------------


def test_dispatch_columns_migration_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite:///{(tmp_path / 'round_trip.db').as_posix()}"
    monkeypatch.setenv("OCM_DATABASE_URL", url)
    get_settings.cache_clear()
    cfg = Config(str(BACKEND_ROOT / "alembic.ini"))

    def columns(table: str) -> set[str]:
        eng = create_engine(url)
        try:
            with eng.connect() as conn:
                rows = conn.exec_driver_sql(f"PRAGMA table_info({table})").all()
        finally:
            eng.dispose()
        return {row[1] for row in rows}

    item_cols = {"failure_count", "claimed_at", "next_attempt_at"}
    try:
        command.upgrade(cfg, "head")
        assert item_cols <= columns("migration_items")
        assert "max_retries" in columns("migration_jobs")
        command.downgrade(cfg, "0002")
        assert not item_cols & columns("migration_items")
        assert "max_retries" not in columns("migration_jobs")
        command.upgrade(cfg, "head")
        assert item_cols <= columns("migration_items")
    finally:
        get_settings.cache_clear()


def test_tenant_quota_shared_across_jobs(engine: Engine) -> None:
    first = Harness(engine, _files(2))
    second = Harness(engine, _files(2), store=first.store)
    with Session(engine) as session:
        session.execute(update(Tenant).where(Tenant.id == DEFAULT_TENANT_ID).values(worker_quota=1))
        session.commit()
    assert len(first.dispatch().claimed) == 1
    assert second.dispatch().stopped == "limit"
    first.work(*first.queue.popleft())
    assert len(second.dispatch().claimed) == 1
