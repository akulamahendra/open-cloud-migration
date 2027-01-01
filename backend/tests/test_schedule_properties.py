"""Property tests for schedule evaluation (task 17.2).

Feature: open-cloud-migration, Property 23: Schedule evaluation in time zone
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy.orm import Session

from ocm.db import DEFAULT_TENANT_ID, ConnectorInstance, ItemStatus, JobKind, JobStatus
from ocm.db.models import MigrationItem, MigrationJob
from ocm.db.scheduling import Schedule, ScheduleAction, ScheduleKind
from ocm.engine.control_store import InMemoryControlStore, JobFlag
from ocm.engine.dispatch import dispatch_job
from ocm.scheduling.service import evaluate_schedules
from ocm.scheduling.spec import (
    ScheduleSpec,
    local_matches,
    next_run,
    open_window,
    window_end,
)
from tests.engine_harness import memory_engine

ZONES = [
    "UTC",
    "Europe/Berlin",
    "America/New_York",
    "Australia/Lord_Howe",  # 30-minute DST shift
    "Asia/Kolkata",
    "America/Santiago",
    "Pacific/Chatham",
]
# DST transitions in 2026 for the zones above, and a quiet date.
TRANSITIONS = [
    datetime(2026, 3, 8, 7, tzinfo=UTC),
    datetime(2026, 3, 29, 1, tzinfo=UTC),
    datetime(2026, 4, 4, 15, tzinfo=UTC),
    datetime(2026, 4, 5, 3, tzinfo=UTC),
    datetime(2026, 9, 6, 4, tzinfo=UTC),
    datetime(2026, 9, 26, 14, tzinfo=UTC),
    datetime(2026, 10, 3, 15, tzinfo=UTC),
    datetime(2026, 10, 25, 1, tzinfo=UTC),
    datetime(2026, 11, 1, 6, tzinfo=UTC),
    datetime(2026, 6, 15, 12, tzinfo=UTC),
]

instants = st.builds(
    lambda base, minutes, seconds: base + timedelta(minutes=minutes, seconds=seconds),
    st.sampled_from(TRANSITIONS),
    st.integers(-3 * 24 * 60, 3 * 24 * 60),
    st.integers(0, 59),
)
crons = st.builds(
    lambda m, h, d: f"{m} {h} * * {d}",
    st.sampled_from(["*", "0", "30", "*/15", "5,35", "45"]),
    st.sampled_from(["*", "1", "2", "3", "22", "1-3", "*/6", "0"]),
    st.sampled_from(["*", "1-5"]),
)
hhmm = st.builds(
    lambda h, m: f"{h:02d}:{m:02d}", st.integers(0, 23), st.sampled_from([0, 15, 30, 45])
)


def _local(instant: datetime, tz: str) -> datetime:
    return instant.astimezone(ZoneInfo(tz)).replace(tzinfo=None)


@settings(deadline=None)
@given(expr=crons, tz=st.sampled_from(ZONES), now=instants)
def test_cron_next_run_is_the_first_match_after_now_in_the_zone(
    expr: str, tz: str, now: datetime
) -> None:
    spec = ScheduleSpec(ScheduleKind.CRON, expr, tz).validate()
    result = next_run(spec, now)
    assert result is not None and result > now
    assert local_matches(expr, _local(result, tz))
    # No instant between now and the result matches: scan every minute in between.
    minute = now.replace(second=0, microsecond=0) + timedelta(minutes=1)
    while minute < result:
        assert not local_matches(expr, _local(minute, tz)), (minute, result)
        minute += timedelta(minutes=1)


@settings(deadline=None)
@given(tz=st.sampled_from(ZONES), now=instants, offset=st.integers(-48 * 60, 48 * 60))
def test_at_runs_once_at_the_local_time(tz: str, now: datetime, offset: int) -> None:
    local = (_local(now, tz) + timedelta(minutes=offset)).replace(second=0)
    spec = ScheduleSpec(ScheduleKind.AT, local.isoformat(), tz).validate()
    result = next_run(spec, now)
    zone = ZoneInfo(tz)
    occurrences = {local.replace(tzinfo=zone, fold=fold).astimezone(UTC) for fold in (0, 1)}
    exists = any(_local(o, tz) == local for o in occurrences)
    if result is None:
        assert all(o <= now for o in occurrences)
    else:
        assert result > now and result in occurrences
        if exists:
            assert _local(result, tz) == local
        assert result == min(o for o in occurrences if o > now)


@settings(deadline=None)
@given(
    tz=st.sampled_from(ZONES),
    now=instants,
    start=hhmm,
    end=hhmm,
    days=st.sampled_from(["*", "1-5"]),
)
def test_windows_open_at_start_and_close_at_end(
    tz: str, now: datetime, start: str, end: str, days: str
) -> None:
    if start == end:
        return
    spec = ScheduleSpec(ScheduleKind.WINDOW, days, tz, start, end).validate()
    opened = next_run(spec, now)
    assert opened is not None and opened > now
    assert local_matches(spec.cron, _local(opened, tz))
    closes = window_end(spec, opened)
    assert opened < closes <= opened + timedelta(hours=25)
    window = open_window(spec, opened + (closes - opened) / 2)
    assert window == (opened, closes)
    current = open_window(spec, now)
    if current is not None:
        assert current[0] <= now < current[1]


def _job(engine: Any, store: InMemoryControlStore) -> uuid.UUID:
    with Session(engine) as session:
        conns = [
            ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=f"{n}-{uuid.uuid4()}", type="f")
            for n in ("src", "dst")
        ]
        session.add_all(conns)
        session.flush()
        job = MigrationJob(
            tenant_id=DEFAULT_TENANT_ID,
            kind=JobKind.STORAGE,
            source_conn=conns[0].id,
            dest_conn=conns[1].id,
            status=JobStatus.RUNNING,
        )
        session.add(job)
        session.flush()
        for n in range(3):
            session.add(
                MigrationItem(
                    tenant_id=DEFAULT_TENANT_ID,
                    job_id=job.id,
                    source_id=f"s{n}",
                    source_path=f"/f{n}",
                    type="file",
                )
            )
        session.commit()
        return job.id


class Actions:
    def __init__(self) -> None:
        self.calls: list[tuple[str, uuid.UUID]] = []

    def start_job(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None:
        self.calls.append(("start", job_id))

    def start_delta(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None:
        self.calls.append(("delta", job_id))

    def dispatch_job(self, job_id: uuid.UUID) -> None:
        self.calls.append(("dispatch", job_id))


@settings(deadline=None)
@given(
    tz=st.sampled_from(ZONES),
    now=instants,
    start=hhmm,
    end=hhmm,
    late=st.integers(0, 3600),
)
def test_window_end_pauses_the_job_and_no_item_is_claimed_after_it(
    tz: str, now: datetime, start: str, end: str, late: int
) -> None:
    if start == end:
        return
    spec = ScheduleSpec(ScheduleKind.WINDOW, "*", tz, start, end).validate()
    opens = next_run(spec, now)
    assert opens is not None
    closes = window_end(spec, opens)
    engine = memory_engine()
    store = InMemoryControlStore()
    actions = Actions()
    job_id = _job(engine, store)
    with Session(engine) as session:
        session.add(
            Schedule(
                tenant_id=DEFAULT_TENANT_ID,
                job_id=job_id,
                kind=ScheduleKind.WINDOW,
                action=ScheduleAction.RUN,
                expr="*",
                tz=tz,
                window_start=start,
                window_end=end,
                enabled=True,
                next_run_at=opens,
                created_by="test",
            )
        )
        session.commit()
    inside = opens + (closes - opens) / 2
    with Session(engine) as session:
        fired = evaluate_schedules(session, store, actions, clock=lambda: inside)
    assert [f.outcome for f in fired] == ["skipped_running"]  # already running
    assert store.get_flag(job_id) is None

    following = next_run(spec, inside)
    assert following is not None and following >= closes
    # Before the next window opens (which would resume the job).
    after = closes + min(timedelta(seconds=late), (following - closes) / 2)
    with Session(engine) as session:
        fired = evaluate_schedules(session, store, actions, clock=lambda: after)
        job = session.get(MigrationJob, job_id)
        assert job is not None and job.status is JobStatus.PAUSED
        schedule = session.query(Schedule).one()
        assert schedule.window_ends_at is None
        next_at = schedule.next_run_at
        assert next_at is not None and next_at.replace(tzinfo=UTC) > after
    assert "paused" in [f.outcome for f in fired]
    assert store.get_flag(job_id) is JobFlag.PAUSED
    with Session(engine) as session:
        result = dispatch_job(session, job_id, store, lambda *_: None, clock=lambda: after)
    assert result.stopped == "paused" and result.claimed == []
    with Session(engine) as session:
        pending = session.query(MigrationItem).filter_by(status=ItemStatus.PENDING).count()
    assert pending == 3
    engine.dispose()
