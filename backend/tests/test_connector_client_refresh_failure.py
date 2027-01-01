"""Unit tests for ConnectorClient refresh-failure handling (Req 1.6).

When a token refresh fails, the client pauses the Connector's Migration_Jobs, sends the
Administrator one AuthFailureNotice listing the paused job ids, and stays failed until
``reset_tokens`` is called.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta

import pytest

from ocm.connectors import (
    AuthRefreshError,
    ConnectorError,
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
)
from ocm.connectors.fakes import FakeStorage

T0 = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
REF = ConnectorRef(uuid.UUID(int=1), uuid.UUID(int=2))
SKEW = timedelta(seconds=60)
JOB_IDS = (uuid.UUID(int=10), uuid.UUID(int=11), uuid.UUID(int=12))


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


class Hooks:
    """Records every hook call; ``pause_error``/``notify_error`` make a hook raise."""

    def __init__(
        self,
        *,
        pause_error: Exception | None = None,
        notify_error: Exception | None = None,
    ) -> None:
        self.pause_error = pause_error
        self.notify_error = notify_error
        self.sleeps: list[float] = []
        self.events: list[RateLimitEvent] = []
        self.paused: list[tuple[uuid.UUID, uuid.UUID, str]] = []
        self.notices: list[AuthFailureNotice] = []
        self.notify_attempts = 0
        self.saved: list[TokenSet] = []

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)

    async def rate_limited(self, event: RateLimitEvent) -> None:
        self.events.append(event)

    async def pause_jobs_for_connector(
        self, tenant_id: uuid.UUID, connector_id: uuid.UUID, reason: str
    ) -> Sequence[uuid.UUID]:
        self.paused.append((tenant_id, connector_id, reason))
        if self.pause_error is not None:
            raise self.pause_error
        return list(JOB_IDS)

    async def notify_auth_failure(self, notice: AuthFailureNotice) -> None:
        self.notify_attempts += 1
        if self.notify_error is not None:
            raise self.notify_error
        self.notices.append(notice)

    async def save_tokens(
        self, tenant_id: uuid.UUID, connector_id: uuid.UUID, tokens: TokenSet
    ) -> None:
        self.saved.append(tokens)


def setup(
    hooks: Hooks | None = None, policy: RetryPolicy | None = None
) -> tuple[FakeStorage, ConnectorClient, Clock, Hooks, TokenSet]:
    """A client whose token is due for refresh (clock at the token's expiry)."""
    clock = Clock()
    hooks = hooks or Hooks()
    fake = FakeStorage(clock=clock, require_auth=True)
    tokens = run(lambda: fake.refresh(TokenSet("x", "r")))
    fake.calls.clear()
    assert tokens.expires_at is not None
    clock.now = tokens.expires_at
    client = ConnectorClient(
        fake,
        tokens,
        REF,
        policy=policy,
        refresh_skew=SKEW,
        clock=clock,
        uniform=lambda a, b: b,
        sleep=hooks.sleep,
        rate_limit_sink=hooks,
        job_pauser=hooks,
        notifier=hooks,
        token_saver=hooks,
    )
    return fake, client, clock, hooks, tokens


def enumerate_all(client: ConnectorClient) -> object:
    return run(lambda: collect(client.enumerate(Scope())))


def assert_single_failure(hooks: Hooks, clock: Clock) -> AuthFailureNotice:
    assert hooks.paused == [(REF.tenant_id, REF.connector_id, "AUTH_REFRESH_FAILED")]
    assert len(hooks.notices) == 1
    notice = hooks.notices[0]
    assert notice.tenant_id == REF.tenant_id
    assert notice.connector_id == REF.connector_id
    assert notice.error_code == "AUTH_REFRESH_FAILED"
    assert notice.paused_job_ids == JOB_IDS
    assert isinstance(notice.paused_job_ids, tuple)
    assert notice.at == clock.now
    return notice


def assert_no_token_values(notice: AuthFailureNotice, tokens: TokenSet) -> None:
    text = f"{notice!r} {notice.message}"
    assert tokens.access_token not in text
    assert tokens.refresh_token is not None and tokens.refresh_token not in text


# ----- failure causes -----


def test_auth_refresh_error_from_provider_pauses_and_notifies() -> None:
    fake, client, clock, hooks, tokens = setup()
    fake.faults.fail("refresh", lambda: AuthRefreshError("invalid_grant"))

    with pytest.raises(AuthRefreshError) as info:
        enumerate_all(client)

    assert str(info.value) == "invalid_grant"
    assert client.auth_failed
    assert fake.calls["refresh"] == 1 and fake.calls["enumerate"] == 0
    notice = assert_single_failure(hooks, clock)
    assert notice.message == "invalid_grant"
    assert_no_token_values(notice, tokens)
    assert hooks.saved == []
    assert client.tokens is tokens


def test_non_auth_connector_error_during_refresh_becomes_auth_refresh_failure() -> None:
    fake, client, clock, hooks, tokens = setup()
    fake.faults.fail("refresh", lambda: ConnectorError("provider down", code="PROVIDER_DOWN"))

    with pytest.raises(AuthRefreshError) as info:
        enumerate_all(client)

    cause = info.value.__cause__
    assert isinstance(cause, ConnectorError) and cause.code == "PROVIDER_DOWN"
    assert fake.calls["refresh"] == 1  # not retryable
    assert hooks.sleeps == []
    notice = assert_single_failure(hooks, clock)
    assert notice.message == "token refresh failed: PROVIDER_DOWN"
    assert_no_token_values(notice, tokens)


def test_rate_limit_retries_exhausted_during_refresh() -> None:
    fake, client, clock, hooks, tokens = setup(policy=RetryPolicy(max_retries=2))
    fake.faults.rate_limit("refresh", times=10)

    with pytest.raises(AuthRefreshError) as info:
        enumerate_all(client)

    assert isinstance(info.value.__cause__, RateLimitedError)
    assert fake.calls["refresh"] == 3
    assert len(hooks.sleeps) == 2
    assert [(e.operation, e.attempt, e.delay is None) for e in hooks.events] == [
        ("refresh", 1, False),
        ("refresh", 2, False),
        ("refresh", 3, True),
    ]
    notice = assert_single_failure(hooks, clock)
    assert notice.message == "token refresh failed: RATE_LIMITED"
    assert_no_token_values(notice, tokens)


def test_transient_error_recovered_within_retries_is_not_a_failure() -> None:
    fake, client, _, hooks, tokens = setup(policy=RetryPolicy(max_retries=2))
    fake.faults.transient("refresh", times=2)

    assert enumerate_all(client) == []
    assert not client.auth_failed
    assert fake.calls["refresh"] == 3
    assert hooks.paused == [] and hooks.notify_attempts == 0
    assert hooks.saved == [client.tokens] and client.tokens is not tokens


def test_failed_refresh_after_auth_expired_response_pauses_and_notifies() -> None:
    fake, client, clock, hooks, _ = setup()
    # The client holds a token without expiry, so only the provider's AUTH_EXPIRED
    # response triggers the refresh.
    unknown_expiry = TokenSet("secret-access-0", "secret-refresh-0")
    client.reset_tokens(unknown_expiry)
    fake.tokens = TokenSet("secret-access-0", "secret-refresh-0", T0 - timedelta(seconds=1))
    item = fake.add_item("a.txt", b"hello")
    fake.faults.fail("refresh", AuthRefreshError)

    with pytest.raises(AuthRefreshError):
        run(lambda: collect(client.read(item, 2)))

    assert fake.calls["read"] == 1 and fake.calls["refresh"] == 1
    assert_no_token_values(assert_single_failure(hooks, clock), unknown_expiry)


# ----- hook failures do not block each other -----


def test_pauser_exception_does_not_block_notification() -> None:
    fake, client, clock, hooks, _ = setup(Hooks(pause_error=RuntimeError("db down")))
    fake.faults.fail("refresh", AuthRefreshError)

    with pytest.raises(AuthRefreshError):
        enumerate_all(client)

    assert len(hooks.paused) == 1
    assert len(hooks.notices) == 1
    notice = hooks.notices[0]
    assert notice.paused_job_ids == ()
    assert notice.error_code == "AUTH_REFRESH_FAILED" and notice.at == clock.now
    assert client.auth_failed


def test_notifier_exception_does_not_undo_pause_or_mask_error() -> None:
    fake, client, _, hooks, _ = setup(Hooks(notify_error=RuntimeError("smtp down")))
    fake.faults.fail("refresh", AuthRefreshError)

    with pytest.raises(AuthRefreshError):
        enumerate_all(client)

    assert hooks.paused == [(REF.tenant_id, REF.connector_id, "AUTH_REFRESH_FAILED")]
    assert hooks.notify_attempts == 1
    assert client.auth_failed


def test_both_hooks_failing_still_raises_auth_refresh_error() -> None:
    hooks = Hooks(pause_error=RuntimeError("db down"), notify_error=RuntimeError("smtp down"))
    fake, client, _, hooks, _ = setup(hooks)
    fake.faults.fail("refresh", AuthRefreshError)

    with pytest.raises(AuthRefreshError):
        enumerate_all(client)

    assert len(hooks.paused) == 1 and hooks.notify_attempts == 1
    assert client.auth_failed

    # Still only one attempt each after later calls.
    with pytest.raises(AuthRefreshError):
        enumerate_all(client)
    assert len(hooks.paused) == 1 and hooks.notify_attempts == 1


# ----- stays failed, no repeats -----


def test_later_calls_fail_fast_without_repeat_pause_or_notify() -> None:
    fake, client, clock, hooks, _ = setup()
    item = fake.add_item("a.txt", b"hello")
    fake.faults.fail("refresh", AuthRefreshError)

    with pytest.raises(AuthRefreshError):
        enumerate_all(client)
    calls_after_failure = dict(fake.calls)
    failed_at = Clock(clock.now)

    async def data() -> AsyncIterator[bytes]:
        yield b"abc"

    attempts: list[Callable[[], Awaitable[object]]] = [
        lambda: collect(client.enumerate(Scope())),
        lambda: collect(client.read(item, 2)),
        lambda: collect(client.changes(None)),
        lambda: client.write(fake.root, item, data, WriteOptions()),
        lambda: client.delete(fake.ref(item.source_id)),
        lambda: client.read_permissions(item),
        client.ensure_fresh_token,
    ]
    clock.now += timedelta(hours=2)  # time passing does not clear the failure
    for attempt in attempts:
        with pytest.raises(AuthRefreshError) as info:
            run(attempt)
        assert isinstance(info.value.__cause__, AuthRefreshError)

    assert dict(fake.calls) == calls_after_failure  # provider never contacted
    assert_single_failure(hooks, failed_at)
    assert client.auth_failed


def test_concurrent_calls_pause_and_notify_once() -> None:
    fake, client, clock, hooks, _ = setup()
    fake.faults.fail("refresh", AuthRefreshError, times=10)

    async def many() -> Sequence[object]:
        return await asyncio.gather(
            *(collect(client.enumerate(Scope())) for _ in range(5)), return_exceptions=True
        )

    results = run(many)

    assert all(isinstance(r, AuthRefreshError) for r in results)
    assert fake.calls["refresh"] == 1 and fake.calls["enumerate"] == 0
    assert_single_failure(hooks, clock)


# ----- recovery -----


def test_reset_tokens_recovers_and_a_new_failure_notifies_again() -> None:
    fake, client, clock, hooks, _ = setup()
    fake.faults.fail("refresh", AuthRefreshError)

    with pytest.raises(AuthRefreshError):
        enumerate_all(client)
    assert client.auth_failed

    new_tokens = run(lambda: fake.refresh(TokenSet("x", "r")))  # re-authorization
    client.reset_tokens(new_tokens)

    assert not client.auth_failed
    assert client.tokens is new_tokens
    assert enumerate_all(client) == []
    assert len(hooks.paused) == 1 and len(hooks.notices) == 1

    # A later, separate refresh failure is reported again.
    assert new_tokens.expires_at is not None
    clock.now = new_tokens.expires_at
    fake.faults.transient("refresh", times=10)
    with pytest.raises(AuthRefreshError) as info:
        enumerate_all(client)
    assert isinstance(info.value.__cause__, TransientConnectorError)
    assert len(hooks.paused) == 2 and len(hooks.notices) == 2
    assert hooks.notices[1].at == clock.now
    assert_no_token_values(hooks.notices[1], new_tokens)
