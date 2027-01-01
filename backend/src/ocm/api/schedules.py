"""``/api/v1/jobs/{job_id}/schedules`` and ``/api/v1/jobs/{job_id}/throughput``.

Schedules (Req 9.1, 9.3) start a job or a Delta_Pass at a local time (``at``), on a cron
expression (``cron``), or within a daily window (``window``, paused at the window end),
all in the schedule's IANA time zone. The response carries the next run in UTC, computed
when the schedule is saved; the Scheduler moves it forward after each run.

Throughput (Req 10.5) returns the job's current concurrency limit and its concurrency
changes for the concurrency chart.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final

from fastapi import APIRouter, Query, Response
from sqlalchemy import select

from ocm.api.deps import ControlStoreDep, job_or_404
from ocm.api.schemas import (
    ConcurrencyEventOut,
    ScheduleCreate,
    ScheduleOut,
    ThroughputOut,
)
from ocm.audit import AuditLog
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.db.scheduling import ConcurrencyEvent, Schedule, ScheduleKind
from ocm.engine.dispatch import count_in_progress, effective_limit
from ocm.engine.retry import utcnow
from ocm.errors import AppError
from ocm.scheduling.spec import InvalidScheduleError, ScheduleSpec, next_run

__all__ = ["router"]

router = APIRouter(prefix="/jobs/{job_id}", tags=["schedules"])

Reader = Annotated[Principal, requires(Permission.JOBS_READ)]
Writer = Annotated[Principal, requires(Permission.JOBS_WRITE)]
MAX_SCHEDULES_PER_JOB: Final = 50
MAX_EVENTS: Final = 1000


def _invalid(field: str, message: str) -> AppError:
    return AppError(
        "SCHEDULE_INVALID",
        "errors.schedule.invalid",
        status_code=422,
        details={"field": field, "message": message},
    )


@router.get("/schedules")
def list_schedules(principal: Reader, job_id: uuid.UUID, session: SessionDep) -> list[ScheduleOut]:
    job_or_404(session, principal, job_id)
    rows = session.scalars(
        select(Schedule)
        .where(Schedule.job_id == job_id, Schedule.tenant_id == principal.tenant_id)
        .order_by(Schedule.created_at, Schedule.id)
    ).all()
    return [ScheduleOut.model_validate(s) for s in rows]


@router.post("/schedules", status_code=201)
def create_schedule(
    principal: Writer, job_id: uuid.UUID, body: ScheduleCreate, session: SessionDep
) -> ScheduleOut:
    """Add a schedule; ``422 SCHEDULE_INVALID`` names the field that is wrong."""
    job_or_404(session, principal, job_id)
    if body.kind is ScheduleKind.WINDOW and (body.window_start is None or body.window_end is None):
        raise _invalid("window_start", "a window needs window_start and window_end")
    if body.kind is not ScheduleKind.WINDOW and (body.window_start or body.window_end):
        raise _invalid("window_start", "only window schedules take window_start and window_end")
    spec = ScheduleSpec(body.kind, body.expr, body.tz, body.window_start, body.window_end)
    try:
        spec.validate()
    except InvalidScheduleError as exc:
        raise _invalid(exc.field, str(exc)) from None
    count = len(session.scalars(select(Schedule.id).where(Schedule.job_id == job_id)).all())
    if count >= MAX_SCHEDULES_PER_JOB:
        raise _invalid("job_id", f"a job has at most {MAX_SCHEDULES_PER_JOB} schedules")
    schedule = Schedule(
        tenant_id=principal.tenant_id,
        job_id=job_id,
        kind=body.kind,
        action=body.action,
        expr=body.expr,
        tz=body.tz,
        window_start=body.window_start,
        window_end=body.window_end,
        enabled=body.enabled,
        next_run_at=next_run(spec, utcnow()),
        created_by=principal.email,
    )
    session.add(schedule)
    session.flush()
    AuditLog(session).record(
        "schedule.created",
        principal.email,
        tenant_id=principal.tenant_id,
        job_id=str(job_id),
        schedule_id=str(schedule.id),
        kind=body.kind.value,
        action=body.action.value,
        expr=body.expr,
        tz=body.tz,
    )
    session.commit()
    session.refresh(schedule)
    return ScheduleOut.model_validate(schedule)


@router.delete("/schedules/{schedule_id}", status_code=204)
def delete_schedule(
    principal: Writer, job_id: uuid.UUID, schedule_id: uuid.UUID, session: SessionDep
) -> Response:
    job_or_404(session, principal, job_id)
    schedule = session.scalar(
        select(Schedule).where(
            Schedule.id == schedule_id,
            Schedule.job_id == job_id,
            Schedule.tenant_id == principal.tenant_id,
        )
    )
    if schedule is None:
        raise AppError("SCHEDULE_NOT_FOUND", "errors.schedule.not_found", status_code=404)
    AuditLog(session).record(
        "schedule.deleted",
        principal.email,
        tenant_id=principal.tenant_id,
        job_id=str(job_id),
        schedule_id=str(schedule_id),
    )
    session.delete(schedule)
    session.commit()
    return Response(status_code=204)


@router.get("/throughput")
def get_throughput(
    principal: Reader,
    job_id: uuid.UUID,
    session: SessionDep,
    store: ControlStoreDep,
    limit: Annotated[int, Query(ge=1, le=MAX_EVENTS)] = 200,
) -> ThroughputOut:
    """The job's concurrency now and its last ``limit`` changes, oldest first (Req 10.5)."""
    job = job_or_404(session, principal, job_id)
    rows = session.scalars(
        select(ConcurrencyEvent)
        .where(ConcurrencyEvent.job_id == job_id, ConcurrencyEvent.tenant_id == principal.tenant_id)
        .order_by(ConcurrencyEvent.ts.desc(), ConcurrencyEvent.id)
        .limit(limit)
    ).all()
    return ThroughputOut(
        job_id=job.id,
        adaptive=job.adaptive,
        concurrency_min=job.concurrency_min,
        concurrency_max=job.concurrency_max,
        current_limit=effective_limit(store, job.id, job.concurrency_max),
        in_progress=count_in_progress(session, job.id),
        events=[ConcurrencyEventOut.model_validate(e) for e in reversed(rows)],
    )
