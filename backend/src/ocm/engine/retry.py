"""Retry decisions for failed Migration_Items (Req 2.12).

``attempt`` on a Migration_Item counts dispatcher claims and fences status updates.
``failure_count`` counts failed attempts. With ``max_retries = N`` (default 3) an item that
keeps failing is attempted ``N + 1`` times: failures ``1..N`` re-queue it with exponential
backoff, failure ``N + 1`` marks it ``failed`` and hands it off to the failure hook (the
self-healing loop plugs in there later).

Two kinds of error skip the count:

- ``PARENT_PENDING`` re-queues without counting a failure; the parent folder is simply not
  there yet.
- Errors that a retry cannot fix (``PARENT_FAILED``, ``PATH_TOO_LONG``,
  ``UNSUPPORTED_FORMAT``, ``INVALID_OPTIONS``) fail the item at once.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final

import structlog

from ocm.db.models import DEFAULT_MAX_RETRIES
from ocm.engine.format_converter import UNSUPPORTED_FORMAT
from ocm.engine.path_policy import PATH_TOO_LONG
from ocm.engine.transfer import INVALID_OPTIONS, PARENT_FAILED, PARENT_PENDING

__all__ = [
    "DEFAULT_MAX_RETRIES",
    "LEASE_EXPIRED",
    "NON_RETRYABLE",
    "FailureHandoff",
    "HandoffEvent",
    "RetryDecision",
    "RetryPolicy",
    "log_handoff",
    "utcnow",
]

_log = structlog.get_logger(__name__)

LEASE_EXPIRED: Final = "LEASE_EXPIRED"
"""The item stayed ``in_progress`` longer than the lease (worker crash or hang)."""

NON_RETRYABLE: Final = frozenset(
    {PARENT_FAILED, PATH_TOO_LONG, UNSUPPORTED_FORMAT, INVALID_OPTIONS}
)
REQUEUE_WITHOUT_FAILURE: Final = frozenset({PARENT_PENDING})


def utcnow() -> datetime:
    return datetime.now(UTC)


@dataclass(frozen=True, slots=True)
class RetryDecision:
    requeue: bool  # True: back to pending; False: failed
    failure_count: int  # the item's failure_count after this failure
    delay_seconds: float = 0.0  # backoff before the item may be claimed again


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Backoff is ``base * 2 ** (failures - 1)`` seconds, capped at ``backoff_max``."""

    backoff_base: float = 5.0
    backoff_max: float = 300.0
    parent_wait: float = 5.0  # delay before re-claiming a PARENT_PENDING item
    non_retryable: frozenset[str] = NON_RETRYABLE
    clock: Callable[[], datetime] = field(default=utcnow)

    def backoff(self, failures: int) -> float:
        return float(min(self.backoff_base * 2 ** max(failures - 1, 0), self.backoff_max))

    def decide(self, error_code: str | None, failure_count: int, max_retries: int) -> RetryDecision:
        if error_code in REQUEUE_WITHOUT_FAILURE:
            return RetryDecision(True, failure_count, self.parent_wait)
        failures = failure_count + 1
        if error_code in self.non_retryable or failures > max_retries:
            return RetryDecision(False, failures)
        return RetryDecision(True, failures, self.backoff(failures))


@dataclass(frozen=True, slots=True)
class HandoffEvent:
    """An item that reached ``failed`` for good (retries exhausted or non-retryable)."""

    tenant_id: uuid.UUID
    job_id: uuid.UUID
    item_id: uuid.UUID
    attempt: int
    error_code: str | None


FailureHandoff = Callable[[HandoffEvent], None]
"""Called once per item that ends ``failed``, after the status is committed."""


def log_handoff(event: HandoffEvent) -> None:
    """Default hand-off: log only. Self-healing (Phase 8) replaces it."""
    _log.info(
        "item_failed",
        tenant_id=str(event.tenant_id),
        job_id=str(event.job_id),
        item_id=str(event.item_id),
        attempt=event.attempt,
        error_code=event.error_code,
    )
