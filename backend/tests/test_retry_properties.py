"""Property test for bounded retries (task 4.13).

Feature: open-cloud-migration, Property 11: Bounded retries.
For any sequence of failures and configured retry count N, an item is attempted at most N+1
times and is marked failed exactly when all attempts fail.

**Validates: Requirements 2.12**
"""

from __future__ import annotations

from collections.abc import Callable

from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import create_engine
from sqlalchemy.orm import Session

from ocm.connectors.fakes import FakeStorage
from ocm.connectors.interface import ConnectorError
from ocm.db import (
    DEFAULT_TENANT_ID,
    DEFAULT_TENANT_NAME,
    DEFAULT_TENANT_SLUG,
    Base,
    ItemStatus,
    JobStatus,
    Tenant,
)
from ocm.engine.format_converter import UNSUPPORTED_FORMAT
from ocm.engine.path_policy import PATH_TOO_LONG
from ocm.engine.retry import NON_RETRYABLE, RetryPolicy
from ocm.engine.transfer import PARENT_FAILED, PARENT_PENDING
from tests.test_dispatch import Harness

RETRYABLE = ("FORBIDDEN", "NOT_FOUND", "QUOTA_EXCEEDED", "HASH_MISMATCH")
FATAL = (PATH_TOO_LONG, UNSUPPORTED_FORMAT, PARENT_FAILED)

max_retries_st = st.integers(min_value=0, max_value=4)
# Error codes the destination raises on successive write attempts; writes succeed afterwards.
write_failures_st = st.lists(
    st.one_of(st.sampled_from(RETRYABLE), st.sampled_from(FATAL)), max_size=7
)


def _expected(script: list[str], max_retries: int) -> tuple[ItemStatus, int, int]:
    """(final status, attempts, failures) from a direct reading of Req 2.12."""
    for attempt, code in enumerate(script, start=1):
        if code in NON_RETRYABLE or attempt == max_retries + 1:
            return ItemStatus.FAILED, attempt, attempt
    return ItemStatus.DONE, len(script) + 1, len(script)


def _error(code: str) -> Callable[[], ConnectorError]:
    return lambda: ConnectorError(code=code)


@settings(deadline=None)
@given(max_retries=max_retries_st, script=write_failures_st)
def test_item_attempted_at_most_n_plus_one_times(max_retries: int, script: list[str]) -> None:
    """Feature: open-cloud-migration, Property 11: Bounded retries (end to end)."""
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            session.add(
                Tenant(id=DEFAULT_TENANT_ID, name=DEFAULT_TENANT_NAME, slug=DEFAULT_TENANT_SLUG)
            )
            session.commit()
        source = FakeStorage()
        meta = source.add_item("f.txt", b"payload")
        dest = FakeStorage()
        for code in script:  # faults are consumed in order, one per write call
            dest.faults.fail("write", _error(code))
        h = Harness(engine, source, max_retries=max_retries, dest=dest)

        h.run_to_end(max_rounds=max_retries + 3)

        status, attempts, failures = _expected(script, max_retries)
        item = h.item(meta.source_id)
        assert item.attempt <= max_retries + 1
        assert dest.calls["write"] == attempts == item.attempt
        assert (item.status, item.failure_count) == (status, failures)
        # Failed exactly when every attempt failed; the hand-off fires once for a failed item.
        assert [(e.item_id, e.attempt) for e in h.handoffs] == (
            [(item.id, attempts)] if status is ItemStatus.FAILED else []
        )
        assert (item.status is ItemStatus.DONE) == ("/f.txt" in dest.snapshot())
        assert h.job().status is JobStatus.COMPLETED
    finally:
        engine.dispose()


@given(
    max_retries=max_retries_st,
    codes=st.lists(
        st.one_of(st.sampled_from(RETRYABLE), st.sampled_from(FATAL), st.just(PARENT_PENDING)),
        max_size=20,
    ),
)
def test_retry_policy_bounds_counted_failures(max_retries: int, codes: list[str]) -> None:
    """Feature: open-cloud-migration, Property 11: Bounded retries (policy, with PARENT_PENDING).

    Feeds the decision function a failure on every attempt until it stops re-queueing.
    PARENT_PENDING re-queues without counting, so only counted failures are bounded by N+1.
    """
    policy = RetryPolicy()
    failure_count = 0
    counted = 0
    final_requeue = True
    for code in codes:
        decision = policy.decide(code, failure_count, max_retries)
        if code == PARENT_PENDING:
            assert decision.requeue and decision.failure_count == failure_count
        else:
            counted += 1
            assert decision.failure_count == failure_count + 1 == counted
            fatal = code in NON_RETRYABLE or counted == max_retries + 1
            assert decision.requeue is not fatal
            if decision.requeue:
                assert decision.delay_seconds > 0
        failure_count = decision.failure_count
        final_requeue = decision.requeue
        if not final_requeue:
            break
    assert counted <= max_retries + 1
    if final_requeue:  # ran out of failures: never failed, and retries were not exhausted
        assert all(c not in NON_RETRYABLE for c in codes if c != PARENT_PENDING)
        assert counted <= max_retries
