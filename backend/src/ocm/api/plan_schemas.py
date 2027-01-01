"""Request and response bodies of ``/api/v1/plans`` (Req 20.2, 21.7, 21.8)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ocm.db.plans import PlanOrigin, PlanStatus
from ocm.plans.actions import MAX_ACTIONS

__all__ = [
    "ApprovalOut",
    "PlanApplyOut",
    "PlanApprove",
    "PlanCreate",
    "PlanDiffOut",
    "PlanEdit",
    "PlanOut",
    "PlanProblemOut",
    "PlanValidate",
    "PlanValidationOut",
]

_HASH = r"^[0-9a-f]{64}$"


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class PlanCreate(_In):
    name: str = Field(min_length=1, max_length=200)
    origin: PlanOrigin = PlanOrigin.MANUAL
    source_ref: str | None = Field(default=None, max_length=500)
    actions: list[dict[str, Any]] = Field(max_length=MAX_ACTIONS)


class PlanEdit(_In):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    actions: list[dict[str, Any]] = Field(max_length=MAX_ACTIONS)


class PlanValidate(_In):
    actions: list[dict[str, Any]] = Field(max_length=MAX_ACTIONS)


class PlanApprove(_In):
    # The hash the approver reviewed; it must be the plan's current hash.
    plan_hash: str = Field(pattern=_HASH)


class PlanProblemOut(BaseModel):
    path: str
    message: str


class PlanValidationOut(BaseModel):
    valid: bool
    plan_hash: str | None
    actions: list[dict[str, Any]]
    errors: list[PlanProblemOut]


class ApprovalOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    plan_version: int
    plan_hash: str
    approved_by: str
    approved_at: datetime


class PlanOut(BaseModel):
    id: uuid.UUID
    lineage_id: uuid.UUID
    version: int
    name: str
    origin: PlanOrigin
    status: PlanStatus
    source_ref: str | None
    git_commit: str | None
    plan_hash: str
    actions: list[dict[str, Any]]
    destructive_actions: int
    ai_proposed_actions: int
    summary: dict[str, Any]
    estimate: dict[str, Any] | None
    approvals: list[ApprovalOut]
    # True when an approval matches the current hash, so the plan can be applied.
    approved: bool
    created_by: str
    created_at: datetime
    applied_by: str | None
    applied_at: datetime | None


class PlanDiffOut(BaseModel):
    from_plan_id: uuid.UUID | None
    from_version: int | None
    to_plan_id: uuid.UUID
    to_version: int
    added: list[dict[str, Any]]
    removed: list[dict[str, Any]]
    changed: list[dict[str, Any]]


class PlanApplyOut(BaseModel):
    plan: PlanOut
    jobs: dict[str, uuid.UUID]
    batches: list[uuid.UUID]
    schedules: list[uuid.UUID]
    mappings: int
    retried_items: int
