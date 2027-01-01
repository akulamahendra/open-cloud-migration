"""Unit tests for the Scheduler's actions and the celery-beat scheduler (task 17.1).

Requirements 9.1-9.3: schedules start pending jobs (through the mapping gate), start delta
passes of completed jobs, resume paused jobs when a window opens, skip missed windows, and
run ``at`` schedules once.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from celery import beat as celery_beat
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.celery_app import celery_app
from ocm.db import DEFAULT_TENANT_ID, AuditEntry, ConnectorInstance, JobKind, JobStatus
from ocm.db.mapping import MappingMethod, UserMapping
from ocm.db.models import MigrationJob
from ocm.db.scheduling import Schedule, ScheduleAction, ScheduleKind
from ocm.engine.control_store import InMemoryControlStore, JobFlag
from ocm.scheduling import beat
from ocm.scheduling.service import SCHEDULER_ACTOR, evaluate_schedules
from tests.engine_harness import memory_engine
from tests.test_schedule_properties import Actions

NOW = datetime(2026, 3, 2, 21, 0, tzinfo=UTC)


@pytest.fixture
def engine() -> Any:
    engine = memory_engine()
    yield engine
    engine.dispose()


def _job(engine: Any, status: JobStatus, options: dict[str, Any] | None = None) -> uuid.UUID:
    with Session(engine) as session:
        conns = [
            ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=f"{n}-{uuid.uuid4()}", type="f")
            for n in ("s", "d")
        ]
        session.add_all(conns)
        session.flush()
        job = MigrationJob(
            tenant_id=DEFAULT_TENANT_ID,
            kind=JobKind.STORAGE,
            source_conn=conns[0].id,
            dest_conn=conns[1].id,
            status=status,
            options_json=options or {},
        )
        session.add(job)
        session.commit()
        return job.id


def _schedule(engine: Any, job_id: uuid.UUID, **values: Any) -> uuid.UUID:
    fields: dict[str, Any] = {
        "kind": ScheduleKind.CRON,
        "action": ScheduleAction.RUN,
        "expr": "0 22 * * *",
        "tz": "Europe/Berlin",
        "enabled": True,
        "next_run_at": NOW,
        "created_by": "admin@example.com",
        **values,
    }
    with Session(engine) as session:
        schedule = Schedule(tenant_id=DEFAULT_TENANT_ID, job_id=job_id, **fields)
        session.add(schedule)
        session.commit()
        return schedule.id


def _run(engine: Any, store: InMemoryControlStore, actions: Actions, at: datetime) -> list[str]:
    with Session(engine) as session:
        return [f.outcome for f in evaluate_schedules(session, store, actions, clock=lambda: at)]


def _get(engine: Any, model: Any, id_: uuid.UUID) -> Any:
    with Session(engine, expire_on_commit=False) as session:
        row = session.get(model, id_)
        session.expunge(row)
        return row


def test_cron_starts_a_pending_job_and_moves_to_the_next_run(engine: Any) -> None:
    store, actions = InMemoryControlStore(), Actions()
    job_id = _job(engine, JobStatus.PENDING)
    schedule_id = _schedule(engine, job_id)
    assert _run(engine, store, actions, NOW) == ["started"]
    assert actions.calls == [("start", job_id)]
    assert _get(engine, MigrationJob, job_id).status is JobStatus.ENUMERATING
    schedule = _get(engine, Schedule, schedule_id)
    # 22:00 Berlin (UTC+1 in March) the next day.
    assert schedule.next_run_at.replace(tzinfo=UTC) == datetime(2026, 3, 3, 21, tzinfo=UTC)
    assert schedule.last_outcome == "started"
    with Session(engine) as session:
        entry = session.scalars(select(AuditEntry).where(AuditEntry.action == "job.run")).one()
        assert entry.actor == SCHEDULER_ACTOR
        assert entry.details_json["schedule_id"] == str(schedule_id)
    # Not due again before the next run; a running job is skipped at the next run.
    assert _run(engine, store, actions, NOW + timedelta(hours=1)) == []
    assert _run(engine, store, actions, NOW + timedelta(days=1)) == ["skipped_enumerating"]


def test_mapping_gate_holds_a_scheduled_start(engine: Any) -> None:
    store, actions = InMemoryControlStore(), Actions()
    job_id = _job(engine, JobStatus.PENDING, {"permissions": True})
    with Session(engine) as session:
        session.add(
            UserMapping(
                tenant_id=DEFAULT_TENANT_ID,
                job_id=job_id,
                source_identity="a@src.example",
                source_key="a@src.example",
                dest_identity="a@dst.example",
                method=MappingMethod.MANUAL,
                confirmed=False,
            )
        )
        session.commit()
    _schedule(engine, job_id)
    assert _run(engine, store, actions, NOW) == ["mappings_not_ready"]
    assert actions.calls == []
    assert _get(engine, MigrationJob, job_id).status is JobStatus.PENDING


def test_delta_schedule_starts_a_pass_of_a_completed_job(engine: Any) -> None:
    store, actions = InMemoryControlStore(), Actions()
    job_id = _job(engine, JobStatus.COMPLETED)
    _schedule(engine, job_id, action=ScheduleAction.DELTA)
    assert _run(engine, store, actions, NOW) == ["delta_started"]
    assert actions.calls == [("delta", job_id)]


def test_window_resumes_a_paused_job_and_skips_a_missed_window(engine: Any) -> None:
    store, actions = InMemoryControlStore(), Actions()
    job_id = _job(engine, JobStatus.PAUSED)
    store.set_flag(job_id, JobFlag.PAUSED)
    opens = datetime(2026, 3, 2, 21, tzinfo=UTC)  # 22:00 Berlin
    schedule_id = _schedule(
        engine, job_id, kind=ScheduleKind.WINDOW, expr="*", window_start="22:00",
        window_end="06:00", next_run_at=opens,
    )  # fmt: skip
    assert _run(engine, store, actions, opens + timedelta(minutes=1)) == ["resumed"]
    assert store.get_flag(job_id) is None and actions.calls == [("dispatch", job_id)]
    schedule = _get(engine, Schedule, schedule_id)
    assert schedule.window_ends_at.replace(tzinfo=UTC) == datetime(2026, 3, 3, 5, tzinfo=UTC)
    # The window closes at 06:00 Berlin: the job is paused.
    assert _run(engine, store, actions, datetime(2026, 3, 3, 5, 0, 30, tzinfo=UTC)) == ["paused"]
    assert store.get_flag(job_id) is JobFlag.PAUSED
    # The Scheduler was down for the whole next window: it is skipped, not opened late.
    late = datetime(2026, 3, 4, 6, tzinfo=UTC)
    assert _run(engine, store, actions, late) == ["missed"]
    assert _get(engine, MigrationJob, job_id).status is JobStatus.PAUSED


def test_at_runs_once_and_disabled_schedules_never_run(engine: Any) -> None:
    store, actions = InMemoryControlStore(), Actions()
    job_id = _job(engine, JobStatus.COMPLETED)
    at_id = _schedule(
        engine, job_id, kind=ScheduleKind.AT, expr="2026-03-02T22:00",
        action=ScheduleAction.DELTA,
    )  # fmt: skip
    _schedule(engine, job_id, enabled=False)
    assert _run(engine, store, actions, NOW) == ["delta_started"]
    assert _get(engine, Schedule, at_id).next_run_at is None
    assert _run(engine, store, actions, NOW + timedelta(days=30)) == []


def test_beat_scheduler_evaluates_schedules_on_tick(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def evaluate(self: beat.DatabaseScheduler) -> int:
        calls.append(1)
        return 0

    monkeypatch.setattr(beat.DatabaseScheduler, "evaluate", evaluate)
    scheduler = beat.DatabaseScheduler(app=celery_app, lazy=True)
    monkeypatch.setattr(celery_beat.PersistentScheduler, "tick", lambda self, *a, **k: 60.0)
    delay = scheduler.tick()
    assert calls == [1] and 0 <= delay <= beat.EVALUATE_SECONDS
    scheduler.tick()
    assert calls == [1]  # not again within EVALUATE_SECONDS
    assert isinstance(scheduler._actions, beat.CeleryScheduleActions)
