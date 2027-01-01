"""Phase 6 job routes: assessment, item report and exports, validation, cost estimate.

- ``POST /jobs/{job_id}/assessment`` requests an Assessment_Report; a worker builds it from
  source metadata only (Req 11.1). ``GET`` returns the latest one as JSON, CSV, or PDF
  (``?format=``, Req 11.7).
- ``GET /jobs/{job_id}/report/items`` pages the item-level report (Req 12.2);
  ``GET /jobs/{job_id}/report/export?kind=summary|items&format=csv|pdf`` downloads the job
  summary (with the cost estimate next to the actuals, Req 25.4) or the item report
  (Req 12.3).
- ``POST /jobs/{job_id}/validation`` requests a post-migration validation (Req 13.1);
  ``GET`` returns the latest validation report (Req 13.5) as JSON, CSV, or PDF.
- ``POST /jobs/{job_id}/estimate`` runs the Cost_Estimator (Req 25.2, 25.3) and stores the
  result; ``GET`` returns the latest estimate with the actuals once the job has finished.

Every ``POST`` writes one Audit_Log entry in the request's transaction.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Any, Final, Literal

import structlog
from fastapi import APIRouter, Query
from fastapi.responses import Response
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ocm.api.deps import DispatcherDep, PageDep, job_or_404
from ocm.api.report_schemas import (
    CostEstimateOut,
    EstimateRequest,
    ItemReportRow,
    ReportOut,
    ValidationItemOut,
    ValidationRequest,
    ValidationRunOut,
)
from ocm.api.schemas import Page
from ocm.audit import AuditLog
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.cost import CostEstimator, EstimateInputs, historical_throughput, record_actuals
from ocm.db.compliance import (
    CostEstimate,
    Report,
    ReportKind,
    ReportStatus,
    ValidationRun,
)
from ocm.db.models import Batch, ConnectorInstance, ItemStatus, MigrationItem, MigrationJob
from ocm.errors import AppError
from ocm.reports.service import (
    Rendered,
    assessment_export,
    count_items,
    item_rows,
    job_export,
    latest_report,
    latest_validation,
    validation_export,
    validation_rows,
)

__all__ = ["router"]

_log = structlog.get_logger(__name__)

router = APIRouter(prefix="/jobs/{job_id}", tags=["reports"])

Reader = Annotated[Principal, requires(Permission.REPORTS_READ)]
Writer = Annotated[Principal, requires(Permission.JOBS_WRITE)]
JsonOrFile = Literal["json", "csv", "pdf"]
FileFormat = Literal["csv", "pdf"]
VALIDATION_ITEMS: Final = 500
_FILE_RESPONSES: Final[dict[int | str, dict[str, Any]]] = {
    200: {
        "content": {
            "text/csv": {"schema": {"type": "string"}},
            "application/pdf": {"schema": {"type": "string", "format": "binary"}},
        }
    }
}
_OPEN: Final = (ReportStatus.REQUESTED, ReportStatus.RUNNING)


def _file(rendered: Rendered) -> Response:
    return Response(
        rendered.content,
        media_type=rendered.media_type,
        headers={
            "Content-Disposition": f'attachment; filename="{rendered.filename}"',
            "Cache-Control": "no-store",
        },
    )


def _unavailable(session: Session, row: Report | ValidationRun) -> AppError:
    row.status = ReportStatus.FAILED
    row.error = "enqueue_failed"
    session.commit()
    return AppError("DISPATCH_UNAVAILABLE", "errors.job.dispatch_unavailable", status_code=503)


# ----- assessment ---------------------------------------------------------------------


def _report_out(report: Report) -> ReportOut:
    return ReportOut(
        id=report.id,
        job_id=report.job_id,
        kind=report.kind,
        status=report.status,
        digest=report.digest,
        requested_by=report.requested_by,
        created_at=report.created_at,
        finished_at=report.finished_at,
        error=report.error,
        data=report.data_json,
    )


@router.post("/assessment", status_code=202)
def request_assessment(
    principal: Writer, job_id: uuid.UUID, session: SessionDep, dispatcher: DispatcherDep
) -> ReportOut:
    """Build an Assessment_Report of the job's source scope (Req 11.1-11.6)."""
    job = job_or_404(session, principal, job_id)
    report = Report(
        tenant_id=principal.tenant_id,
        job_id=job.id,
        kind=ReportKind.ASSESSMENT,
        status=ReportStatus.REQUESTED,
        requested_by=principal.email,
    )
    session.add(report)
    session.flush()
    AuditLog(session).record(
        "assessment.requested",
        principal.email,
        tenant_id=principal.tenant_id,
        job_id=str(job_id),
        report_id=str(report.id),
    )
    session.commit()
    try:
        dispatcher.assess_job(report.id)
    except Exception as exc:
        _log.error("assessment_enqueue_failed", report_id=str(report.id), error=type(exc).__name__)
        raise _unavailable(session, report) from None
    session.refresh(report)
    return _report_out(report)


@router.get("/assessment", responses=_FILE_RESPONSES)
def get_assessment(
    principal: Reader,
    job_id: uuid.UUID,
    session: SessionDep,
    format: Annotated[JsonOrFile, Query()] = "json",
) -> ReportOut:
    """The latest Assessment_Report as JSON, CSV, or PDF (Req 11.7)."""
    job = job_or_404(session, principal, job_id)
    report = latest_report(session, job, ReportKind.ASSESSMENT)
    if report is None:
        raise AppError(
            "ASSESSMENT_NOT_FOUND", "errors.report.assessment_not_found", status_code=404
        )
    if format == "json":
        return _report_out(report)
    if report.status is not ReportStatus.COMPLETED:
        raise AppError(
            "REPORT_NOT_READY",
            "errors.report.not_ready",
            status_code=409,
            details={"status": report.status.value},
        )
    return _file(assessment_export(report, format, session))  # type: ignore[return-value]


# ----- job and item reports -----------------------------------------------------------


@router.get("/report/items")
def list_item_report(
    principal: Reader,
    job_id: uuid.UUID,
    session: SessionDep,
    page: PageDep,
    status: ItemStatus | None = None,
) -> Page[ItemReportRow]:
    """Item-level report: paths, status, error code, permission actions (Req 12.2)."""
    job = job_or_404(session, principal, job_id)
    rows = item_rows(session, job, limit=page.limit, offset=page.offset, status=status)
    return Page[ItemReportRow](
        items=[ItemReportRow.model_validate(r) for r in rows],
        total=count_items(session, job, status),
        limit=page.limit,
        offset=page.offset,
    )


def _latest_estimate(session: Session, job: MigrationJob) -> CostEstimate | None:
    return session.scalar(
        select(CostEstimate)
        .where(CostEstimate.job_id == job.id, CostEstimate.tenant_id == job.tenant_id)
        .order_by(CostEstimate.created_at.desc(), CostEstimate.id.desc())
        .limit(1)
    )


@router.get("/report/export", response_class=Response, responses=_FILE_RESPONSES)
def export_job_report(
    principal: Reader,
    job_id: uuid.UUID,
    session: SessionDep,
    kind: Literal["summary", "items"] = "summary",
    format: Annotated[FileFormat, Query()] = "csv",
) -> Response:
    """Job summary or item report as CSV or PDF (Req 12.3)."""
    job = job_or_404(session, principal, job_id)
    return _file(job_export(session, job, format, kind, _latest_estimate(session, job)))


# ----- validation ---------------------------------------------------------------------


def _validation_out(session: Session, run: ValidationRun) -> ValidationRunOut:
    return ValidationRunOut(
        id=run.id,
        job_id=run.job_id,
        batch_id=run.batch_id,
        status=run.status,
        requested_by=run.requested_by,
        matched=run.matched,
        mismatched=run.mismatched,
        missing=run.missing,
        requeued=run.requeued,
        summary={k: int(v) for k, v in (run.summary_json or {}).items()},
        created_at=run.created_at,
        finished_at=run.finished_at,
        error=run.error,
        items=[
            ValidationItemOut.model_validate(r)
            for r in validation_rows(session, run, limit=VALIDATION_ITEMS)
        ],
    )


@router.post("/validation", status_code=202)
def request_validation(
    principal: Writer,
    job_id: uuid.UUID,
    body: ValidationRequest,
    session: SessionDep,
    dispatcher: DispatcherDep,
) -> ValidationRunOut:
    """Compare the destination with the migrated scope (Req 13.1-13.4)."""
    job = job_or_404(session, principal, job_id)
    if body.batch_id is not None:
        batch = session.scalar(
            select(Batch.id).where(Batch.id == body.batch_id, Batch.job_id == job.id)
        )
        if batch is None:
            raise AppError("BATCH_NOT_FOUND", "errors.batch_not_found", status_code=404)
    open_run = session.scalar(
        select(ValidationRun.id).where(
            ValidationRun.job_id == job.id, ValidationRun.status.in_(_OPEN)
        )
    )
    if open_run is not None:
        raise AppError(
            "VALIDATION_IN_PROGRESS",
            "errors.validation.in_progress",
            status_code=409,
            details={"validation_id": str(open_run)},
        )
    run = ValidationRun(
        tenant_id=principal.tenant_id,
        job_id=job.id,
        batch_id=body.batch_id,
        status=ReportStatus.REQUESTED,
        requested_by=principal.email,
        summary_json={},
    )
    session.add(run)
    session.flush()
    AuditLog(session).record(
        "validation.requested",
        principal.email,
        tenant_id=principal.tenant_id,
        job_id=str(job_id),
        validation_id=str(run.id),
        batch_id=None if body.batch_id is None else str(body.batch_id),
    )
    session.commit()
    try:
        dispatcher.validate_job(run.id)
    except Exception as exc:
        _log.error("validation_enqueue_failed", run_id=str(run.id), error=type(exc).__name__)
        raise _unavailable(session, run) from None
    session.refresh(run)
    return _validation_out(session, run)


@router.get("/validation", responses=_FILE_RESPONSES)
def get_validation(
    principal: Reader,
    job_id: uuid.UUID,
    session: SessionDep,
    format: Annotated[JsonOrFile, Query()] = "json",
) -> ValidationRunOut:
    """The latest validation report: matched, mismatched, missing, re-queued (Req 13.5)."""
    job = job_or_404(session, principal, job_id)
    run = latest_validation(session, job)
    if run is None:
        raise AppError("VALIDATION_NOT_FOUND", "errors.validation.not_found", status_code=404)
    if format == "json":
        return _validation_out(session, run)
    return _file(validation_export(session, run, format))  # type: ignore[return-value]


# ----- cost estimate ------------------------------------------------------------------


def _estimate_out(row: CostEstimate) -> CostEstimateOut:
    return CostEstimateOut(
        id=row.id,
        job_id=row.job_id,
        plan_id=row.plan_id,
        inputs=row.inputs_json,
        duration_s=row.duration_s,
        compute_hours=row.compute_hours,
        egress_bytes=row.egress_bytes,
        currency=row.currency,
        compute_price=row.compute_price,
        egress_price=row.egress_price,
        cost=row.cost,
        actual_duration_s=row.actual_duration_s,
        actual_compute_hours=row.actual_compute_hours,
        actual_egress_bytes=row.actual_egress_bytes,
        actual_cost=row.actual_cost,
        actual_recorded_at=row.actual_recorded_at,
        created_by=row.created_by,
        created_at=row.created_at,
    )


def _plan_size(session: Session, job: MigrationJob) -> tuple[int, int, str]:
    """Bytes and items to migrate: enumerated items, else the latest assessment."""
    total_bytes, total_items = session.execute(
        select(func.coalesce(func.sum(MigrationItem.size), 0), func.count()).where(
            MigrationItem.job_id == job.id, MigrationItem.status != ItemStatus.SKIPPED
        )
    ).one()
    if total_items:
        return int(total_bytes), int(total_items), "items"
    report = latest_report(session, job, ReportKind.ASSESSMENT)
    if report is not None and report.status is ReportStatus.COMPLETED and report.data_json:
        data = report.data_json
        return int(data.get("total_bytes", 0)), int(data.get("total_items", 0)), "assessment"
    raise AppError(
        "ESTIMATE_NEEDS_SIZE",
        "errors.estimate.needs_size",
        status_code=409,
        details={"job_id": str(job.id)},
    )


@router.post("/estimate", status_code=201)
def create_estimate(
    principal: Writer, job_id: uuid.UUID, body: EstimateRequest, session: SessionDep
) -> CostEstimateOut:
    """Estimated duration, worker hours, egress, and cost (Req 25.2, 25.3)."""
    job = job_or_404(session, principal, job_id)
    total_bytes, total_items, basis = _plan_size(session, job)
    source_type = session.scalar(
        select(ConnectorInstance.type).where(ConnectorInstance.id == job.source_conn)
    )
    throughput = historical_throughput(session, source_type or "")
    inputs = EstimateInputs(
        total_bytes=total_bytes,
        total_items=total_items,
        workers=body.workers or max(job.concurrency_max, 1),
        throughput_max=max(job.concurrency_max, 1),
        throughput=throughput,
        egress_billed=body.egress_billed,
        compute_price=body.compute_price,
        egress_price=body.egress_price,
        currency=body.currency,
    )
    estimate = CostEstimator().estimate(inputs)
    row = CostEstimate(
        tenant_id=principal.tenant_id,
        job_id=job.id,
        plan_id=job.plan_id,
        inputs_json={
            "basis": basis,
            "total_bytes": total_bytes,
            "total_items": total_items,
            "workers": inputs.workers,
            "effective_workers": estimate.effective_workers,
            "throughput_max": inputs.throughput_max,
            "bytes_per_s": throughput.bytes_per_s,
            "items_per_s": throughput.items_per_s,
            "throughput_source": throughput.source,
            "egress_billed": body.egress_billed,
        },
        duration_s=estimate.duration_s,
        compute_hours=estimate.compute_hours,
        egress_bytes=estimate.egress_bytes,
        currency=body.currency,
        compute_price=body.compute_price,
        egress_price=body.egress_price,
        cost=estimate.cost,
        created_by=principal.email,
    )
    session.add(row)
    session.flush()
    AuditLog(session).record(
        "cost.estimated",
        principal.email,
        tenant_id=principal.tenant_id,
        job_id=str(job_id),
        estimate_id=str(row.id),
        duration_s=estimate.duration_s,
        cost=estimate.cost,
        currency=body.currency,
    )
    if job.finished_at is not None:
        record_actuals(session, job)
    session.commit()
    session.refresh(row)
    return _estimate_out(row)


@router.get("/estimate")
def get_estimate(principal: Reader, job_id: uuid.UUID, session: SessionDep) -> CostEstimateOut:
    """The latest estimate, with actual duration, compute hours, and egress (Req 25.4)."""
    job = job_or_404(session, principal, job_id)
    row = _latest_estimate(session, job)
    if row is None:
        raise AppError("ESTIMATE_NOT_FOUND", "errors.estimate.not_found", status_code=404)
    return _estimate_out(row)
