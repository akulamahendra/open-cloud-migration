"""Inactive licenses and their monthly cost (Req 17.3, 17.5).

A license is inactive when its user has no sign-in within the last ``days`` days: the last
sign-in is unknown (never signed in, or the provider reports none) or earlier than
``now - days``. A sign-in exactly at the cutoff still counts as active.

The monthly inactive cost is the sum of the Administrator-entered per-license prices of the
inactive licenses; a license with no entered price adds nothing and is counted in
``unpriced``.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Final, Protocol

__all__ = [
    "DEFAULT_INACTIVE_DAYS",
    "InactiveSummary",
    "LicenseLike",
    "inactive_cutoff",
    "is_inactive",
    "summarize",
]

DEFAULT_INACTIVE_DAYS: Final = 90


class LicenseLike(Protocol):
    @property
    def last_sign_in(self) -> datetime | None: ...

    @property
    def unit_price(self) -> Decimal | None: ...


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def inactive_cutoff(now: datetime, days: int) -> datetime:
    if days < 1:
        raise ValueError("days must be at least 1")
    return _aware(now) - timedelta(days=days)


def is_inactive(last_sign_in: datetime | None, now: datetime, days: int) -> bool:
    cutoff = inactive_cutoff(now, days)
    return last_sign_in is None or _aware(last_sign_in) < cutoff


@dataclass(frozen=True, slots=True)
class InactiveSummary:
    days: int
    total: int
    inactive: int
    unpriced: int  # inactive licenses without an entered price
    monthly_cost: Decimal


def summarize(licenses: Iterable[LicenseLike], now: datetime, days: int) -> InactiveSummary:
    total = inactive = unpriced = 0
    cost = Decimal(0)
    for lic in licenses:
        total += 1
        if not is_inactive(lic.last_sign_in, now, days):
            continue
        inactive += 1
        if lic.unit_price is None:
            unpriced += 1
        else:
            cost += lic.unit_price
    return InactiveSummary(days, total, inactive, unpriced, cost)
