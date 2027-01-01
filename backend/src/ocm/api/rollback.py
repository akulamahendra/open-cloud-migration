"""``/api/v1/jobs/{job_id}/batches/{batch_id}/rollback``: Batch rollback (Req 8.2-8.6).

``GET`` returns the preview: reversible and irreversible item counts and reasons, shown
before the Administrator confirms (Req 8.5). ``POST`` with ``{"confirm": true}`` records a
rollback request and an Audit_Log entry, then a worker reverses the writes, stores the
rollback report, and audits the per-item outcome counts (Req 8.6). ``GET .../report``
returns the latest rollback of the Batch with its per-item report (Req 8.4).

A Batch already rolled back, a rollback still in progress, or a job still running is
``409``.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final

import structlog
from fastapi import APIRouter
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ocm.api.deps import DispatcherDep, job_or_404
from ocm.api.schemas import RollbackItemOut, RollbackPreviewOut, RollbackRequest, RollbackRunOut
from ocm.audit import AuditLog
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.db.models import Batch, BatchStatus, JobStatus
from ocm.db.scheduling import RollbackRun, RollbackStatus
from ocm.engine.rollback import RollbackService
from ocm.errors import AppError

__all__ = ["router"]

_log = structlog.get_logger(__name__)

router = APIRouter(prefix="/jobs/{job_id}/batches/{batch_id}/rollback", tags=["rollback"])

Reader = Annotated[Principal, requires(Permission.JOBS_READ)]
Writer = Annotated[Principal, requires(Permission.JOBS_WRITE)]
ReportReader = Annotated[Principal, requires(Permission.REPORTS_READ)]
PREVIEW_ITEMS: Final = 500
_ACTIVE_JOB: Final = frozenset({JobStatus.ENUMERATING, JobStatus.RUNNING})
_OPEN_RUNS: Final = (RollbackStatus.REQUESTED, RollbackStatus.RUNNING)


def _batch(session: Session, principal: Principal, job_id: uuid.UUID, batch_id: uuid.UUID) -> Batch:
    job_or_404(session, principal, job_id)
    batch = session.scalar(
        select(Batch).where(
            Batch.id == batch_id, Batch.job_id == job_id, Batch.tenant_id == principal.tenant_id
        )
    )
    if batch is None:
        raise AppError("BATCH_NOT_FOUND", "errors.batch_not_found", status_code=404)
    return batch


def _conflict(code: str, key: str, batch_id: uuid.UUID) -> AppError:
    return AppError(code, key, status_code=409, details={"batch_id": str(batch_id)})


def _run_out(run: RollbackRun) -> RollbackRunOut:
    return RollbackRunOut(
        id=run.id,
        job_id=run.job_id,
        batch_id=run.batch_id,
        status=run.status,
        requested_by=run.requested_by,
        requested_at=run.requested_at,
        finished_at=run.finished_at,
        reversible=run.reversible,
        irreversible=run.irreversible,
        reversed=run.reversed,
        failed=run.failed,
        items=list(run.items_json or []),
    )


@router.get("")
def preview_rollback(
    principal: Reader, job_id: uuid.UUID, batch_id: uuid.UUID, session: SessionDep
) -> RollbackPreviewOut:
    """Reversible and irreversible items of the Batch, before confirmation (Req 8.5)."""
    batch = _batch(session, principal, job_id, batch_id)
    preview = RollbackService().preview(session, batch.id)
    ordered = preview.irreversible + preview.reversible
    return RollbackPreviewOut(
        batch_id=batch.id,
        total=len(preview.items),
        reversible=len(preview.reversible),
        irreversible=len(preview.irreversible),
        reasons=preview.reasons(),
        items=[
            RollbackItemOut(
                item_id=p.item_id,
                source_path=p.source_path,
                reversible=p.reversible,
                reasons=list(p.reasons),
            )
            for p in ordered[:PREVIEW_ITEMS]
        ],
    )


@router.post("", status_code=202)
def request_rollback(
    principal: Writer,
    job_id: uuid.UUID,
    batch_id: uuid.UUID,
    body: RollbackRequest,
    session: SessionDep,
    dispatcher: DispatcherDep,
) -> RollbackRunOut:
    """Roll back the Batch after confirmation: delete what it created, restore what it
    overwrote, remove the permissions it applied (Req 8.2, 8.3)."""
    batch = _batch(session, principal, job_id, batch_id)
    job = job_or_404(session, principal, job_id)
    if batch.status is BatchStatus.ROLLED_BACK:
        raise _conflict("BATCH_ROLLED_BACK", "errors.rollback.already_rolled_back", batch_id)
    if job.status in _ACTIVE_JOB:
        raise _conflict("JOB_ACTIVE", "errors.rollback.job_active", batch_id)
    open_run = session.scalar(
        select(RollbackRun.id).where(
            RollbackRun.batch_id == batch_id, RollbackRun.status.in_(_OPEN_RUNS)
        )
    )
    if open_run is not None:
        raise _conflict("ROLLBACK_IN_PROGRESS", "errors.rollback.in_progress", batch_id)
    preview = RollbackService().preview(session, batch_id)
    run = RollbackRun(
        tenant_id=principal.tenant_id,
        job_id=job_id,
        batch_id=batch_id,
        status=RollbackStatus.REQUESTED,
        requested_by=principal.email,
        reversible=len(preview.reversible),
        irreversible=len(preview.irreversible),
        reversed=0,
        failed=0,
        items_json=[],
    )
    session.add(run)
    session.flush()
    AuditLog(session).record(
        "batch.rollback_requested",
        principal.email,
        tenant_id=principal.tenant_id,
        job_id=str(job_id),
        batch_id=str(batch_id),
        rollback_id=str(run.id),
        reversible=run.reversible,
        irreversible=run.irreversible,
    )
    session.commit()
    try:
        dispatcher.rollback_batch(run.id)
    except Exception as exc:
        _log.error("rollback_enqueue_failed", rollback_id=str(run.id), error=type(exc).__name__)
        session.execute(
            update(RollbackRun)
            .where(RollbackRun.id == run.id, RollbackRun.status == RollbackStatus.REQUESTED)
            .values(status=RollbackStatus.FAILED, error="enqueue_failed")
            .execution_options(synchronize_session=False)
        )
        session.commit()
        raise AppError(
            "DISPATCH_UNAVAILABLE", "errors.job.dispatch_unavailable", status_code=503
        ) from None
    session.refresh(run)
    return _run_out(run)


@router.get("/report")
def get_rollback_report(
    principal: ReportReader, job_id: uuid.UUID, batch_id: uuid.UUID, session: SessionDep
) -> RollbackRunOut:
    """The latest rollback of the Batch with its per-item report (Req 8.4)."""
    _batch(session, principal, job_id, batch_id)
    run = session.scalar(
        select(RollbackRun)
        .where(RollbackRun.batch_id == batch_id, RollbackRun.tenant_id == principal.tenant_id)
        .order_by(RollbackRun.requested_at.desc(), RollbackRun.id)
        .limit(1)
    )
    if run is None:
        raise AppError("ROLLBACK_NOT_FOUND", "errors.rollback.not_found", status_code=404)
    return _run_out(run)
