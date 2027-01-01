"""Plan versions, approvals and diffs (Req 20.2, 21.7, 21.8; design: ApprovalGate).

- :meth:`PlanService.create` stores version 1 as ``pending_approval``.
- :meth:`PlanService.edit` stores the changed actions as a new version (new hash) and marks
  the previous version ``superseded``, so its approvals no longer apply (21.8).
- :meth:`PlanService.approve` records a Plan_Approval for the hash the approver reviewed;
  a hash that is not the plan's current hash is refused.
- :func:`diff_actions` lists added, removed and changed actions by action id.

Every change writes an Audit_Log entry; nothing here commits.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.audit import AuditLog, canonical_json
from ocm.db.plans import MigrationPlan, PlanApproval, PlanOrigin, PlanStatus
from ocm.errors import AppError
from ocm.plans.actions import DESTRUCTIVE_TYPES, plan_hash, validate_actions

__all__ = ["ActionDiff", "PlanService", "current_approval", "diff_actions", "plan_invalid"]


def plan_invalid(problems: Sequence[Any]) -> AppError:
    return AppError(
        "PLAN_INVALID",
        "errors.plan.invalid",
        status_code=422,
        details={"errors": [p.model_dump() for p in problems][:50]},
    )


def _conflict(code: str, key: str, plan: MigrationPlan, **extra: Any) -> AppError:
    return AppError(
        code,
        f"errors.plan.{key}",
        status_code=409,
        details={"plan_id": str(plan.id), "status": plan.status.value, **extra},
    )


def current_approval(session: Session, plan: MigrationPlan) -> PlanApproval | None:
    """The newest approval of ``plan`` whose hash equals the hash of its actions now."""
    now_hash = plan_hash(plan.actions_json or [])
    if now_hash != plan.plan_hash:
        return None  # the stored actions no longer match the stored hash
    return session.scalar(
        select(PlanApproval)
        .where(
            PlanApproval.plan_id == plan.id,
            PlanApproval.tenant_id == plan.tenant_id,
            PlanApproval.plan_hash == now_hash,
            PlanApproval.plan_version == plan.version,
        )
        .order_by(PlanApproval.approved_at.desc())
        .limit(1)
    )


@dataclass(frozen=True)
class ActionDiff:
    added: list[dict[str, Any]] = field(default_factory=list)
    removed: list[dict[str, Any]] = field(default_factory=list)
    changed: list[dict[str, Any]] = field(default_factory=list)  # {"id", "before", "after"}


def diff_actions(before: Sequence[dict[str, Any]], after: Sequence[dict[str, Any]]) -> ActionDiff:
    old = {str(a.get("id")): a for a in before}
    new = {str(a.get("id")): a for a in after}
    return ActionDiff(
        added=[a for k, a in new.items() if k not in old],
        removed=[a for k, a in old.items() if k not in new],
        changed=[
            {"id": k, "before": old[k], "after": a}
            for k, a in new.items()
            if k in old and canonical_json(old[k]) != canonical_json(a)
        ],
    )


class PlanService:
    def __init__(self, session: Session) -> None:
        self._session = session
        self._audit = AuditLog(session)

    def _normalize(self, tenant_id: uuid.UUID, actions: Sequence[Any]) -> list[dict[str, Any]]:
        normalized, problems = validate_actions(actions, session=self._session, tenant_id=tenant_id)
        if problems:
            raise plan_invalid(problems)
        return normalized

    def create(
        self,
        tenant_id: uuid.UUID,
        actor: str,
        *,
        name: str,
        origin: PlanOrigin,
        actions: Sequence[Any],
        source_ref: str | None = None,
        summary: dict[str, Any] | None = None,
        estimate: dict[str, Any] | None = None,
        git_commit: str | None = None,
    ) -> MigrationPlan:
        normalized = self._normalize(tenant_id, actions)
        plan_id = uuid.uuid4()
        plan = MigrationPlan(
            id=plan_id,
            tenant_id=tenant_id,
            lineage_id=plan_id,
            version=1,
            name=name,
            origin=origin,
            source_ref=source_ref,
            actions_json=normalized,
            plan_hash=plan_hash(normalized),
            status=PlanStatus.PENDING_APPROVAL,
            summary_json=summary or {},
            estimate_json=estimate,
            git_commit=git_commit,
            created_by=actor,
        )
        self._session.add(plan)
        self._session.flush()
        self._audit.record(
            "plan.created",
            actor,
            tenant_id=tenant_id,
            plan_id=str(plan.id),
            version=1,
            origin=origin.value,
            plan_hash=plan.plan_hash,
            actions=len(normalized),
            destructive=sum(a["type"] in DESTRUCTIVE_TYPES for a in normalized),
        )
        return plan

    def edit(
        self,
        plan: MigrationPlan,
        actor: str,
        *,
        actions: Sequence[Any],
        name: str | None = None,
    ) -> MigrationPlan:
        if plan.status is PlanStatus.APPLIED:
            raise _conflict("PLAN_APPLIED", "applied", plan)
        if plan.status is PlanStatus.SUPERSEDED:
            raise _conflict("PLAN_SUPERSEDED", "superseded", plan)
        normalized = self._normalize(plan.tenant_id, actions)
        new = MigrationPlan(
            tenant_id=plan.tenant_id,
            lineage_id=plan.lineage_id,
            version=plan.version + 1,
            name=name or plan.name,
            origin=plan.origin,
            source_ref=plan.source_ref,
            actions_json=normalized,
            plan_hash=plan_hash(normalized),
            status=PlanStatus.PENDING_APPROVAL,
            summary_json=dict(plan.summary_json or {}),
            estimate_json=plan.estimate_json,
            runbook_id=plan.runbook_id,
            git_commit=plan.git_commit,
            created_by=actor,
        )
        plan.status = PlanStatus.SUPERSEDED
        self._session.add(new)
        self._session.flush()
        self._audit.record(
            "plan.edited",
            actor,
            tenant_id=plan.tenant_id,
            plan_id=str(new.id),
            previous_plan_id=str(plan.id),
            version=new.version,
            plan_hash=new.plan_hash,
            previous_hash=plan.plan_hash,
        )
        return new

    def approve(self, plan: MigrationPlan, actor: str, *, reviewed_hash: str) -> PlanApproval:
        if plan.status is PlanStatus.APPLIED:
            raise _conflict("PLAN_APPLIED", "applied", plan)
        if plan.status is PlanStatus.SUPERSEDED:
            raise _conflict("PLAN_SUPERSEDED", "superseded", plan)
        current = plan_hash(plan.actions_json or [])
        if reviewed_hash != plan.plan_hash or reviewed_hash != current:
            raise _conflict("PLAN_HASH_MISMATCH", "hash_mismatch", plan, plan_hash=plan.plan_hash)
        approval = PlanApproval(
            tenant_id=plan.tenant_id,
            plan_id=plan.id,
            plan_version=plan.version,
            plan_hash=current,
            approved_by=actor,
        )
        self._session.add(approval)
        plan.status = PlanStatus.APPROVED
        self._session.flush()
        self._audit.record(
            "plan.approved",
            actor,
            tenant_id=plan.tenant_id,
            plan_id=str(plan.id),
            version=plan.version,
            plan_hash=current,
            approval_id=str(approval.id),
        )
        return approval
