"""ConnectorClient: token refresh, retries, and auth-failure handling around a Connector.

The Migration_Engine calls providers through :class:`ConnectorClient`, never through a
:class:`~ocm.connectors.interface.Connector` directly. Before each provider call the client
refreshes the access token when ``expires_at - skew <= now`` (Req 1.4). Retryable errors
(:class:`RateLimitedError`, :class:`TransientConnectorError`) are retried after the
provider's Retry-After delay when one is given, otherwise after an exponential backoff with
jitter capped at ``RetryPolicy.max_delay`` (Req 1.5). Every rate-limit response is reported to
a :class:`RateLimitSink` (the Throughput_Controller, task 17.3). When a refresh fails, the
client pauses the affected Migration_Jobs through a :class:`JobPauser` and notifies the
Administrator through a :class:`Notifier` (Req 1.6).

The refresh decision (:func:`needs_refresh`) and the retry-delay choice (:func:`retry_delay`)
are pure functions; the clock, random source and sleep function are injected so tests run
without real time or randomness.
"""

from __future__ import annotations

import asyncio
import math
import random
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Protocol

import structlog

from .interface import (
    AuthExpiredError,
    AuthRefreshError,
    Capability,
    Change,
    Connector,
    ConnectorError,
    DestRef,
    DirectoryEntry,
    ItemMeta,
    Permission,
    PermissionResult,
    ProviderLimits,
    RateLimitedError,
    Scope,
    TokenSet,
    VersionMeta,
    WriteOptions,
    WriteResult,
)

_log = structlog.get_logger(__name__)

Clock = Callable[[], datetime]
"""Returns the current time as a timezone-aware datetime."""

Uniform = Callable[[float, float], float]
"""Returns a float in ``[a, b]``, with the signature of :meth:`random.Random.uniform`."""

Sleep = Callable[[float], Awaitable[None]]
"""Waits the given number of seconds, with the signature of :func:`asyncio.sleep`."""

DEFAULT_REFRESH_SKEW = timedelta(seconds=60)


def _utcnow() -> datetime:
    return datetime.now(UTC)


# ----- pure decision functions --------------------------------------------------------------


def needs_refresh(tokens: TokenSet, now: datetime, skew: timedelta) -> bool:
    """True when the access token must be refreshed before the next provider call (Req 1.4).

    The rule is ``expires_at - skew <= now``. A token without ``expires_at`` never needs a
    proactive refresh; if the provider rejects it, the client refreshes on ``AuthExpiredError``.
    """
    if tokens.expires_at is None:
        return False
    return tokens.expires_at - skew <= now


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Retry limits for retryable connector errors.

    ``max_retries`` is the number of retries after the first attempt. The backoff ceiling for
    retry ``n`` (1-based) is ``min(max_delay, base_delay * multiplier ** (n - 1))``, and the
    jittered delay lies in ``[ceiling / 2, ceiling]`` (equal jitter).
    """

    max_retries: int = 5
    base_delay: float = 1.0
    max_delay: float = 60.0
    multiplier: float = 2.0

    def __post_init__(self) -> None:
        if self.max_retries < 0:
            raise ValueError("max_retries must be >= 0")
        if not (math.isfinite(self.base_delay) and self.base_delay > 0):
            raise ValueError("base_delay must be a positive finite number")
        if not (math.isfinite(self.max_delay) and self.max_delay >= self.base_delay):
            raise ValueError("max_delay must be finite and >= base_delay")
        if not (math.isfinite(self.multiplier) and self.multiplier >= 1):
            raise ValueError("multiplier must be finite and >= 1")


def backoff_bounds(attempt: int, policy: RetryPolicy) -> tuple[float, float]:
    """Inclusive ``(low, high)`` bounds of the backoff delay for retry ``attempt`` (1-based)."""
    if attempt < 1:
        raise ValueError("attempt must be >= 1")
    try:
        ceiling = min(policy.max_delay, policy.base_delay * policy.multiplier ** (attempt - 1))
    except OverflowError:
        ceiling = policy.max_delay
    return ceiling / 2, ceiling


def valid_retry_after(retry_after: float | None) -> bool:
    """True when a provider-specified delay is usable: present, finite and non-negative."""
    return retry_after is not None and math.isfinite(retry_after) and retry_after >= 0


def retry_delay(
    retry_after: float | None,
    attempt: int,
    policy: RetryPolicy,
    uniform: Uniform,
) -> float:
    """Seconds to wait before retry ``attempt`` (1-based) (Req 1.5).

    Returns ``retry_after`` exactly when the provider gave a usable delay (see
    :func:`valid_retry_after`); otherwise a jittered exponential backoff within
    :func:`backoff_bounds`. ``uniform`` supplies the jitter.
    """
    if retry_after is not None and valid_retry_after(retry_after):
        return float(retry_after)
    low, high = backoff_bounds(attempt, policy)
    return min(high, max(low, uniform(low, high)))


# ----- pluggable hooks ------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ConnectorRef:
    """Identifies the configured Connector a client serves."""

    tenant_id: uuid.UUID
    connector_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class RateLimitEvent:
    """One rate-limit response from a provider, reported to the Throughput_Controller."""

    tenant_id: uuid.UUID
    connector_id: uuid.UUID
    operation: str
    attempt: int  # 1 for the first call, 2 for the first retry, ...
    retry_after: float | None  # provider-specified delay, if any
    delay: float | None  # seconds the client will wait; None when it gives up
    at: datetime


@dataclass(frozen=True, slots=True)
class AuthFailureNotice:
    """Sent to the Administrator when a token refresh fails (Req 1.6)."""

    tenant_id: uuid.UUID
    connector_id: uuid.UUID
    error_code: str
    message: str
    paused_job_ids: tuple[uuid.UUID, ...]
    at: datetime


class RateLimitSink(Protocol):
    async def rate_limited(self, event: RateLimitEvent) -> None: ...


class RequestSink(Protocol):
    """Counts provider requests, so the Throughput_Controller can compute rate-limit ratios."""

    def requested(self, ref: ConnectorRef, operation: str) -> None: ...


class JobPauser(Protocol):
    async def pause_jobs_for_connector(
        self, tenant_id: uuid.UUID, connector_id: uuid.UUID, reason: str
    ) -> Sequence[uuid.UUID]:
        """Pause running Migration_Jobs that use the Connector; return the paused job ids."""
        ...


class Notifier(Protocol):
    async def notify_auth_failure(self, notice: AuthFailureNotice) -> None: ...


class TokenSaver(Protocol):
    async def save_tokens(
        self, tenant_id: uuid.UUID, connector_id: uuid.UUID, tokens: TokenSet
    ) -> None:
        """Persist refreshed tokens, for example sealed into the Credential_Store."""
        ...


class NullRateLimitSink:
    async def rate_limited(self, event: RateLimitEvent) -> None:
        return None


class NullJobPauser:
    async def pause_jobs_for_connector(
        self, tenant_id: uuid.UUID, connector_id: uuid.UUID, reason: str
    ) -> Sequence[uuid.UUID]:
        return ()


class NullNotifier:
    async def notify_auth_failure(self, notice: AuthFailureNotice) -> None:
        return None


class NullTokenSaver:
    async def save_tokens(
        self, tenant_id: uuid.UUID, connector_id: uuid.UUID, tokens: TokenSet
    ) -> None:
        return None


# ----- client ---------------------------------------------------------------------------


class ConnectorClient:
    """Wraps one Connector instance and its current TokenSet.

    ``call`` and ``stream`` take factories so a retry starts a fresh provider call. A stream
    is retried only when it fails before yielding its first element; a failure after that
    propagates, because a partial stream cannot be resumed generically (the engine re-queues
    the item, Req 2.12).

    After a refresh failure the client stays failed: later calls raise
    :class:`AuthRefreshError` without contacting the provider, and jobs are paused and the
    Administrator notified only once. Call :meth:`reset_tokens` after re-authorization.
    """

    def __init__(
        self,
        connector: Connector,
        tokens: TokenSet,
        ref: ConnectorRef,
        *,
        policy: RetryPolicy | None = None,
        refresh_skew: timedelta = DEFAULT_REFRESH_SKEW,
        clock: Clock = _utcnow,
        uniform: Uniform | None = None,
        sleep: Sleep = asyncio.sleep,
        rate_limit_sink: RateLimitSink | None = None,
        job_pauser: JobPauser | None = None,
        notifier: Notifier | None = None,
        token_saver: TokenSaver | None = None,
        request_sink: RequestSink | None = None,
    ) -> None:
        if refresh_skew < timedelta(0):
            raise ValueError("refresh_skew must be >= 0")
        self.connector = connector
        self.ref = ref
        self.policy = policy or RetryPolicy()
        self.refresh_skew = refresh_skew
        self._tokens = tokens
        self._clock = clock
        self._uniform = uniform or random.SystemRandom().uniform
        self._sleep = sleep
        self._rate_limit_sink = rate_limit_sink or NullRateLimitSink()
        self._job_pauser = job_pauser or NullJobPauser()
        self._notifier = notifier or NullNotifier()
        self._token_saver = token_saver or NullTokenSaver()
        self._request_sink = request_sink
        self._refresh_lock = asyncio.Lock()
        self._refresh_error: AuthRefreshError | None = None

    @property
    def tokens(self) -> TokenSet:
        return self._tokens

    @property
    def auth_failed(self) -> bool:
        return self._refresh_error is not None

    def reset_tokens(self, tokens: TokenSet) -> None:
        """Install new tokens (after re-authorization) and clear a previous refresh failure."""
        self._tokens = tokens
        self._refresh_error = None

    # ----- generic wrappers -----

    async def call[T](self, operation: str, factory: Callable[[], Awaitable[T]]) -> T:
        """Run ``factory()`` with token refresh and retries; ``factory`` is called per attempt."""
        attempt = 1
        auth_retried = False
        while True:
            await self.ensure_fresh_token()
            self._count(operation)
            try:
                return await factory()
            except AuthExpiredError:
                if auth_retried:
                    raise
                auth_retried = True
                await self._refresh(force=True)
            except ConnectorError as exc:
                if not exc.retryable:
                    raise
                await self._before_retry(operation, exc, attempt)
                attempt += 1

    async def stream[T](
        self, operation: str, factory: Callable[[], AsyncIterator[T]]
    ) -> AsyncIterator[T]:
        """Yield from ``factory()``, retrying only failures before the first element."""
        attempt = 1
        auth_retried = False
        while True:
            await self.ensure_fresh_token()
            self._count(operation)
            iterator = factory()
            try:
                first = await anext(iterator)
            except StopAsyncIteration:
                return
            except AuthExpiredError:
                await _aclose(iterator)
                if auth_retried:
                    raise
                auth_retried = True
                await self._refresh(force=True)
                continue
            except ConnectorError as exc:
                await _aclose(iterator)
                if not exc.retryable:
                    raise
                await self._before_retry(operation, exc, attempt)
                attempt += 1
                continue
            try:
                yield first
                async for element in iterator:
                    yield element
            finally:
                await _aclose(iterator)
            return

    # ----- Connector operations -----

    def supports(self, capability: Capability) -> bool:
        return self.connector.supports(capability)

    def limits(self) -> ProviderLimits:
        return self.connector.limits()

    def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        return self.stream("enumerate", lambda: self.connector.enumerate(scope))

    def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        return self.stream("read", lambda: self.connector.read(item, chunk_size))

    def changes(self, cursor: str | None) -> AsyncIterator[Change]:
        return self.stream("changes", lambda: self.connector.changes(cursor))

    async def list_versions(self, item: ItemMeta) -> list[VersionMeta]:
        return await self.call("list_versions", lambda: self.connector.list_versions(item))

    def read_version(
        self, item: ItemMeta, version_id: str, chunk_size: int
    ) -> AsyncIterator[bytes]:
        return self.stream(
            "read_version", lambda: self.connector.read_version(item, version_id, chunk_size)
        )

    def export(self, item: ItemMeta, mime_type: str, chunk_size: int) -> AsyncIterator[bytes]:
        return self.stream("export", lambda: self.connector.export(item, mime_type, chunk_size))

    async def write(
        self,
        parent: DestRef,
        meta: ItemMeta,
        data: Callable[[], AsyncIterator[bytes]],
        opts: WriteOptions,
    ) -> WriteResult:
        """Write an item. ``data`` returns a fresh Content stream for each attempt."""
        return await self.call("write", lambda: self.connector.write(parent, meta, data(), opts))

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        return await self.call("read_permissions", lambda: self.connector.read_permissions(item))

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        return await self.call(
            "write_permissions", lambda: self.connector.write_permissions(ref, perms, notify)
        )

    async def delete(self, ref: DestRef) -> None:
        await self.call("delete", lambda: self.connector.delete(ref))

    async def remove_permissions(self, ref: DestRef, permission_ids: list[str]) -> None:
        await self.call(
            "remove_permissions", lambda: self.connector.remove_permissions(ref, permission_ids)
        )

    async def restore_version(self, ref: DestRef, version_id: str) -> None:
        await self.call("restore_version", lambda: self.connector.restore_version(ref, version_id))

    def list_users(self) -> AsyncIterator[DirectoryEntry]:
        return self.stream("list_users", self.connector.list_users)

    def list_groups(self) -> AsyncIterator[DirectoryEntry]:
        return self.stream("list_groups", self.connector.list_groups)

    # ----- token refresh -----

    async def ensure_fresh_token(self) -> None:
        """Refresh the token now if :func:`needs_refresh` says so; raise if auth has failed."""
        self._raise_if_auth_failed()
        if needs_refresh(self._tokens, self._clock(), self.refresh_skew):
            await self._refresh(force=False)

    async def _refresh(self, *, force: bool) -> None:
        stale = self._tokens
        async with self._refresh_lock:
            self._raise_if_auth_failed()
            # Another task refreshed while this one waited for the lock.
            if self._tokens is not stale:
                return
            if not force and not needs_refresh(self._tokens, self._clock(), self.refresh_skew):
                return
            try:
                new_tokens = await self._refresh_with_retries(stale)
            except ConnectorError as exc:
                if isinstance(exc, AuthRefreshError):
                    await self._handle_refresh_failure(exc)
                    raise
                error = AuthRefreshError(f"token refresh failed: {exc.code}")
                await self._handle_refresh_failure(error)
                raise error from exc
            self._tokens = new_tokens
        try:
            await self._token_saver.save_tokens(
                self.ref.tenant_id, self.ref.connector_id, new_tokens
            )
        except Exception:
            _log.exception("token_save_failed", **self._log_ids())

    def _raise_if_auth_failed(self) -> None:
        if self._refresh_error is not None:
            # A new instance each time, so tracebacks do not accumulate on the stored error.
            raise AuthRefreshError(str(self._refresh_error)) from self._refresh_error

    async def _refresh_with_retries(self, tokens: TokenSet) -> TokenSet:
        attempt = 1
        while True:
            try:
                return await self.connector.refresh(tokens)
            except ConnectorError as exc:
                if not exc.retryable:
                    raise
                await self._before_retry("refresh", exc, attempt)
                attempt += 1

    async def _handle_refresh_failure(self, error: AuthRefreshError) -> None:
        """Record the failure, pause the Connector's jobs, and notify (Req 1.6)."""
        self._refresh_error = error
        tenant_id, connector_id = self.ref.tenant_id, self.ref.connector_id
        _log.warning("token_refresh_failed", error_code=error.code, **self._log_ids())
        paused: tuple[uuid.UUID, ...] = ()
        try:
            paused = tuple(
                await self._job_pauser.pause_jobs_for_connector(tenant_id, connector_id, error.code)
            )
        except Exception:
            _log.exception("pause_jobs_failed", **self._log_ids())
        notice = AuthFailureNotice(
            tenant_id=tenant_id,
            connector_id=connector_id,
            error_code=error.code,
            message=str(error),
            paused_job_ids=paused,
            at=self._clock(),
        )
        try:
            await self._notifier.notify_auth_failure(notice)
        except Exception:
            _log.exception("auth_failure_notify_failed", **self._log_ids())

    # ----- retries -----

    async def _before_retry(self, operation: str, exc: ConnectorError, attempt: int) -> None:
        """Report a rate limit, then sleep before retry ``attempt``; re-raise when exhausted."""
        give_up = attempt > self.policy.max_retries
        retry_after = exc.retry_after if isinstance(exc, RateLimitedError) else None
        delay = None if give_up else retry_delay(retry_after, attempt, self.policy, self._uniform)
        if isinstance(exc, RateLimitedError):
            event = RateLimitEvent(
                tenant_id=self.ref.tenant_id,
                connector_id=self.ref.connector_id,
                operation=operation,
                attempt=attempt,
                retry_after=retry_after,
                delay=delay,
                at=self._clock(),
            )
            try:
                await self._rate_limit_sink.rate_limited(event)
            except Exception:
                _log.exception("rate_limit_event_failed", operation=operation, **self._log_ids())
        if delay is None:
            raise exc
        _log.info(
            "connector_retry",
            operation=operation,
            error_code=exc.code,
            attempt=attempt,
            delay=delay,
            **self._log_ids(),
        )
        await self._sleep(delay)

    def _count(self, operation: str) -> None:
        if self._request_sink is None:
            return
        try:
            self._request_sink.requested(self.ref, operation)
        except Exception:  # metrics must never fail a provider call
            _log.exception("request_count_failed", operation=operation, **self._log_ids())

    def _log_ids(self) -> dict[str, str]:
        return {"tenant_id": str(self.ref.tenant_id), "connector_id": str(self.ref.connector_id)}


async def _aclose(iterator: AsyncIterator[object]) -> None:
    aclose = getattr(iterator, "aclose", None)
    if aclose is not None:
        await aclose()
