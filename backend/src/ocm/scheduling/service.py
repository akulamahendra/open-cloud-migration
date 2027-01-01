"""Run due schedules: start jobs and Delta_Passes, open and close windows (Req 9.1-9.3).

:func:`evaluate_schedules` is called by the celery-beat :class:`~ocm.scheduling.beat.
DatabaseScheduler` on every tick. For each enabled schedule, in one transaction each:

1. **Window end** (Req 9.2). When ``window_ends_at`` has passed, the job is paused through
   the control commands: its status becomes ``paused`` and the ``paused`` flag is set, so
   the dispatcher claims no new item while in-flight items finish.
2. **Due run.** When ``next_run_at`` has passed: an ``at`` or ``cron`` schedule fires; a
   ``window`` schedule fires only while its window is still open (a window missed while the
   Scheduler was down is skipped) and records the window end. Firing starts a ``pending``
   job (``run``, through the mapping gate like ``POST /jobs/{id}/run``), starts a Delta_Pass
   of a ``completed`` job (``delta``), or resumes a ``paused`` job. Anything else is skipped
   and recorded in ``last_outcome``. ``next_run_at`` then moves to the next match after now.

Work is enqueued through :class:`ScheduleActions` after the commit. Each fired action is
recorded in the Audit_Log with actor ``scheduler``.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Protocol

import structlog
from sqlalchemy import func, or_, select, update
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.compliance.residency import CeleryWorkerRegistry, WorkerRegistry, assign_region
from ocm.db.models import JobKind, JobStatus, MigrationJob
from ocm.db.scheduling import Schedule, ScheduleAction, ScheduleKind
from ocm.engine.control import ControlCommand, InvalidJobTransitionError, apply_command
from ocm.engine.control_store import ControlStore
from ocm.engine.passes import job_pass_kind
from ocm.engine.retry import utcnow
from ocm.mapping.gate import job_gate
from ocm.scheduling.spec import ScheduleSpec, next_run, window_end

__all__ = [
    "SCHEDULER_ACTOR",
    "ScheduleActions",
    "ScheduleFiring",
    "evaluate_schedules",
    "spec_of",
]

_log = structlog.get_logger(__name__)

SCHEDULER_ACTOR: Final = "scheduler"
_PAUSABLE: Final = frozenset({JobStatus.ENUMERATING, JobStatus.RUNNING})

# Replaced in tests; the Celery registry inspects the region queues of the live workers.
worker_registry: Callable[[], WorkerRegistry] = CeleryWorkerRegistry


class ScheduleActions(Protocol):
    """Sends engine work to the workers; called after the schedule's transaction commits."""

    def start_job(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None: ...

    def start_delta(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None: ...

    def dispatch_job(self, job_id: uuid.UUID) -> None: ...


@dataclass(frozen=True, slots=True)
class ScheduleFiring:
    schedule_id: uuid.UUID
    job_id: uuid.UUID
    outcome: str  # started | delta_started | resumed | paused | missed | skipped_<status> ...
    at: datetime


def spec_of(schedule: Schedule) -> ScheduleSpec:
    return ScheduleSpec(
        kind=schedule.kind,
        expr=schedule.expr,
        tz=schedule.tz,
        window_start=schedule.window_start,
        window_end=schedule.window_end,
    )


def _aware(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _audit(session: Session, schedule: Schedule, action: str, **details: Any) -> None:
    AuditLog(session).record(
        action,
        SCHEDULER_ACTOR,
        tenant_id=schedule.tenant_id,
        job_id=str(schedule.job_id),
        schedule_id=str(schedule.id),
        **details,
    )


def _start(session: Session, job: MigrationJob, schedule: Schedule) -> str:
    """Move a pending job to ``enumerating`` when its mappings allow it (Req 5.3, 5.4)."""
    if not job_gate(session, job).ready:
        return "mappings_not_ready"
    # Residency (Req 14.1): the registry is asked only when the Tenant has a policy.
    route = assign_region(session, job, worker_registry())
    if route.blocked:
        job.status = JobStatus.BLOCKED_RESIDENCY
        _audit(session, schedule, "job.blocked_residency", allowed_regions=list(route.allowed))
        return "blocked_residency"
    claimed = session.execute(
        update(MigrationJob)
        .where(MigrationJob.id == job.id, MigrationJob.status == JobStatus.PENDING)
        .values(
            status=JobStatus.ENUMERATING,
            started_at=func.coalesce(MigrationJob.started_at, func.now()),
        )
        .execution_options(synchronize_session=False)
    )
    if getattr(claimed, "rowcount", 0) != 1:
        return "skipped_race"
    _audit(session, schedule, "job.run")
    return "started"


def _fire(
    session: Session, store: ControlStore, schedule: Schedule, job: MigrationJob
) -> tuple[str, Callable[[ScheduleActions], None] | None]:
    status = job.status
    if status is JobStatus.PAUSED:
        _audit(session, schedule, "job.resume", previous_status=status.value)
        apply_command(session, store, job.id, ControlCommand.RESUME)
        return "resumed", lambda actions: actions.dispatch_job(job.id)
    if schedule.action is ScheduleAction.RUN and status is JobStatus.PENDING:
        outcome = _start(session, job, schedule)
        if outcome == "started":
            kind = job_pass_kind(session, job)
            return outcome, lambda actions: actions.start_job(job.id, kind)
        return outcome, None
    if schedule.action is ScheduleAction.DELTA and status is JobStatus.COMPLETED:
        _audit(session, schedule, "job.delta")
        delta_kind = job_pass_kind(session, job)
        return "delta_started", lambda actions: actions.start_delta(job.id, delta_kind)
    return f"skipped_{status.value}", None


def _pause(session: Session, store: ControlStore, schedule: Schedule, job: MigrationJob) -> str:
    if job.status not in _PAUSABLE:
        return f"window_closed_{job.status.value}"
    _audit(session, schedule, "job.pause", previous_status=job.status.value, reason="window_end")
    try:
        apply_command(session, store, job.id, ControlCommand.PAUSE)
    except InvalidJobTransitionError as exc:  # changed meanwhile
        return f"window_closed_{exc.status.value}"
    return "paused"


def evaluate_schedules(
    session: Session,
    store: ControlStore,
    actions: ScheduleActions,
    *,
    clock: Callable[[], datetime] = utcnow,
    limit: int = 500,
) -> list[ScheduleFiring]:
    """Apply every due window end and run (module docstring); returns what happened."""
    now = clock()
    session.rollback()
    due_ids = list(
        session.scalars(
            select(Schedule.id)
            .where(
                Schedule.enabled.is_(True),
                or_(Schedule.next_run_at <= now, Schedule.window_ends_at <= now),
            )
            .order_by(Schedule.next_run_at)
            .limit(limit)
        )
    )
    session.rollback()
    firings: list[ScheduleFiring] = []
    for schedule_id in due_ids:
        schedule = session.scalars(
            select(Schedule).where(Schedule.id == schedule_id).with_for_update()
        ).one_or_none()
        if schedule is None:  # deleted meanwhile
            session.rollback()
            continue
        job = session.get(MigrationJob, schedule.job_id, populate_existing=True)
        if job is None:  # FK is CASCADE, so the schedule is gone too
            session.rollback()
            continue
        spec = spec_of(schedule)
        follow_up: Callable[[ScheduleActions], None] | None = None
        outcomes: list[str] = []
        ends = _aware(schedule.window_ends_at)
        if ends is not None and ends <= now:
            outcomes.append(_pause(session, store, schedule, job))
            schedule.window_ends_at = None
            session.refresh(job)
        due = _aware(schedule.next_run_at)
        if due is not None and due <= now:
            if schedule.kind is ScheduleKind.WINDOW and window_end(spec, due) <= now:
                outcomes.append("missed")
            else:
                outcome, follow_up = _fire(session, store, schedule, job)
                outcomes.append(outcome)
                if schedule.kind is ScheduleKind.WINDOW:
                    schedule.window_ends_at = window_end(spec, due)
            schedule.last_run_at = now
            schedule.next_run_at = next_run(spec, now)
        schedule.last_outcome = outcomes[-1] if outcomes else schedule.last_outcome
        job_id = job.id
        session.commit()
        if follow_up is not None:
            try:
                follow_up(actions)
            except Exception as exc:
                # The dispatch sweep (resume) or the next evaluation reports it; the
                # status change is committed and audited.
                _log.error(
                    "schedule_enqueue_failed", schedule_id=str(schedule_id),
                    error=type(exc).__name__,
                )  # fmt: skip
        for outcome in outcomes:
            firings.append(ScheduleFiring(schedule_id, job_id, outcome, now))
            _log.info(
                "schedule_evaluated", schedule_id=str(schedule_id), job_id=str(job_id),
                outcome=outcome,
            )  # fmt: skip
    return firings
