"""Report_Service: job summaries, item reports, assessment and validation reports (Req 11-13).

All aggregates come from SQL over ``migration_items`` (and ``permission_results`` for the
permission actions of each item), so a summary always equals the sum of its item records
(Property 26). :func:`export` renders any report as CSV (lossless) or PDF.

Job summary (Req 12.1): item counts by status, bytes transferred (items ``done``), total
bytes, duration (``started_at`` to ``finished_at``, or to now while running), throughput in
bytes and items per second, and failures by error code.

Item report (Req 12.2): source path, destination path, status, error code, and the applied
permission actions (``principal:outcome[:dest_role]`` joined with ``;``), plus the
FeatureFallback actions recorded on the item.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ocm.audit import canonical_json
from ocm.db.compliance import (
    CostEstimate,
    Report,
    ReportKind,
    ReportStatus,
    ValidationResult,
    ValidationRun,
)
from ocm.db.models import ItemStatus, JobStatus, MigrationItem, MigrationJob, Tenant
from ocm.db.permissions import PermissionRecord
from ocm.reports.assessment import report_tables
from ocm.reports.export import (
    CSV_MEDIA_TYPE,
    PDF_MEDIA_TYPE,
    PdfSection,
    render_pdf,
    to_csv,
)

__all__ = [
    "ITEM_COLUMNS",
    "VALIDATION_COLUMNS",
    "ExportFormat",
    "Rendered",
    "assessment_export",
    "item_rows",
    "job_export",
    "job_summary",
    "latest_report",
    "report_digest",
    "validation_export",
    "validation_rows",
]

ExportFormat = Literal["csv", "pdf"]
ITEM_COLUMNS: Final = (
    "source_path",
    "dest_path",
    "type",
    "size",
    "status",
    "error_code",
    "permission_actions",
    "fallbacks",
)
VALIDATION_COLUMNS: Final = ("source_path", "dest_path", "outcome", "reason", "requeued")
SUMMARY_COLUMNS: Final = ("metric", "value")
_ENDED: Final = frozenset({JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED})


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def report_digest(data: Any) -> str:
    """SHA-256 of the canonical JSON of a stored report."""
    return hashlib.sha256(canonical_json(data).encode("utf-8")).hexdigest()


def job_summary(
    session: Session, job: MigrationJob, *, now: datetime | None = None
) -> dict[str, Any]:
    rows = session.execute(
        select(MigrationItem.status, func.count(), func.coalesce(func.sum(MigrationItem.size), 0))
        .where(MigrationItem.job_id == job.id, MigrationItem.tenant_id == job.tenant_id)
        .group_by(MigrationItem.status)
    ).all()
    counts = {s.value: 0 for s in ItemStatus}
    sizes = {s.value: 0 for s in ItemStatus}
    for status, count, size in rows:
        counts[ItemStatus(status).value] = int(count)
        sizes[ItemStatus(status).value] = int(size)
    errors = session.execute(
        select(MigrationItem.error_code, func.count())
        .where(
            MigrationItem.job_id == job.id,
            MigrationItem.tenant_id == job.tenant_id,
            MigrationItem.status == ItemStatus.FAILED,
        )
        .group_by(MigrationItem.error_code)
    ).all()
    duration: float | None = None
    # A job that ended without a recorded finish (cancelled) has no known duration.
    if job.started_at is not None and (job.finished_at is not None or job.status not in _ENDED):
        end = _aware(job.finished_at or now or datetime.now(UTC))
        duration = max((end - _aware(job.started_at)).total_seconds(), 0.0)
    transferred = sizes[ItemStatus.DONE.value]
    done = counts[ItemStatus.DONE.value]
    return {
        "job_id": str(job.id),
        "status": job.status.value,
        "counts": counts,
        "total_items": sum(counts.values()),
        "bytes_total": sum(sizes.values()),
        "bytes_transferred": transferred,
        "duration_s": duration,
        "throughput_bytes_per_s": transferred / duration if duration else None,
        "throughput_items_per_s": done / duration if duration else None,
        "errors_by_code": {str(code or "UNKNOWN"): int(n) for code, n in errors},
        "started_at": job.started_at.isoformat() if job.started_at else None,
        "finished_at": job.finished_at.isoformat() if job.finished_at else None,
    }


def _permission_actions(
    session: Session, job: MigrationJob, item_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, str]:
    actions: dict[uuid.UUID, list[str]] = {}
    if not item_ids:
        return {}
    for item_id, principal, outcome, dest_role in session.execute(
        select(
            PermissionRecord.item_id,
            PermissionRecord.principal,
            PermissionRecord.outcome,
            PermissionRecord.dest_role,
        )
        .where(PermissionRecord.job_id == job.id, PermissionRecord.item_id.in_(item_ids))
        .order_by(PermissionRecord.item_id, PermissionRecord.principal, PermissionRecord.id)
    ):
        text = f"{principal}:{outcome.value}" + (f":{dest_role}" if dest_role else "")
        actions.setdefault(item_id, []).append(text)
    return {k: ";".join(v) for k, v in actions.items()}


def item_rows(
    session: Session,
    job: MigrationJob,
    *,
    limit: int | None = None,
    offset: int = 0,
    status: ItemStatus | None = None,
    page_size: int = 1000,
) -> Iterator[dict[str, Any]]:
    """Item-level report rows ordered by source path (then id)."""
    stmt = select(MigrationItem).where(
        MigrationItem.job_id == job.id, MigrationItem.tenant_id == job.tenant_id
    )
    if status is not None:
        stmt = stmt.where(MigrationItem.status == status)
    stmt = stmt.order_by(MigrationItem.source_path, MigrationItem.id)
    remaining = limit
    position = offset
    while remaining is None or remaining > 0:
        size = page_size if remaining is None else min(page_size, remaining)
        page = list(session.scalars(stmt.offset(position).limit(size)))
        if not page:
            return
        actions = _permission_actions(session, job, [i.id for i in page])
        for item in page:
            fallbacks = ";".join(
                f"{f.get('feature')}:{f.get('action')}" for f in item.fallbacks_json or []
            )
            yield {
                "item_id": str(item.id),
                "source_path": item.source_path,
                "dest_path": item.dest_path,
                "type": item.type,
                "size": item.size,
                "status": item.status.value,
                "error_code": item.error_code,
                "permission_actions": actions.get(item.id, ""),
                "fallbacks": fallbacks,
            }
        position += len(page)
        if remaining is not None:
            remaining -= len(page)
        if len(page) < size:
            return


def count_items(session: Session, job: MigrationJob, status: ItemStatus | None = None) -> int:
    stmt = select(func.count()).select_from(MigrationItem).where(MigrationItem.job_id == job.id)
    if status is not None:
        stmt = stmt.where(MigrationItem.status == status)
    return session.scalar(stmt) or 0


@dataclass(frozen=True, slots=True)
class Rendered:
    content: bytes
    media_type: str
    filename: str


def _summary_facts(summary: dict[str, Any]) -> dict[str, object]:
    facts: dict[str, object] = {
        k: v for k, v in summary.items() if k not in ("counts", "errors_by_code")
    }
    facts.update({f"count.{k}": v for k, v in summary["counts"].items()})
    facts.update({f"error.{k}": v for k, v in summary["errors_by_code"].items()})
    return facts


def _branded(session: Session | None, tenant_id: uuid.UUID, title: str) -> str:
    tenant = session.get(Tenant, tenant_id) if session else None
    if tenant and tenant.branding_name:
        return f"{tenant.branding_name} - {title}"
    return title


def job_export(
    session: Session,
    job: MigrationJob,
    fmt: ExportFormat,
    kind: Literal["summary", "items"],
    estimate: CostEstimate | None = None,
) -> Rendered:
    """Job summary or item report as CSV or PDF (Req 12.3, 25.4)."""
    summary = job_summary(session, job)
    facts = _summary_facts(summary)
    if estimate is not None:
        facts.update(_estimate_facts(estimate))
    base = f"job-{job.id}-{kind}"
    if fmt == "csv":
        if kind == "summary":
            text = to_csv(SUMMARY_COLUMNS, facts.items())
        else:
            rows = ([r[c] for c in ITEM_COLUMNS] for r in item_rows(session, job))
            text = to_csv(ITEM_COLUMNS, rows)
        return Rendered(text.encode("utf-8"), CSV_MEDIA_TYPE, f"{base}.csv")
    sections = [PdfSection("Summary", facts)]
    if kind == "items":
        rows_list = [[r[c] for c in ITEM_COLUMNS] for r in item_rows(session, job)]
        sections.append(PdfSection("Items", columns=ITEM_COLUMNS, rows=rows_list))
    pdf = render_pdf(_branded(session, job.tenant_id, f"Migration job {job.id}"), sections)
    return Rendered(pdf, PDF_MEDIA_TYPE, f"{base}.pdf")


def _estimate_facts(estimate: CostEstimate) -> dict[str, object]:
    return {
        "estimate.duration_s": estimate.duration_s,
        "estimate.compute_hours": estimate.compute_hours,
        "estimate.egress_bytes": estimate.egress_bytes,
        "estimate.cost": estimate.cost,
        "actual.duration_s": estimate.actual_duration_s,
        "actual.compute_hours": estimate.actual_compute_hours,
        "actual.egress_bytes": estimate.actual_egress_bytes,
        "actual.cost": estimate.actual_cost,
        "currency": estimate.currency,
    }


# ----- assessment ---------------------------------------------------------------------


def latest_report(session: Session, job: MigrationJob, kind: ReportKind) -> Report | None:
    return session.scalar(
        select(Report)
        .where(Report.job_id == job.id, Report.tenant_id == job.tenant_id, Report.kind == kind)
        .order_by(Report.created_at.desc(), Report.id.desc())
        .limit(1)
    )


_ASSESSMENT_TOTALS: Final = ("total_items", "total_bytes", "total_versions", "items_with_versions")


def assessment_export(
    report: Report, fmt: ExportFormat, session: Session | None = None
) -> Rendered:
    """CSV: one long table with a ``section`` column; PDF: one table per section."""
    data = report.data_json or {}
    tables = report_tables(data) if report.status is ReportStatus.COMPLETED else []
    base = f"assessment-{report.job_id}"
    totals = {k: data.get(k) for k in (*_ASSESSMENT_TOTALS, "dest_quota_free")}
    if fmt == "csv":
        columns: list[str] = ["section", "metric", "value"]
        for _, cols, _ in tables:
            columns += [c for c in cols if c not in columns]
        width = len(columns)
        rows: list[list[object]] = [
            ["totals", k, v, *([None] * (width - 3))] for k, v in totals.items()
        ]
        for section, cols, table_rows in tables:
            for values in table_rows:
                by_col = dict(zip(cols, values, strict=True))
                rows.append([section, *(by_col.get(c) for c in columns[1:])])
        return Rendered(to_csv(columns, rows).encode("utf-8"), CSV_MEDIA_TYPE, f"{base}.csv")
    sections = [PdfSection("Totals", totals)]
    sections += [PdfSection(section, columns=cols, rows=rows) for section, cols, rows in tables]
    return Rendered(
        render_pdf(
            _branded(session, report.tenant_id, f"Assessment of job {report.job_id}"), sections
        ),
        PDF_MEDIA_TYPE,
        f"{base}.pdf",
    )


# ----- validation ---------------------------------------------------------------------


def latest_validation(session: Session, job: MigrationJob) -> ValidationRun | None:
    return session.scalar(
        select(ValidationRun)
        .where(ValidationRun.job_id == job.id, ValidationRun.tenant_id == job.tenant_id)
        .order_by(ValidationRun.created_at.desc(), ValidationRun.id.desc())
        .limit(1)
    )


def validation_rows(
    session: Session, run: ValidationRun, *, limit: int | None = None
) -> list[dict[str, Any]]:
    stmt = (
        select(ValidationResult, MigrationItem.source_path, MigrationItem.dest_path)
        .join(MigrationItem, MigrationItem.id == ValidationResult.item_id)
        .where(ValidationResult.run_id == run.id)
        .order_by(ValidationResult.outcome.desc(), MigrationItem.source_path, ValidationResult.id)
    )
    if limit is not None:
        stmt = stmt.limit(limit)
    return [
        {
            "item_id": str(result.item_id),
            "source_path": source_path,
            "dest_path": dest_path,
            "outcome": result.outcome.value,
            "reason": result.reason,
            "requeued": result.requeued,
            "details": result.details_json,
        }
        for result, source_path, dest_path in session.execute(stmt)
    ]


def validation_export(session: Session, run: ValidationRun, fmt: ExportFormat) -> Rendered:
    rows = [[r[c] for c in VALIDATION_COLUMNS] for r in validation_rows(session, run)]
    base = f"validation-{run.job_id}"
    if fmt == "csv":
        return Rendered(
            to_csv(VALIDATION_COLUMNS, rows).encode("utf-8"), CSV_MEDIA_TYPE, f"{base}.csv"
        )
    facts: dict[str, object] = {
        "status": run.status.value,
        "matched": run.matched,
        "mismatched": run.mismatched,
        "missing": run.missing,
        "requeued": run.requeued,
        **{f"scope.{k}": v for k, v in (run.summary_json or {}).items()},
    }
    sections = [
        PdfSection("Summary", facts),
        PdfSection("Items", columns=VALIDATION_COLUMNS, rows=rows),
    ]
    return Rendered(
        render_pdf(_branded(session, run.tenant_id, f"Validation of job {run.job_id}"), sections),
        PDF_MEDIA_TYPE,
        f"{base}.pdf",
    )
