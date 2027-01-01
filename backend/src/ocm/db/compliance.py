"""Phase 6 models: reports, validation, cost estimates, and residency (Req 11-14, 25).

- :class:`Report` (Req 11, 12): a generated report (assessment, validation, ...) stored as
  JSON in ``data_json`` and rendered to CSV or PDF on download; ``digest`` is the SHA-256 of
  the canonical JSON, so a downloaded report can be matched to the stored one.
- :class:`ValidationRun` and :class:`ValidationResult` (Req 13): one post-migration
  validation of a job (or Batch) and the per-item outcome ``matched | mismatched | missing``.
- :class:`CostEstimate` (Req 25.2-25.4): the Cost_Estimator output for a job (``plan_id``
  is set once Migration_Plans exist) with the actuals recorded when the job completes.
- :class:`ResidencyPolicy` (Req 14.1, 14.2): the regions a Tenant's jobs and LLM requests
  may use. At most one per Tenant; no row means no restriction.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from ocm.db.base import Base
from ocm.db.models import TenantScoped, _enum
from ocm.db.types import JSONType, TextArray

__all__ = [
    "CostEstimate",
    "Report",
    "ReportKind",
    "ReportStatus",
    "ResidencyPolicy",
    "ValidationOutcome",
    "ValidationResult",
    "ValidationRun",
]


class ReportKind(enum.StrEnum):
    ASSESSMENT = "assessment"
    JOB = "job"
    ITEM = "item"
    VALIDATION = "validation"
    PERMISSION = "permission"
    ROLLBACK = "rollback"
    USAGE = "usage"


class ReportStatus(enum.StrEnum):
    REQUESTED = "requested"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class ValidationOutcome(enum.StrEnum):
    MATCHED = "matched"
    MISMATCHED = "mismatched"
    MISSING = "missing"


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


def _job_fk() -> Mapped[uuid.UUID]:
    return mapped_column(ForeignKey("migration_jobs.id", ondelete="CASCADE"), index=True)


class Report(TenantScoped, Base):
    __tablename__ = "reports"
    __table_args__ = (Index("ix_reports_job_id_kind", "job_id", "kind"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("migration_jobs.id", ondelete="CASCADE"))
    kind: Mapped[ReportKind] = mapped_column(_enum(ReportKind, "report_kind"))
    status: Mapped[ReportStatus] = mapped_column(
        _enum(ReportStatus, "report_status"), default=ReportStatus.REQUESTED
    )
    data_json: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    # Reserved for reports written to object storage; reports are rendered from data_json.
    file_uri: Mapped[str | None] = mapped_column(Text)
    digest: Mapped[str | None] = mapped_column(String(64))
    requested_by: Mapped[str] = mapped_column(String(320))
    error: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = _created_at()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ValidationRun(TenantScoped, Base):
    __tablename__ = "validation_runs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = _job_fk()
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("batches.id", ondelete="SET NULL"), index=True
    )
    status: Mapped[ReportStatus] = mapped_column(
        _enum(ReportStatus, "validation_status"), default=ReportStatus.REQUESTED
    )
    requested_by: Mapped[str] = mapped_column(String(320))
    matched: Mapped[int] = mapped_column(Integer, default=0)
    mismatched: Mapped[int] = mapped_column(Integer, default=0)
    missing: Mapped[int] = mapped_column(Integer, default=0)
    requeued: Mapped[int] = mapped_column(Integer, default=0)
    # Scope-level comparison (Req 13.1): counts, bytes, and folder structure on each side.
    summary_json: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    error: Mapped[str | None] = mapped_column(String(64))
    created_at: Mapped[datetime] = _created_at()
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ValidationResult(TenantScoped, Base):
    __tablename__ = "validation_results"
    __table_args__ = (Index("ix_validation_results_run_id_outcome", "run_id", "outcome"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    run_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("validation_runs.id", ondelete="CASCADE"))
    job_id: Mapped[uuid.UUID] = _job_fk()
    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("migration_items.id", ondelete="CASCADE"), index=True
    )
    outcome: Mapped[ValidationOutcome] = mapped_column(
        _enum(ValidationOutcome, "validation_outcome")
    )
    # Comma-separated reason codes, e.g. "size,hash" or "permissions".
    reason: Mapped[str | None] = mapped_column(String(200))
    # Permission differences (Req 13.3) and expected/actual values; never Content.
    details_json: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    requeued: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = _created_at()


class CostEstimate(TenantScoped, Base):
    __tablename__ = "cost_estimates"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = _job_fk()
    plan_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("migration_plans.id", ondelete="SET NULL"), index=True
    )
    inputs_json: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    duration_s: Mapped[float] = mapped_column(Float)
    compute_hours: Mapped[float] = mapped_column(Float)
    egress_bytes: Mapped[int] = mapped_column(BigInteger)
    currency: Mapped[str | None] = mapped_column(String(3))
    compute_price: Mapped[float | None] = mapped_column(Float)  # per worker hour
    egress_price: Mapped[float | None] = mapped_column(Float)  # per GB (10^9 bytes)
    cost: Mapped[float | None] = mapped_column(Float)
    actual_duration_s: Mapped[float | None] = mapped_column(Float)
    actual_compute_hours: Mapped[float | None] = mapped_column(Float)
    actual_egress_bytes: Mapped[int | None] = mapped_column(BigInteger)
    actual_cost: Mapped[float | None] = mapped_column(Float)
    actual_recorded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = _created_at()


class ResidencyPolicy(TenantScoped, Base):
    __tablename__ = "residency_policies"
    __table_args__ = (UniqueConstraint("tenant_id", name="uq_residency_policies_tenant_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    allowed_regions: Mapped[list[str]] = mapped_column(TextArray, default=list)
    updated_by: Mapped[str] = mapped_column(String(320))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
