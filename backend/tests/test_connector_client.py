"""Unit tests for ConnectorClient (Req 1.4, 1.5, 1.6)."""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta

import pytest

from ocm.connectors import (
    AuthRefreshError,
    ConnectorError,
    ItemMeta,
    RateLimitedError,
    Scope,
    TokenSet,
    TransientConnectorError,
    WriteOptions,
)
from ocm.connectors.client import (
    AuthFailureNotice,
    ConnectorClient,
    ConnectorRef,
    RateLimitEvent,
    RetryPolicy,
    backoff_bounds,
    needs_refresh,
    retry_delay,
)
from ocm.connectors.fakes import FakeStorage

T0 = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
REF = ConnectorRef(uuid.UUID(int=1), uuid.UUID(int=2))
SKEW = timedelta(seconds=60)


def run[T](fn: Callable[[], Awaitable[T]]) -> T:
    async def main() -> T:
        return await fn()

    return asyncio.run(main())


async def collect[T](it: AsyncIterator[T]) -> list[T]:
    return [x async for x in it]


class Clock:
    def __init__(self, now: datetime = T0) -> None:
        self.now = now

    def __call__(self) -> datetime:
        return self.now


class Recorder:
    def __init__(self) -> None:
        self.sleeps: list[float] = []
        self.events: list[RateLimitEvent] = []
        self.paused: list[tuple[uuid.UUID, uuid.UUID, str]] = []
        self.notices: list[AuthFailureNotice] = []
        self.saved: list[TokenSet] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    async def rate_limited(self, event: RateLimitEvent) -> None:
        self.events.append(event)

    async def pause_jobs_for_connector(
        self, tenant_id: uuid.UUID, connector_id: uuid.UUID, reason: str
    ) -> Sequence[uuid.UUID]:
        self.paused.append((tenant_id, connector_id, reason))
        return (uuid.UUID(int=10), uuid.UUID(int=11))

    async def notify_auth_failure(self, notice: AuthFailureNotice) -> None:
        self.notices.append(notice)

    async def save_tokens(
        self, tenant_id: uuid.UUID, connector_id: uuid.UUID, tokens: TokenSet
    ) -> None:
        self.saved.append(tokens)


def make(
    fake: FakeStorage,
    tokens: TokenSet,
    clock: Clock,
    rec: Recorder,
    policy: RetryPolicy | None = None,
) -> ConnectorClient:
    return ConnectorClient(
        fake,
        tokens,
        REF,
        policy=policy,
        refresh_skew=SKEW,
        clock=clock,
        uniform=lambda a, b: b,
        sleep=rec.sleep,
        rate_limit_sink=rec,
        job_pauser=rec,
        notifier=rec,
        token_saver=rec,
    )


def authed_fake(clock: Clock) -> tuple[FakeStorage, TokenSet]:
    fake = FakeStorage(clock=clock, require_auth=True)
    tokens = run(lambda: fake.refresh(TokenSet("x", "r")))
    fake.calls.clear()
    return fake, tokens


# ----- pure functions -----


def test_needs_refresh_boundary() -> None:
    tokens = TokenSet("a", expires_at=T0)
    assert not needs_refresh(tokens, T0 - SKEW - timedelta(microseconds=1), SKEW)
    assert needs_refresh(tokens, T0 - SKEW, SKEW)
    assert needs_refresh(tokens, T0 + timedelta(hours=1), SKEW)
    assert not needs_refresh(TokenSet("a"), T0, SKEW)


def test_retry_delay_honors_retry_after_else_backoff() -> None:
    policy = RetryPolicy(base_delay=1.0, max_delay=10.0)
    assert retry_delay(42.5, 3, policy, lambda a, b: a) == 42.5
    assert retry_delay(0.0, 1, policy, lambda a, b: b) == 0.0
    assert backoff_bounds(1, policy) == (0.5, 1.0)
    assert backoff_bounds(3, policy) == (2.0, 4.0)
    assert backoff_bounds(10, policy) == (5.0, 10.0)
    assert backoff_bounds(10_000, policy) == (5.0, 10.0)  # no overflow
    for bad in (None, -1.0, float("nan"), float("inf")):
        assert retry_delay(bad, 3, policy, lambda a, b: a) == 2.0
    # A misbehaving jitter source is clamped into the bounds.
    assert retry_delay(None, 3, policy, lambda a, b: 1e9) == 4.0


def test_retry_policy_validation() -> None:
    with pytest.raises(ValueError):
        RetryPolicy(base_delay=0)
    with pytest.raises(ValueError):
        RetryPolicy(base_delay=5, max_delay=1)
    with pytest.raises(ValueError):
        backoff_bounds(0, RetryPolicy())


# ----- token refresh (Req 1.4) -----


def test_refreshes_before_call_when_within_skew() -> None:
    clock, rec = Clock(), Recorder()
    fake, tokens = authed_fake(clock)
    client = make(fake, tokens, clock, rec)

    run(lambda: collect(client.enumerate(Scope())))
    assert fake.calls["refresh"] == 0

    assert tokens.expires_at is not None
    clock.now = tokens.expires_at - SKEW
    run(lambda: collect(client.enumerate(Scope())))
    assert fake.calls["refresh"] == 1
    assert client.tokens is not tokens
    assert rec.saved == [client.tokens]


def test_refreshes_once_on_auth_expired_without_expiry() -> None:
    clock, rec = Clock(), Recorder()
    fake, _ = authed_fake(clock)
    fake.tokens = TokenSet("a", "r", T0 - timedelta(seconds=1))  # provider sees it as expired
    client = make(fake, TokenSet("a", "r"), clock, rec)  # client does not know the expiry
    item = fake.add_item("a.txt", b"hello")

    assert run(lambda: collect(client.read(item, 2))) == [b"he", b"ll", b"o"]
    assert fake.calls["refresh"] == 1


def test_concurrent_calls_refresh_once() -> None:
    clock, rec = Clock(), Recorder()
    fake, tokens = authed_fake(clock)
    assert tokens.expires_at is not None
    clock.now = tokens.expires_at
    client = make(fake, tokens, clock, rec)

    async def many() -> None:
        await asyncio.gather(*(collect(client.enumerate(Scope())) for _ in range(5)))

    run(many)
    assert fake.calls["refresh"] == 1


# ----- retries (Req 1.5) -----


def test_rate_limit_retries_with_retry_after_and_emits_events() -> None:
    clock, rec = Clock(), Recorder()
    fake, tokens = authed_fake(clock)
    fake.faults.rate_limit("write", times=1, retry_after=7.0)
    fake.faults.rate_limit("write", times=1)
    client = make(fake, tokens, clock, rec, RetryPolicy(base_delay=1.0, max_delay=30.0))

    async def data() -> AsyncIterator[bytes]:
        yield b"abc"

    result = run(lambda: client.write(fake.root, source_meta(), data, WriteOptions()))
    assert result.action == "created"
    assert fake.content(result.ref.dest_id) == b"abc"
    assert rec.sleeps == [7.0, 2.0]  # Retry-After, then backoff ceiling for retry 2
    assert [(e.operation, e.attempt, e.retry_after, e.delay) for e in rec.events] == [
        ("write", 1, 7.0, 7.0),
        ("write", 2, None, 2.0),
    ]
    assert all(
        e.tenant_id == REF.tenant_id and e.connector_id == REF.connector_id for e in rec.events
    )


def source_meta() -> ItemMeta:
    return FakeStorage().add_item("new.txt", b"abc")


def test_gives_up_after_max_retries() -> None:
    clock, rec = Clock(), Recorder()
    fake, tokens = authed_fake(clock)
    fake.faults.rate_limit("enumerate", times=10)
    client = make(fake, tokens, clock, rec, RetryPolicy(max_retries=2))

    with pytest.raises(RateLimitedError):
        run(lambda: collect(client.enumerate(Scope())))
    assert fake.calls["enumerate"] == 3
    assert len(rec.sleeps) == 2
    assert [e.delay is None for e in rec.events] == [False, False, True]


def test_transient_retried_without_rate_limit_event_and_non_retryable_raised() -> None:
    clock, rec = Clock(), Recorder()
    fake, tokens = authed_fake(clock)
    item = fake.add_item("a.txt", b"x")
    fake.faults.transient("delete", times=1)
    client = make(fake, tokens, clock, rec)

    ref = fake.ref(item.source_id)
    run(lambda: client.delete(ref))
    assert fake.calls["delete"] == 2 and rec.events == [] and len(rec.sleeps) == 1

    with pytest.raises(ConnectorError) as info:
        run(lambda: client.delete(ref))  # already gone: NOT_FOUND is not retryable
    assert info.value.code == "NOT_FOUND" and fake.calls["delete"] == 3


def test_stream_failure_after_first_element_is_not_retried() -> None:
    clock, rec = Clock(), Recorder()
    fake, tokens = authed_fake(clock)
    item = fake.add_item("a.txt", b"abcdef")
    fake.faults.fail("read", TransientConnectorError, after=1)
    client = make(fake, tokens, clock, rec)

    got: list[bytes] = []

    async def consume() -> None:
        async for chunk in client.read(item, 2):
            got.append(chunk)

    with pytest.raises(TransientConnectorError):
        run(consume)
    assert got == [b"ab"] and fake.calls["read"] == 1


# ----- refresh failure (Req 1.6) -----


def test_refresh_failure_pauses_jobs_notifies_once_and_stays_failed() -> None:
    clock, rec = Clock(), Recorder()
    fake, tokens = authed_fake(clock)
    assert tokens.expires_at is not None
    clock.now = tokens.expires_at
    fake.faults.fail("refresh", AuthRefreshError)
    client = make(fake, tokens, clock, rec)

    with pytest.raises(AuthRefreshError):
        run(lambda: collect(client.enumerate(Scope())))
    with pytest.raises(AuthRefreshError):
        run(lambda: collect(client.enumerate(Scope())))

    assert client.auth_failed
    assert fake.calls["enumerate"] == 0 and fake.calls["refresh"] == 1
    assert rec.paused == [(REF.tenant_id, REF.connector_id, "AUTH_REFRESH_FAILED")]
    assert len(rec.notices) == 1
    notice = rec.notices[0]
    assert notice.paused_job_ids == (uuid.UUID(int=10), uuid.UUID(int=11))
    assert (notice.tenant_id, notice.connector_id, notice.at) == (
        REF.tenant_id,
        REF.connector_id,
        clock.now,
    )

    client.reset_tokens(run(lambda: fake.refresh(TokenSet("x", "r"))))
    assert run(lambda: collect(client.enumerate(Scope()))) == []


def test_refresh_retryable_errors_exhausted_count_as_refresh_failure() -> None:
    clock, rec = Clock(), Recorder()
    fake, tokens = authed_fake(clock)
    assert tokens.expires_at is not None
    clock.now = tokens.expires_at
    fake.faults.transient("refresh", times=5)
    client = make(fake, tokens, clock, rec, RetryPolicy(max_retries=1))

    with pytest.raises(AuthRefreshError) as info:
        run(lambda: collect(client.enumerate(Scope())))
    assert isinstance(info.value.__cause__, TransientConnectorError)
    assert fake.calls["refresh"] == 2 and len(rec.notices) == 1
