"""Request and response schemas of the Phase 6 routes (reports, validation, cost, audit,
residency). Request bodies forbid unknown fields, like :mod:`ocm.api.schemas`."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Any

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator

from ocm.db.compliance import ReportKind, ReportStatus, ValidationOutcome
from ocm.db.models import ItemStatus

__all__ = [
    "AuditEntryOut",
    "CostEstimateOut",
    "EstimateRequest",
    "ItemReportRow",
    "ReportOut",
    "ResidencyOut",
    "ResidencyPut",
    "ValidationItemOut",
    "ValidationRequest",
    "ValidationRunOut",
]

Region = Annotated[
    str, StringConstraints(pattern=r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$", max_length=64)
]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ReportOut(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID
    kind: ReportKind
    status: ReportStatus
    digest: str | None = Field(description="SHA-256 of the canonical JSON of ``data``.")
    requested_by: str
    created_at: datetime
    finished_at: datetime | None
    error: str | None
    data: dict[str, JsonValue] | None


class ItemReportRow(BaseModel):
    item_id: uuid.UUID
    source_path: str
    dest_path: str | None
    type: str
    size: int | None
    status: ItemStatus
    error_code: str | None
    permission_actions: str = Field(
        description="``principal:outcome[:dest_role]`` entries joined with ``;``."
    )
    fallbacks: str = Field(description="``feature:action`` entries joined with ``;``.")


class ValidationRequest(_Body):
    batch_id: uuid.UUID | None = Field(
        default=None, description="Validate one Batch instead of the whole job."
    )


class ValidationItemOut(BaseModel):
    item_id: uuid.UUID
    source_path: str
    dest_path: str | None
    outcome: ValidationOutcome
    reason: str | None
    requeued: bool
    details: dict[str, JsonValue] | None


class ValidationRunOut(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID
    batch_id: uuid.UUID | None
    status: ReportStatus
    requested_by: str
    matched: int
    mismatched: int
    missing: int
    requeued: int
    summary: dict[str, int]
    created_at: datetime
    finished_at: datetime | None
    error: str | None
    items: list[ValidationItemOut] = Field(
        description="Mismatched and missing items first; at most 500 (the CSV has all)."
    )


class EstimateRequest(_Body):
    compute_price: float | None = Field(
        default=None, ge=0, le=1e6, description="Price per worker hour."
    )
    egress_price: float | None = Field(
        default=None, ge=0, le=1e6, description="Price per GB (10^9 bytes) of egress."
    )
    currency: Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")] | None = None
    workers: int | None = Field(
        default=None, ge=1, le=1000, description="Default: the job's concurrency maximum."
    )
    egress_billed: bool = Field(
        default=True, description="Whether the source provider bills egress."
    )


class CostEstimateOut(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID
    plan_id: uuid.UUID | None
    inputs: dict[str, JsonValue]
    duration_s: float
    compute_hours: float
    egress_bytes: int
    currency: str | None
    compute_price: float | None
    egress_price: float | None
    cost: float | None
    actual_duration_s: float | None
    actual_compute_hours: float | None
    actual_egress_bytes: int | None
    actual_cost: float | None
    actual_recorded_at: datetime | None
    created_by: str
    created_at: datetime


class AuditEntryOut(BaseModel):
    id: int
    ts: datetime
    actor: str
    action: str
    details: dict[str, Any]
    prev_hash: str | None
    entry_hash: str


class ResidencyPut(_Body):
    enabled: bool = Field(description="False removes the policy (no restriction).")
    allowed_regions: list[Region] = Field(default=[], max_length=32)

    @model_validator(mode="after")
    def _check(self) -> ResidencyPut:
        if self.enabled and not self.allowed_regions:
            raise ValueError("an enabled Residency_Policy needs at least one region")
        if len(set(self.allowed_regions)) != len(self.allowed_regions):
            raise ValueError("allowed_regions must not repeat a region")
        return self


class ResidencyOut(BaseModel):
    enabled: bool
    allowed_regions: list[str]
    worker_regions: list[str] = Field(description="Regions with a live worker right now.")
    updated_by: str | None
    updated_at: datetime | None
