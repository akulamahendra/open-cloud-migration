"""Provider response counters and controller state for the Throughput_Controller.

Every provider request and every rate-limit response is counted per provider account (the
ConnectorInstance id) in one-second buckets, by :class:`ThroughputSink`, which a
:class:`~ocm.connectors.client.ConnectorClient` takes as its ``request_sink`` and
``rate_limit_sink``. The controller reads the counts since its last change and keeps its
state per (job, account).

:class:`RedisThroughputStore` shares counts and state across workers;
:class:`InMemoryThroughputStore` has the same semantics for tests.
"""

from __future__ import annotations

import math
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Protocol, cast

import redis

from ocm.connectors.client import ConnectorRef, RateLimitEvent
from ocm.throughput.controller import Metrics

__all__ = [
    "BUCKET_TTL_SECONDS",
    "InMemoryThroughputStore",
    "RedisThroughputStore",
    "StoredState",
    "ThroughputSink",
    "ThroughputStore",
]

BUCKET_TTL_SECONDS: Final = 300


@dataclass(frozen=True, slots=True)
class StoredState:
    concurrency: int
    quiet_seconds: float
    last_step_at: float  # epoch seconds
    last_change_at: float


class ThroughputStore(Protocol):
    def record_request(self, account: str, at: float) -> None: ...

    def record_rate_limit(self, account: str, at: float) -> None: ...

    def metrics(self, account: str, start: float, end: float) -> Metrics:
        """Counts in the one-second buckets from ``start`` to ``end`` (inclusive)."""
        ...

    def get_state(self, job_id: uuid.UUID, account: str) -> StoredState | None: ...

    def set_state(self, job_id: uuid.UUID, account: str, state: StoredState) -> None: ...


def _buckets(start: float, end: float) -> range:
    return range(math.floor(start), math.floor(end) + 1)


class InMemoryThroughputStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._requests: dict[str, dict[int, int]] = {}
        self._limited: dict[str, dict[int, int]] = {}
        self._states: dict[tuple[uuid.UUID, str], StoredState] = {}

    @staticmethod
    def _add(counts: dict[str, dict[int, int]], account: str, at: float) -> None:
        bucket = counts.setdefault(account, {})
        second = math.floor(at)
        bucket[second] = bucket.get(second, 0) + 1

    def record_request(self, account: str, at: float) -> None:
        with self._lock:
            self._add(self._requests, account, at)

    def record_rate_limit(self, account: str, at: float) -> None:
        with self._lock:
            self._add(self._limited, account, at)

    def metrics(self, account: str, start: float, end: float) -> Metrics:
        with self._lock:
            req, lim = self._requests.get(account, {}), self._limited.get(account, {})
            seconds = _buckets(start, end)
            return Metrics(
                requests=sum(req.get(s, 0) for s in seconds),
                rate_limited=sum(lim.get(s, 0) for s in seconds),
            )

    def get_state(self, job_id: uuid.UUID, account: str) -> StoredState | None:
        with self._lock:
            return self._states.get((job_id, account))

    def set_state(self, job_id: uuid.UUID, account: str, state: StoredState) -> None:
        with self._lock:
            self._states[(job_id, account)] = state


class RedisThroughputStore:
    """Keys: ``<prefix>:tc:<account>:{req,rl}:<second>`` and ``<prefix>:tc:job:<id>:<account>``."""

    def __init__(self, client: redis.Redis, prefix: str = "ocm") -> None:
        self._client = client
        self._prefix = prefix

    @classmethod
    def from_url(cls, url: str, prefix: str = "ocm") -> RedisThroughputStore:
        return cls(redis.Redis.from_url(url, socket_timeout=5, socket_connect_timeout=5), prefix)

    def _count_key(self, account: str, kind: str, second: int) -> str:
        return f"{self._prefix}:tc:{account}:{kind}:{second}"

    def _incr(self, account: str, kind: str, at: float) -> None:
        key = self._count_key(account, kind, math.floor(at))
        pipe = self._client.pipeline()
        pipe.incr(key)
        pipe.expire(key, BUCKET_TTL_SECONDS)
        pipe.execute()

    def record_request(self, account: str, at: float) -> None:
        self._incr(account, "req", at)

    def record_rate_limit(self, account: str, at: float) -> None:
        self._incr(account, "rl", at)

    def _sum(self, account: str, kind: str, start: float, end: float) -> int:
        keys = [self._count_key(account, kind, s) for s in _buckets(start, end)]
        if not keys:
            return 0
        values = cast(list[Any], self._client.mget(keys))
        return sum(int(v) for v in values if v is not None)

    def metrics(self, account: str, start: float, end: float) -> Metrics:
        return Metrics(
            requests=self._sum(account, "req", start, end),
            rate_limited=self._sum(account, "rl", start, end),
        )

    def _state_key(self, job_id: uuid.UUID, account: str) -> str:
        return f"{self._prefix}:tc:job:{job_id}:{account}"

    def get_state(self, job_id: uuid.UUID, account: str) -> StoredState | None:
        raw = cast(dict[Any, Any], self._client.hgetall(self._state_key(job_id, account)))
        if not raw:
            return None
        data = {(k.decode() if isinstance(k, bytes) else str(k)): v for k, v in raw.items()}
        try:
            return StoredState(
                concurrency=int(data["concurrency"]),
                quiet_seconds=float(data["quiet_seconds"]),
                last_step_at=float(data["last_step_at"]),
                last_change_at=float(data["last_change_at"]),
            )
        except (KeyError, ValueError):
            return None

    def set_state(self, job_id: uuid.UUID, account: str, state: StoredState) -> None:
        key = self._state_key(job_id, account)
        self._client.hset(
            key,
            mapping={
                "concurrency": state.concurrency,
                "quiet_seconds": state.quiet_seconds,
                "last_step_at": state.last_step_at,
                "last_change_at": state.last_change_at,
            },
        )
        self._client.expire(key, 7 * 24 * 3600)


class ThroughputSink:
    """ConnectorClient hooks that count requests and rate limits per account."""

    def __init__(self, store: ThroughputStore, clock: Callable[[], float]) -> None:
        self._store = store
        self._clock = clock

    def requested(self, ref: ConnectorRef, operation: str) -> None:
        self._store.record_request(str(ref.connector_id), self._clock())

    async def rate_limited(self, event: RateLimitEvent) -> None:
        self._store.record_rate_limit(str(event.connector_id), event.at.timestamp())
