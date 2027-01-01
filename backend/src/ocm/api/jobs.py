"""``/api/v1/jobs``: Migration_Jobs, control commands, and the summary report stub.

Control commands (Req 9.4): ``run`` moves a ``pending`` job to ``enumerating`` and enqueues
enumeration; ``pause``, ``resume`` and ``cancel`` go through :mod:`ocm.engine.control`,
which updates PostgreSQL and the Redis job flag. A command that does not apply to the job's
status is ``409 INVALID_JOB_TRANSITION``. Work is enqueued only after the commit, through
the injectable :class:`~ocm.api.deps.JobDispatcher`.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final, Literal, NoReturn

import structlog
from fastapi import APIRouter, Query
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ocm.api.deps import (
    ControlStoreDep,
    DispatcherDep,
    JobDispatcher,
    PageDep,
    WorkerRegistryDep,
    count_rows,
    job_or_404,
)
from ocm.api.progress import job_report
from ocm.api.schemas import ControlResult, DeltaResult, JobCreate, JobOut, JobReport, Page
from ocm.audit import AuditLog
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.compliance.residency import assign_region
from ocm.db.models import ConnectorInstance, JobKind, JobStatus, MigrationJob
from ocm.engine.control import ControlCommand, InvalidJobTransitionError, apply_command
from ocm.engine.control_store import ControlStore
from ocm.engine.dispatch import JobNotFoundError
from ocm.engine.passes import job_pass_kind
from ocm.errors import AppError
from ocm.mapping.gate import job_gate

__all__ = ["router"]

_log = structlog.get_logger(__name__)

router = APIRouter(prefix="/jobs", tags=["jobs"])

Reader = Annotated[Principal, requires(Permission.JOBS_READ)]
Writer = Annotated[Principal, requires(Permission.JOBS_WRITE)]
CommandName = Literal["run", "pause", "resume", "cancel"]
_COMMAND_NAMES: Final[dict[ControlCommand, CommandName]] = {
    ControlCommand.PAUSE: "pause",
    ControlCommand.RESUME: "resume",
    ControlCommand.CANCEL: "cancel",
}


def _out(job: MigrationJob) -> JobOut:
    return JobOut(
        id=job.id,
        plan_id=job.plan_id,
        kind=job.kind,
        source_conn=job.source_conn,
        dest_conn=job.dest_conn,
        scope=dict(job.scope_json or {}),
        options=dict(job.options_json or {}),
        status=job.status,
        concurrency_min=job.concurrency_min,
        concurrency_max=job.concurrency_max,
        max_retries=job.max_retries,
        adaptive=job.adaptive,
        self_healing=job.self_healing,
        last_pass_at=job.last_pass_at,
        created_at=job.created_at,
    )


def _invalid_transition(job_id: uuid.UUID, command: CommandName, status: JobStatus) -> AppError:
    return AppError(
        "INVALID_JOB_TRANSITION",
        "errors.job.invalid_transition",
        status_code=409,
        details={"job_id": str(job_id), "command": command, "status": status.value},
    )


def _not_found() -> AppError:
    return AppError("JOB_NOT_FOUND", "errors.job_not_found", status_code=404)


def _check_connector(
    session: Session, principal: Principal, connector_id: uuid.UUID, field: str
) -> None:
    owner = session.scalar(
        select(ConnectorInstance.tenant_id).where(ConnectorInstance.id == connector_id)
    )
    if owner is None:
        raise AppError(
            "CONNECTOR_NOT_FOUND",
            "errors.connector_not_found",
            status_code=404,
            details={"field": field},
        )
    if owner != principal.tenant_id:
        raise AppError(
            "TENANT_MISMATCH", "errors.tenant_mismatch", status_code=403, details={"field": field}
        )


@router.get("")
def list_jobs(
    principal: Reader,
    session: SessionDep,
    page: PageDep,
    status: Annotated[JobStatus | None, Query()] = None,
) -> Page[JobOut]:
    stmt = select(MigrationJob).where(MigrationJob.tenant_id == principal.tenant_id)
    if status is not None:
        stmt = stmt.where(MigrationJob.status == status)
    total = count_rows(session, stmt)
    rows = session.scalars(
        stmt.order_by(MigrationJob.created_at.desc(), MigrationJob.id)
        .limit(page.limit)
        .offset(page.offset)
    ).all()
    return Page(items=[_out(j) for j in rows], total=total, limit=page.limit, offset=page.offset)


@router.post("", status_code=201)
def create_job(principal: Writer, body: JobCreate, session: SessionDep) -> JobOut:
    _check_connector(session, principal, body.source_conn, "source_conn")
    _check_connector(session, principal, body.dest_conn, "dest_conn")
    job = MigrationJob(
        tenant_id=principal.tenant_id,
        kind=body.kind,
        source_conn=body.source_conn,
        dest_conn=body.dest_conn,
        scope_json=body.scope,
        options_json=body.options,
        status=JobStatus.PENDING,
        concurrency_min=body.concurrency_min,
        concurrency_max=body.concurrency_max,
        max_retries=body.max_retries,
        adaptive=body.adaptive,
        self_healing=body.self_healing,
    )
    session.add(job)
    session.flush()
    AuditLog(session).record(
        "job.created",
        principal.email,
        tenant_id=principal.tenant_id,
        job_id=str(job.id),
        kind=body.kind.value,
        source_conn=str(body.source_conn),
        dest_conn=str(body.dest_conn),
    )
    session.commit()
    return _out(job)


@router.get("/{job_id}")
def get_job(principal: Reader, job_id: uuid.UUID, session: SessionDep) -> JobOut:
    return _out(job_or_404(session, principal, job_id))


@router.get("/{job_id}/report")
def get_job_report(
    principal: Annotated[Principal, requires(Permission.REPORTS_READ)],
    job_id: uuid.UUID,
    session: SessionDep,
) -> JobReport:
    """Summary report stub: item counts, bytes, and failures by error code (Req 12.1)."""
    return job_report(session, job_or_404(session, principal, job_id))


# ----- control commands -----------------------------------------------------------------

_STARTABLE: Final = (JobStatus.PENDING, JobStatus.BLOCKED_RESIDENCY)


def _block_for_residency(
    session: Session,
    principal: Principal,
    job: MigrationJob,
    allowed: tuple[str, ...],
    dispatcher: JobDispatcher,
) -> NoReturn:
    job.status = JobStatus.BLOCKED_RESIDENCY
    AuditLog(session).record(
        "job.blocked_residency",
        principal.email,
        tenant_id=principal.tenant_id,
        job_id=str(job.id),
        allowed_regions=list(allowed),
    )
    session.commit()
    try:
        dispatcher.notify(job.id, "job.blocked_residency")
    except Exception as exc:
        _log.warning("notify_enqueue_failed", job_id=str(job.id), error=type(exc).__name__)
    raise AppError(
        "RESIDENCY_BLOCKED",
        "errors.job.residency_blocked",
        status_code=409,
        details={"job_id": str(job.id), "allowed_regions": list(allowed)},
    )


@router.post("/{job_id}/run")
def run_job(
    principal: Writer,
    job_id: uuid.UUID,
    session: SessionDep,
    dispatcher: DispatcherDep,
    registry: WorkerRegistryDep,
) -> ControlResult:
    """Start a pending job: mark it ``enumerating`` and enqueue enumeration (Req 2.2).

    A job that needs user mappings starts only when every mapping is confirmed and valid and
    every owner of an enumerated item has one (``409 MAPPINGS_NOT_READY``, Req 5.3, 5.4).
    Under a Residency_Policy the job is routed to a permitted region with a live worker; when
    there is none it is set to ``blocked_residency``, the Administrator is notified, and the
    reply is ``409 RESIDENCY_BLOCKED`` (Req 14.1). A blocked job can be run again.
    """
    job = job_or_404(session, principal, job_id)
    region: str | None = None
    if job.status in _STARTABLE:
        decision = job_gate(session, job)
        if not decision.ready:
            raise AppError(
                "MAPPINGS_NOT_READY",
                "errors.job.mappings_not_ready",
                status_code=409,
                details={"job_id": str(job_id), **decision.details()},
            )
        route = assign_region(session, job, registry)
        if route.blocked:
            _block_for_residency(session, principal, job, route.allowed, dispatcher)
        region = route.region
    claimed = session.execute(
        update(MigrationJob)
        .where(
            MigrationJob.id == job_id,
            MigrationJob.tenant_id == principal.tenant_id,
            MigrationJob.status.in_(_STARTABLE),
        )
        .values(
            status=JobStatus.ENUMERATING,
            started_at=func.coalesce(MigrationJob.started_at, func.now()),
        )
        .execution_options(synchronize_session=False)
    )
    if getattr(claimed, "rowcount", 0) != 1:
        session.refresh(job)
        raise _invalid_transition(job_id, "run", job.status)
    AuditLog(session).record(
        "job.run",
        principal.email,
        tenant_id=principal.tenant_id,
        job_id=str(job_id),
        region=region,
    )
    kind = job_pass_kind(session, job)
    job.pending_dispatch = f"start:{kind.value}:{uuid.uuid4()}"
    delivery = job.pending_dispatch
    session.commit()
    # Serialize the fast path with the recovery sweep. A crash releases the lock.
    claimed_id = session.scalar(
        select(MigrationJob.id)
        .where(
            MigrationJob.id == job_id,
            MigrationJob.pending_dispatch == delivery,
            MigrationJob.status == JobStatus.ENUMERATING,
        )
        .with_for_update(skip_locked=True)
    )
    if claimed_id is None:
        session.rollback()
        return ControlResult(job_id=job_id, command="run", status=JobStatus.ENUMERATING)
    try:
        dispatcher.start_job(job_id, kind)
    except Exception as exc:
        session.rollback()
        _log.warning("job_delivery_deferred", job_id=str(job_id), error=type(exc).__name__)
    else:
        session.execute(
            update(MigrationJob)
            .where(MigrationJob.id == job_id, MigrationJob.pending_dispatch == delivery)
            .values(pending_dispatch=None)
        )
        session.commit()
    return ControlResult(job_id=job_id, command="run", status=JobStatus.ENUMERATING)


@router.post("/{job_id}/delta", status_code=202)
def start_delta(
    principal: Writer, job_id: uuid.UUID, session: SessionDep, dispatcher: DispatcherDep
) -> DeltaResult:
    """Start a Delta_Pass: transfer what changed since the previous successful pass (Req 7).

    Only a ``completed`` job that has finished a pass can start one; anything else is
    ``409 INVALID_JOB_TRANSITION``. The pass runs on a worker.
    """
    job = job_or_404(session, principal, job_id)
    if job.kind is JobKind.DATABASE and not job.delta_cursor:
        raise AppError(
            "DATABASE_DELTA_UNAVAILABLE", "errors.database_delta_unavailable", status_code=409
        )
    if job.status is not JobStatus.COMPLETED or (
        job.last_pass_at is None and job.delta_high_water_at is None
    ):
        raise AppError(
            "INVALID_JOB_TRANSITION",
            "errors.job.invalid_transition",
            status_code=409,
            details={"job_id": str(job_id), "command": "delta", "status": job.status.value},
        )
    AuditLog(session).record(
        "job.delta", principal.email, tenant_id=principal.tenant_id, job_id=str(job_id)
    )
    kind = job_pass_kind(session, job)
    intent = f"delta:{kind.value}:{uuid.uuid4()}"
    claimed = session.execute(
        update(MigrationJob)
        .where(
            MigrationJob.id == job_id,
            MigrationJob.status == JobStatus.COMPLETED,
            MigrationJob.pending_dispatch.is_(None),
        )
        .values(pending_dispatch=intent)
    )
    if getattr(claimed, "rowcount", 0) != 1:
        session.rollback()
        raise AppError("DELTA_ALREADY_QUEUED", "errors.job.invalid_transition", status_code=409)
    session.commit()
    if (
        session.scalar(
            select(MigrationJob.id)
            .where(MigrationJob.id == job_id, MigrationJob.pending_dispatch == intent)
            .with_for_update(skip_locked=True)
        )
        is not None
    ):
        try:
            dispatcher.start_delta(job_id, kind)
        except Exception as exc:
            session.rollback()
            _log.warning("delta_delivery_deferred", job_id=str(job_id), error=type(exc).__name__)
        else:
            session.execute(
                update(MigrationJob)
                .where(MigrationJob.id == job_id, MigrationJob.pending_dispatch == intent)
                .values(pending_dispatch=None)
            )
            session.commit()
    return DeltaResult(job_id=job_id, status=JobStatus.COMPLETED)


def _control(
    principal: Principal,
    job_id: uuid.UUID,
    command: ControlCommand,
    session: Session,
    store: ControlStore,
) -> ControlResult:
    name = _COMMAND_NAMES[command]
    job = job_or_404(session, principal, job_id)
    # Recorded in the same transaction that apply_command commits, so a rejected command
    # leaves no entry and an applied one always has one.
    AuditLog(session).record(
        f"job.{name}",
        principal.email,
        tenant_id=principal.tenant_id,
        job_id=str(job_id),
        previous_status=job.status.value,
    )
    try:
        status = apply_command(session, store, job_id, command)
    except InvalidJobTransitionError as exc:
        raise _invalid_transition(job_id, name, exc.status) from None
    except JobNotFoundError:
        raise _not_found() from None
    return ControlResult(job_id=job_id, command=name, status=status)


@router.post("/{job_id}/pause")
def pause_job(
    principal: Writer, job_id: uuid.UUID, session: SessionDep, store: ControlStoreDep
) -> ControlResult:
    """Stop claiming new items; in-flight items finish (Req 9.4)."""
    return _control(principal, job_id, ControlCommand.PAUSE, session, store)


@router.post("/{job_id}/resume")
def resume_job(
    principal: Writer,
    job_id: uuid.UUID,
    session: SessionDep,
    store: ControlStoreDep,
    dispatcher: DispatcherDep,
) -> ControlResult:
    """Resume a paused job and dispatch it at once (Req 9.4)."""
    result = _control(principal, job_id, ControlCommand.RESUME, session, store)
    try:
        dispatcher.dispatch_job(job_id)
    except Exception as exc:
        # The periodic dispatch sweep picks the running job up within its interval.
        _log.warning("job_dispatch_enqueue_failed", job_id=str(job_id), error=type(exc).__name__)
    return result


@router.post("/{job_id}/cancel")
def cancel_job(
    principal: Writer, job_id: uuid.UUID, session: SessionDep, store: ControlStoreDep
) -> ControlResult:
    """Cancel the job; no new item starts and in-flight items finish (Req 9.4)."""
    return _control(principal, job_id, ControlCommand.CANCEL, session, store)
