"""Property tests for the Throughput_Controller (tasks 17.4, 17.5).

Feature: open-cloud-migration, Property 24: Throughput controller bounds and steps
Feature: open-cloud-migration, Property 13: Concurrency limit respected
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from functools import partial

import fakeredis
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.db import DEFAULT_TENANT_ID, ConnectorInstance, JobKind, JobStatus
from ocm.db.models import MigrationJob
from ocm.db.scheduling import ConcurrencyEvent
from ocm.engine.control_store import (
    ControlStore,
    InMemoryControlStore,
    RedisControlStore,
    account_member,
)
from ocm.throughput.controller import Metrics, TCConfig, TCState, step
from ocm.throughput.loop import run_controller
from ocm.throughput.store import InMemoryThroughputStore, RedisThroughputStore, ThroughputStore
from tests.engine_harness import memory_engine

configs = st.builds(
    lambda lo, span, stp, thr, quiet: TCConfig(
        min=lo, max=lo + span, step=stp, threshold=thr, quiet_interval=quiet
    ),
    st.integers(1, 8),
    st.integers(0, 24),
    st.integers(1, 3),
    st.sampled_from([0.0, 0.02, 0.1, 0.5]),
    st.sampled_from([30.0, 120.0]),
)
windows = st.builds(
    lambda req, share, elapsed: (Metrics(req, min(req, int(req * share))), elapsed),
    st.integers(0, 500),
    st.sampled_from([0.0, 0.0, 0.0, 0.01, 0.03, 0.2, 1.0]),
    st.sampled_from([10.0, 10.0, 5.0, 30.0]),
)


@given(cfg=configs, start=st.integers(0, 40), sequence=st.lists(windows, max_size=60))
def test_controller_bounds_and_steps(
    cfg: TCConfig, start: int, sequence: list[tuple[Metrics, float]]
) -> None:
    state = TCState(start)
    concurrency = min(max(start, cfg.min), cfg.max)
    quiet = 0.0
    for window, elapsed in sequence:
        state, change = step(state, window, cfg, elapsed)
        assert cfg.min <= state.concurrency <= cfg.max
        quiet = 0.0 if window.rate_limited else quiet + elapsed
        if window.requests and window.rate_limited / window.requests > cfg.threshold:
            expected = max(cfg.min, concurrency // 2)
            assert state.concurrency == expected
            assert change is None if expected == concurrency else change is not None
            if change is not None:
                assert (change.trigger, change.new) == ("rate_limit", expected)
                assert change.new < change.old
            quiet = 0.0
        elif quiet >= cfg.quiet_interval and concurrency < cfg.max:
            assert change is not None and change.trigger == "quiet"
            assert change.new == min(cfg.max, concurrency + cfg.step)
            assert state.concurrency == change.new
            quiet = 0.0
        else:
            assert change is None and state.concurrency == concurrency
        if change is not None:
            assert change.old == concurrency and change.new == state.concurrency
        concurrency = state.concurrency
        assert state.quiet_seconds == quiet


def test_default_config_matches_the_requirements() -> None:
    cfg = TCConfig()
    assert (cfg.threshold, cfg.window_seconds, cfg.quiet_interval, cfg.step) == (
        0.02,
        60.0,
        120.0,
        1,
    )


# ----- the loop: events recorded, limit written ----------------------------------------


def _at(instant: datetime) -> datetime:
    return instant


@settings(deadline=None, max_examples=100)
@given(
    rounds=st.lists(
        st.tuples(st.integers(0, 50), st.integers(0, 50), st.integers(0, 3)), max_size=12
    ),
    bounds=st.tuples(st.integers(1, 4), st.integers(0, 12)),
)
def test_loop_records_every_change_and_sets_the_job_limit(
    rounds: list[tuple[int, int, int]], bounds: tuple[int, int]
) -> None:
    engine = memory_engine()
    control = InMemoryControlStore()
    metrics = InMemoryThroughputStore()
    lo, span = bounds
    with Session(engine) as session:
        conns = [
            ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=f"c{n}", type="f") for n in (1, 2)
        ]
        session.add_all(conns)
        session.flush()
        job = MigrationJob(
            tenant_id=DEFAULT_TENANT_ID,
            kind=JobKind.STORAGE,
            source_conn=conns[0].id,
            dest_conn=conns[1].id,
            status=JobStatus.RUNNING,
            adaptive=True,
            concurrency_min=lo,
            concurrency_max=lo + span,
        )
        session.add(job)
        session.commit()
        job_id, accounts = job.id, [str(conns[0].id), str(conns[1].id)]
    now = datetime(2026, 3, 1, tzinfo=UTC)
    for src_requests, dst_requests, limited in rounds:
        now += timedelta(seconds=10)
        at = now.timestamp() - 1
        for account, requests in zip(accounts, (src_requests, dst_requests), strict=True):
            for _ in range(requests):
                metrics.record_request(account, at)
        for _ in range(min(limited, dst_requests)):
            metrics.record_rate_limit(accounts[1], at)
        with Session(engine, expire_on_commit=False) as session:
            before = {a: (metrics.get_state(job_id, a) or None) for a in accounts}
            events = run_controller(session, control, metrics, clock=partial(_at, now))
        states = {a: metrics.get_state(job_id, a) for a in accounts}
        for event in events:
            prior = before[event.connector_account]
            old = prior.concurrency if prior else lo + span
            assert (event.old, event.trigger) == (old, event.trigger)
            assert event.new == states[event.connector_account].concurrency  # type: ignore[union-attr]
        limit = control.get_limit(job_id)
        assert limit is not None and lo <= limit <= lo + span
        assert limit == min(s.concurrency for s in states.values() if s is not None)
    with Session(engine) as session:
        stored = list(session.scalars(select(ConcurrencyEvent)))
        assert all(e.trigger in ("rate_limit", "quiet") and e.old != e.new for e in stored)
        assert all(e.connector_account in accounts and e.job_id == job_id for e in stored)
    engine.dispose()


def test_redis_throughput_store_matches_in_memory() -> None:
    redis_store = RedisThroughputStore(fakeredis.FakeRedis())
    stores: list[ThroughputStore] = [InMemoryThroughputStore(), redis_store]
    job = uuid.uuid4()
    for store in stores:
        for t in (100.2, 100.9, 101.5, 160.0):
            store.record_request("a", t)
        store.record_rate_limit("a", 101.0)
        assert store.metrics("a", 100, 101) == Metrics(3, 1)
        assert store.metrics("a", 102, 159) == Metrics(0, 0)
        assert store.get_state(job, "a") is None
    from ocm.throughput.store import StoredState

    for store in stores:
        store.set_state(job, "a", StoredState(4, 20.0, 1.0, 2.0))
        assert store.get_state(job, "a") == StoredState(4, 20.0, 1.0, 2.0)


# ----- Property 13: concurrency limits across jobs sharing an account -------------------


class ConcurrencyMachine(RuleBasedStateMachine):
    """Jobs claim and release slots in one store; two jobs share each provider account."""

    def __init__(self) -> None:
        super().__init__()
        self.stores: list[ControlStore] = [
            InMemoryControlStore(),
            RedisControlStore(fakeredis.FakeRedis()),
        ]
        self.jobs = [uuid.uuid4() for _ in range(3)]
        # job 0 and job 1 share account "A"; job 1 and job 2 share "B".
        self.accounts = {self.jobs[0]: ["A"], self.jobs[1]: ["A", "B"], self.jobs[2]: ["B"]}
        self.limits = dict.fromkeys(self.jobs, 2)
        self.budgets = {"A": 3, "B": 2}
        self.held: dict[uuid.UUID, set[str]] = {j: set() for j in self.jobs}
        self.n = 0

    def _budgets(self, job: uuid.UUID) -> list[tuple[str, int]]:
        return [(a, self.budgets[a]) for a in self.accounts[job]]

    @rule(job=st.integers(0, 2))
    def claim(self, job: int) -> None:
        job_id = self.jobs[job]
        self.n += 1
        token = f"{uuid.uuid4()}:{self.n}"
        results = {
            s.try_acquire(job_id, token, self.limits[job_id], float(self.n), self._budgets(job_id))
            for s in self.stores
        }
        assert len(results) == 1, "stores disagree"
        (won,) = results
        in_job = len(self.held[job_id])
        in_accounts = {
            a: sum(len(self.held[j]) for j in self.jobs if a in self.accounts[j])
            for a in self.accounts[job_id]
        }
        free = in_job < self.limits[job_id] and all(
            in_accounts[a] < self.budgets[a] for a in self.accounts[job_id]
        )
        assert won == free
        if won:
            self.held[job_id].add(token)

    @precondition(lambda self: any(self.held.values()))
    @rule(data=st.data())
    def release(self, data: st.DataObject) -> None:
        job_id = data.draw(st.sampled_from([j for j in self.jobs if self.held[j]]))
        token = data.draw(st.sampled_from(sorted(self.held[job_id])))
        for store in self.stores:
            store.release(job_id, token)
        self.held[job_id].discard(token)

    @rule(job=st.integers(0, 2), limit=st.integers(0, 4))
    def set_limit(self, job: int, limit: int) -> None:
        """The Throughput_Controller lowering or raising a job's limit."""
        self.limits[self.jobs[job]] = limit

    @rule(account=st.sampled_from(["A", "B"]), budget=st.integers(1, 4))
    def set_budget(self, account: str, budget: int) -> None:
        self.budgets[account] = budget

    @invariant()
    def store_matches_model(self) -> None:
        for store in self.stores:
            for job_id in self.jobs:
                assert set(store.holders(job_id)) == self.held[job_id]
            for account in ("A", "B"):
                expected = {
                    account_member(j, t)
                    for j in self.jobs
                    if account in self.accounts[j]
                    for t in self.held[j]
                }
                assert set(store.account_holders(account)) == expected


TestConcurrency = ConcurrencyMachine.TestCase
TestConcurrency.settings = settings(max_examples=100, stateful_step_count=30, deadline=None)
