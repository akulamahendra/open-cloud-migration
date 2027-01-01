"""Phase 10 models: Migration_Plans and Plan_Approvals (Req 20.2, 21.7, 21.8, 29.7).

- :class:`MigrationPlan`: one version of a plan. ``actions_json`` is the list of
  PlannedActions (see :mod:`ocm.plans.actions`) and ``plan_hash`` is
  ``sha256(canonical_json(actions_json))``. Editing a plan adds a row with the same
  ``lineage_id`` and ``version + 1``; the previous row becomes ``superseded``.
- :class:`PlanApproval`: an Administrator's approval of one plan version, bound to that
  version's hash. ``PlanApplier`` applies a plan only when an approval with the current
  hash exists.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ocm.db.base import Base
from ocm.db.models import TenantScoped, _enum
from ocm.db.types import JSONType

__all__ = ["MigrationPlan", "PlanApproval", "PlanOrigin", "PlanStatus"]


class PlanOrigin(enum.StrEnum):
    WIZARD = "wizard"
    AI = "ai"
    RUNBOOK = "runbook"
    GITOPS = "gitops"
    CHAT = "chat"
    MANUAL = "manual"


class PlanStatus(enum.StrEnum):
    DRAFT = "draft"
    PENDING_APPROVAL = "pending_approval"
    APPROVED = "approved"
    APPLIED = "applied"
    SUPERSEDED = "superseded"


class MigrationPlan(TenantScoped, Base):
    __tablename__ = "migration_plans"
    __table_args__ = (
        UniqueConstraint("lineage_id", "version", name="uq_migration_plans_lineage_id_version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    # The id of version 1; shared by every version of the plan.
    lineage_id: Mapped[uuid.UUID] = mapped_column(index=True)
    version: Mapped[int] = mapped_column(Integer, default=1)
    name: Mapped[str] = mapped_column(String(200))
    origin: Mapped[PlanOrigin] = mapped_column(_enum(PlanOrigin, "plan_origin"))
    source_ref: Mapped[str | None] = mapped_column(String(500))
    actions_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    plan_hash: Mapped[str] = mapped_column(String(64))
    status: Mapped[PlanStatus] = mapped_column(
        _enum(PlanStatus, "plan_status"), default=PlanStatus.PENDING_APPROVAL
    )
    # The stored Runbook version the plan was imported from (Req 22.3, 22.7).
    runbook_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("runbooks.id", ondelete="SET NULL"), index=True
    )
    git_commit: Mapped[str | None] = mapped_column(String(64))
    estimate_json: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    # Planner output shown for review: batches, risks, duration, planner ("ai" | "rules").
    summary_json: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    applied_by: Mapped[str | None] = mapped_column(String(320))
    applied_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class PlanApproval(TenantScoped, Base):
    __tablename__ = "plan_approvals"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    plan_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("migration_plans.id", ondelete="CASCADE"), index=True
    )
    plan_version: Mapped[int] = mapped_column(Integer)
    plan_hash: Mapped[str] = mapped_column(String(64))
    approved_by: Mapped[str] = mapped_column(String(320))
    approved_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
