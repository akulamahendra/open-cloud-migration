"""Per-job dispatch state kept in Redis: concurrency slots, limit override, control flag.

- **Slots** (Req 2.14). A job's in-flight items hold one slot each; the dispatcher takes a
  slot before it commits a claim and refuses the claim when the job is at its limit. A slot
  is a member ``"<item_id>:<attempt>"`` of a per-job sorted set scored by the time it was
  taken, so releasing is idempotent and only ever frees that exact claim. Slots leaked by a
  crash between a commit and its release are reclaimed by
  :func:`ocm.engine.dispatch.reconcile_slots`.
- **Account budget** (Req 10.4). A claim also takes one slot in the budget of each provider
  account (ConnectorInstance) the job uses, shared by every job on that account. The member
  is ``"<job_id>:<token>"`` in a per-account sorted set, and releasing a job slot frees its
  account slots too.
- **Limit override.** The Throughput_Controller (Phase 5) writes the job's current limit
  here; without one the job's configured ``concurrency_max`` applies.
- **Flag** (Req 9.4). ``paused`` or ``cancelled``, written by the control commands next to
  the job status in PostgreSQL and read by the dispatcher before every claim.

:class:`RedisControlStore` is the production store; acquiring runs as one Lua script so
concurrent dispatchers cannot overshoot the limit. :class:`InMemoryControlStore` has the
same semantics for tests and single-process use.
"""

from __future__ import annotations

import enum
import threading
import uuid
from collections.abc import Sequence
from typing import Any, Final, Protocol, cast

import redis
import structlog

__all__ = [
    "AccountBudget",
    "ControlStore",
    "InMemoryControlStore",
    "JobFlag",
    "RedisControlStore",
    "parse_slot",
    "slot_token",
]

_log = structlog.get_logger(__name__)


class JobFlag(enum.StrEnum):
    PAUSED = "paused"
    CANCELLED = "cancelled"


AccountBudget = tuple[str, int]
"""``(account id, budget)``: at most ``budget`` in-flight items across all jobs on the account."""


def account_member(job_id: uuid.UUID, token: str) -> str:
    return f"{job_id}:{token}"


def slot_token(item_id: uuid.UUID, attempt: int) -> str:
    return f"{item_id}:{attempt}"


def parse_slot(token: str) -> tuple[uuid.UUID, int] | None:
    item, sep, attempt = token.rpartition(":")
    if not sep:
        return None
    try:
        return uuid.UUID(item), int(attempt)
    except ValueError:
        return None


class ControlStore(Protocol):
    def get_flag(self, job_id: uuid.UUID) -> JobFlag | None: ...

    def set_flag(self, job_id: uuid.UUID, flag: JobFlag | None) -> None: ...

    def get_limit(self, job_id: uuid.UUID) -> int | None: ...

    def set_limit(self, job_id: uuid.UUID, limit: int | None) -> None: ...

    def try_acquire(
        self,
        job_id: uuid.UUID,
        token: str,
        limit: int,
        now: float,
        accounts: Sequence[AccountBudget] = (),
    ) -> bool:
        """Take a slot unless ``limit`` slots are held or an account budget is used up.

        True if ``token`` already holds one. Takes the job slot and every account slot, or
        none of them.
        """
        ...

    def release(self, job_id: uuid.UUID, token: str) -> None:
        """Free the slot held by ``token`` and its account slots; a no-op when it holds none."""
        ...

    def account_holders(self, account: str) -> dict[str, float]:
        """``"<job_id>:<token>"`` members of the account budget with the time each was taken."""
        ...

    def holders(self, job_id: uuid.UUID) -> dict[str, float]:
        """Slot tokens of the job with the time (epoch seconds) each was taken."""
        ...


def _parse_flag(raw: str | None) -> JobFlag | None:
    if raw is None:
        return None
    try:
        return JobFlag(raw)
    except ValueError:
        _log.warning("unknown_job_flag", value=raw)
        return None


class InMemoryControlStore:
    """Thread-safe in-process ControlStore with the Redis store's semantics."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._flags: dict[uuid.UUID, JobFlag] = {}
        self._limits: dict[uuid.UUID, int] = {}
        self._slots: dict[uuid.UUID, dict[str, float]] = {}
        self._accounts: dict[str, dict[str, float]] = {}
        self._job_accounts: dict[uuid.UUID, set[str]] = {}

    def get_flag(self, job_id: uuid.UUID) -> JobFlag | None:
        with self._lock:
            return self._flags.get(job_id)

    def set_flag(self, job_id: uuid.UUID, flag: JobFlag | None) -> None:
        with self._lock:
            if flag is None:
                self._flags.pop(job_id, None)
            else:
                self._flags[job_id] = flag

    def get_limit(self, job_id: uuid.UUID) -> int | None:
        with self._lock:
            return self._limits.get(job_id)

    def set_limit(self, job_id: uuid.UUID, limit: int | None) -> None:
        with self._lock:
            if limit is None:
                self._limits.pop(job_id, None)
            else:
                self._limits[job_id] = limit

    def try_acquire(
        self,
        job_id: uuid.UUID,
        token: str,
        limit: int,
        now: float,
        accounts: Sequence[AccountBudget] = (),
    ) -> bool:
        with self._lock:
            slots = self._slots.setdefault(job_id, {})
            if token in slots:
                return True
            if len(slots) >= limit:
                return False
            member = account_member(job_id, token)
            for account, budget in accounts:
                if len(self._accounts.get(account, {})) >= budget:
                    return False
            slots[token] = now
            for account, _ in accounts:
                self._accounts.setdefault(account, {})[member] = now
                self._job_accounts.setdefault(job_id, set()).add(account)
            return True

    def release(self, job_id: uuid.UUID, token: str) -> None:
        with self._lock:
            self._slots.get(job_id, {}).pop(token, None)
            member = account_member(job_id, token)
            for account in self._job_accounts.get(job_id, ()):
                self._accounts.get(account, {}).pop(member, None)

    def account_holders(self, account: str) -> dict[str, float]:
        with self._lock:
            return dict(self._accounts.get(account, {}))

    def holders(self, job_id: uuid.UUID) -> dict[str, float]:
        with self._lock:
            return dict(self._slots.get(job_id, {}))


# KEYS: job slots, job accounts set, then one sorted set per account.
# ARGV: token, limit, now, account member, then (account id, budget) per account.
_ACQUIRE_LUA: Final = """
if redis.call('ZSCORE', KEYS[1], ARGV[1]) then
  return 1
end
if redis.call('ZCARD', KEYS[1]) >= tonumber(ARGV[2]) then
  return 0
end
local n = #KEYS - 2
for i = 1, n do
  if redis.call('ZCARD', KEYS[i + 2]) >= tonumber(ARGV[4 + 2 * i]) then
    return 0
  end
end
redis.call('ZADD', KEYS[1], ARGV[3], ARGV[1])
for i = 1, n do
  redis.call('ZADD', KEYS[i + 2], ARGV[3], ARGV[4])
  redis.call('SADD', KEYS[2], ARGV[3 + 2 * i])
end
return 1
"""

# KEYS: job slots, job accounts set. ARGV: token, account member, account key prefix.
_RELEASE_LUA: Final = """
redis.call('ZREM', KEYS[1], ARGV[1])
for _, account in ipairs(redis.call('SMEMBERS', KEYS[2])) do
  redis.call('ZREM', ARGV[3] .. account .. ':slots', ARGV[2])
end
return 1
"""


class RedisControlStore:
    """ControlStore on Redis. Keys: ``<prefix>:job:<id>:{flag,limit,slots}``."""

    def __init__(self, client: redis.Redis, prefix: str = "ocm") -> None:
        self._client = client
        self._prefix = prefix
        self._acquire = client.register_script(_ACQUIRE_LUA)
        self._release = client.register_script(_RELEASE_LUA)

    @classmethod
    def from_url(cls, url: str, prefix: str = "ocm") -> RedisControlStore:
        return cls(redis.Redis.from_url(url, socket_timeout=5, socket_connect_timeout=5), prefix)

    def _key(self, job_id: uuid.UUID, name: str) -> str:
        return f"{self._prefix}:job:{job_id}:{name}"

    @staticmethod
    def _text(raw: object) -> str | None:
        if raw is None:
            return None
        return raw.decode() if isinstance(raw, bytes) else str(raw)

    def get_flag(self, job_id: uuid.UUID) -> JobFlag | None:
        return _parse_flag(self._text(self._client.get(self._key(job_id, "flag"))))

    def set_flag(self, job_id: uuid.UUID, flag: JobFlag | None) -> None:
        key = self._key(job_id, "flag")
        if flag is None:
            self._client.delete(key)
        else:
            self._client.set(key, flag.value)

    def get_limit(self, job_id: uuid.UUID) -> int | None:
        raw = self._text(self._client.get(self._key(job_id, "limit")))
        if raw is None:
            return None
        try:
            return int(raw)
        except ValueError:
            _log.warning("invalid_job_limit", job_id=str(job_id))
            return None

    def set_limit(self, job_id: uuid.UUID, limit: int | None) -> None:
        key = self._key(job_id, "limit")
        if limit is None:
            self._client.delete(key)
        else:
            self._client.set(key, str(limit))

    def _account_prefix(self) -> str:
        return f"{self._prefix}:account:"

    def try_acquire(
        self,
        job_id: uuid.UUID,
        token: str,
        limit: int,
        now: float,
        accounts: Sequence[AccountBudget] = (),
    ) -> bool:
        keys = [self._key(job_id, "slots"), self._key(job_id, "accounts")]
        args: list[str | int | float] = [token, limit, now, account_member(job_id, token)]
        for account, budget in accounts:
            keys.append(f"{self._account_prefix()}{account}:slots")
            args += [account, budget]
        return bool(self._acquire(keys=keys, args=args))

    def release(self, job_id: uuid.UUID, token: str) -> None:
        keys = [self._key(job_id, "slots"), self._key(job_id, "accounts")]
        self._release(
            keys=keys, args=[token, account_member(job_id, token), self._account_prefix()]
        )

    def account_holders(self, account: str) -> dict[str, float]:
        rows = cast(
            list[tuple[Any, Any]],
            self._client.zrange(f"{self._account_prefix()}{account}:slots", 0, -1, withscores=True),
        )
        return {str(self._text(member)): float(score) for member, score in rows}

    def holders(self, job_id: uuid.UUID) -> dict[str, float]:
        rows = cast(
            list[tuple[Any, Any]],
            self._client.zrange(self._key(job_id, "slots"), 0, -1, withscores=True),
        )
        return {str(self._text(member)): float(score) for member, score in rows}
