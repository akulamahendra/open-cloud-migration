"""Schedule evaluation in the schedule's IANA time zone (Req 9.1, 9.3).

Cron expressions and window start times are wall-clock times in the schedule's zone. They
are matched on local wall time with :mod:`croniter` and turned into UTC instants with
:mod:`zoneinfo`, which keeps evaluation correct across DST transitions:

- a wall time that does not exist (the hour skipped when clocks go forward) never fires;
- a wall time that occurs twice (the hour repeated when clocks go back) fires at both
  instants, since both match the expression.

So :func:`next_run` returns the earliest UTC instant strictly after ``after`` whose local
wall time in the zone matches the expression (Property 23).
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime, time, timedelta
from typing import Final
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from croniter import croniter

from ocm.db.scheduling import ScheduleKind

__all__ = [
    "InvalidScheduleError",
    "ScheduleSpec",
    "local_matches",
    "next_run",
    "open_window",
    "window_end",
]

_HHMM: Final = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")
# Matches are searched minute by minute in the worst case only inside the 2 hours around
# ``after``; beyond that croniter steps from match to match.
_MAX_STEPS: Final = 100_000


class InvalidScheduleError(ValueError):
    """The schedule's expression, time zone, or window is not valid. ``field`` names it."""

    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def _zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except (ZoneInfoNotFoundError, ValueError):
        raise InvalidScheduleError("tz", f"unknown time zone {name!r}") from None


def _hhmm(value: str | None, field: str) -> time:
    match = _HHMM.match(value or "")
    if match is None:
        raise InvalidScheduleError(field, f"{field} must be HH:MM (24-hour)")
    return time(int(match.group(1)), int(match.group(2)))


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class ScheduleSpec:
    """A schedule's definition (see :class:`ocm.db.scheduling.Schedule`)."""

    kind: ScheduleKind
    expr: str
    tz: str = "UTC"
    window_start: str | None = None
    window_end: str | None = None

    def validate(self) -> ScheduleSpec:
        _zone(self.tz)
        if self.kind is ScheduleKind.AT:
            try:
                at = datetime.fromisoformat(self.expr)
            except ValueError:
                raise InvalidScheduleError("expr", "expr must be an ISO 8601 date-time") from None
            if at.tzinfo is not None:
                raise InvalidScheduleError(
                    "expr", "expr must be a local date-time without an offset; set tz instead"
                )
        elif self.kind is ScheduleKind.CRON:
            if len(self.expr.split()) != 5 or not croniter.is_valid(self.expr):
                raise InvalidScheduleError("expr", "expr must be a five-field cron expression")
        else:
            if len(self.expr.split()) != 1 or not croniter.is_valid(self.cron):
                raise InvalidScheduleError(
                    "expr", "expr must be a cron day-of-week field, e.g. * or 1-5"
                )
            start = _hhmm(self.window_start, "window_start")
            end = _hhmm(self.window_end, "window_end")
            if start == end:
                raise InvalidScheduleError("window_end", "window_end must differ from window_start")
        return self

    @property
    def zone(self) -> ZoneInfo:
        return _zone(self.tz)

    @property
    def cron(self) -> str:
        """The cron expression whose matches are run (or window start) times."""
        if self.kind is ScheduleKind.WINDOW:
            start = _hhmm(self.window_start, "window_start")
            return f"{start.minute} {start.hour} * * {self.expr}"
        return self.expr


def _instants(local: datetime, zone: ZoneInfo) -> list[datetime]:
    """UTC instants whose wall time in ``zone`` is ``local`` (none in a gap, two in a fold)."""
    found: list[datetime] = []
    for fold in (0, 1):
        aware = local.replace(tzinfo=zone, fold=fold)
        instant = aware.astimezone(UTC)
        if instant.astimezone(zone).replace(tzinfo=None) == local and instant not in found:
            found.append(instant)
    return found


def local_matches(expr: str, local: datetime) -> bool:
    """True if the naive local wall time matches the cron expression (to the minute)."""
    return bool(croniter.match(expr, local.replace(second=0, microsecond=0)))


def _cron_next(expr: str, zone: ZoneInfo, after: datetime) -> datetime | None:
    after = _utc(after)
    # Start two hours of wall time early so a repeated (folded) hour is not skipped.
    start = after.astimezone(zone).replace(tzinfo=None) - timedelta(hours=2)
    iterator = croniter(expr, start)
    for _ in range(_MAX_STEPS):
        local = iterator.get_next(datetime)
        later = [i for i in _instants(local, zone) if i > after]
        if later:
            return min(later)
    return None  # pragma: no cover - an expression that never matches again


def next_run(spec: ScheduleSpec, after: datetime) -> datetime | None:
    """The first run (or window start) strictly after ``after``, in UTC; None if none."""
    zone = spec.zone
    if spec.kind is ScheduleKind.AT:
        local = datetime.fromisoformat(spec.expr)
        # A wall time in a DST gap has no exact instant; both readings (the offsets before
        # and after the change) are candidates, and the first one after ``after`` runs.
        instants = _instants(local, zone) or [
            local.replace(tzinfo=zone, fold=fold).astimezone(UTC) for fold in (0, 1)
        ]
        later = [i for i in instants if i > _utc(after)]
        return min(later) if later else None
    return _cron_next(spec.cron, zone, after)


def window_end(spec: ScheduleSpec, start: datetime) -> datetime:
    """When the window opened at ``start`` closes, in UTC (the next day if end <= start)."""
    zone = spec.zone
    opened = _utc(start).astimezone(zone)
    end_time = _hhmm(spec.window_end, "window_end")
    local_end = datetime.combine(opened.date(), end_time)
    if end_time <= opened.time().replace(second=0, microsecond=0):
        local_end += timedelta(days=1)
    instants = _instants(local_end, zone)
    # A window end in a skipped hour closes at the first instant after the gap.
    return instants[0] if instants else local_end.replace(tzinfo=zone).astimezone(UTC)


def open_window(spec: ScheduleSpec, at: datetime) -> tuple[datetime, datetime] | None:
    """``(start, end)`` of the window that contains ``at``, if one is open."""
    if spec.kind is not ScheduleKind.WINDOW:
        return None
    at = _utc(at)
    cursor = at - timedelta(days=2)
    latest: datetime | None = None
    while True:
        start = _cron_next(spec.cron, spec.zone, cursor)
        if start is None or start > at:
            break
        latest, cursor = start, start
    if latest is None:
        return None
    end = window_end(spec, latest)
    return (latest, end) if at < end else None
