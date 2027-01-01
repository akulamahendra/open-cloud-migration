"""``/api/v1/plans``: Migration_Plans and the approval gate (Req 20.2, 21.7, 21.8, 29.7).

* ``POST /plans`` stores a plan (version 1, ``pending_approval``); ``POST /plans/validate``
  checks actions and returns their hash without storing them.
* ``PUT /plans/{plan_id}`` edits a plan: the change becomes a new version with a new hash
  and the old version is ``superseded``, so earlier approvals no longer apply.
* ``GET /plans/{plan_id}/diff`` lists added, removed and changed actions against another
  version (default: the previous one).
* ``POST /plans/{plan_id}/approve`` (Administrators, ``plans:approve``) records a
  Plan_Approval for the hash the approver reviewed.
* ``POST /plans/{plan_id}/apply`` runs :class:`PlanApplier`, which refuses a plan without
  an approval of its current hash (``409 APPROVAL_REQUIRED``).
"""

from __future__ import annotations

import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, Query
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.api.deps import DispatcherDep, PageDep, count_rows
from ocm.api.plan_schemas import (
    ApprovalOut,
    PlanApplyOut,
    PlanApprove,
    PlanCreate,
    PlanDiffOut,
    PlanEdit,
    PlanOut,
    PlanProblemOut,
    PlanValidate,
    PlanValidationOut,
)
from ocm.api.schemas import Page
from ocm.audit import AuditLog
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.db.plans import MigrationPlan, PlanApproval, PlanStatus
from ocm.errors import AppError
from ocm.plans.actions import DESTRUCTIVE_TYPES, plan_hash, validate_actions
from ocm.plans.applier import PlanApplier
from ocm.plans.service import PlanService, current_approval, diff_actions

__all__ = ["plan_or_404", "plan_out", "router"]

router = APIRouter(prefix="/plans", tags=["plans"])
_log = structlog.get_logger(__name__)

Reader = Annotated[Principal, requires(Permission.PLANS_READ)]
Writer = Annotated[Principal, requires(Permission.PLANS_WRITE)]
Approver = Annotated[Principal, requires(Permission.PLANS_APPROVE)]


def plan_or_404(session: Session, principal: Principal, plan_id: uuid.UUID) -> MigrationPlan:
    plan = session.get(MigrationPlan, plan_id)
    if plan is None or plan.tenant_id != principal.tenant_id:
        raise AppError("PLAN_NOT_FOUND", "errors.plan.not_found", status_code=404)
    return plan


def plan_out(session: Session, plan: MigrationPlan) -> PlanOut:
    approvals = session.scalars(
        select(PlanApproval)
        .where(PlanApproval.plan_id == plan.id)
        .order_by(PlanApproval.approved_at, PlanApproval.id)
    ).all()
    actions = list(plan.actions_json or [])
    return PlanOut(
        id=plan.id,
        lineage_id=plan.lineage_id,
        version=plan.version,
        name=plan.name,
        origin=plan.origin,
        status=plan.status,
        source_ref=plan.source_ref,
        git_commit=plan.git_commit,
        plan_hash=plan.plan_hash,
        actions=actions,
        destructive_actions=sum(a.get("type") in DESTRUCTIVE_TYPES for a in actions),
        ai_proposed_actions=sum(bool(a.get("ai_proposed")) for a in actions),
        summary=dict(plan.summary_json or {}),
        estimate=plan.estimate_json,
        approvals=[ApprovalOut.model_validate(a) for a in approvals],
        approved=current_approval(session, plan) is not None,
        created_by=plan.created_by,
        created_at=plan.created_at,
        applied_by=plan.applied_by,
        applied_at=plan.applied_at,
    )


@router.get("")
def list_plans(
    principal: Reader,
    session: SessionDep,
    page: PageDep,
    status: Annotated[PlanStatus | None, Query()] = None,
) -> Page[PlanOut]:
    stmt = select(MigrationPlan).where(MigrationPlan.tenant_id == principal.tenant_id)
    if status is not None:
        stmt = stmt.where(MigrationPlan.status == status)
    total = count_rows(session, stmt)
    rows = session.scalars(
        stmt.order_by(MigrationPlan.created_at.desc(), MigrationPlan.id)
        .limit(page.limit)
        .offset(page.offset)
    ).all()
    return Page(
        items=[plan_out(session, p) for p in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post("", status_code=201)
def create_plan(principal: Writer, body: PlanCreate, session: SessionDep) -> PlanOut:
    """Store a plan for review; ``422 PLAN_INVALID`` lists each problem with its path."""
    plan = PlanService(session).create(
        principal.tenant_id,
        principal.email,
        name=body.name,
        origin=body.origin,
        actions=body.actions,
        source_ref=body.source_ref,
    )
    session.commit()
    return plan_out(session, plan)


@router.post("/validate")
def validate_plan(principal: Writer, body: PlanValidate, session: SessionDep) -> PlanValidationOut:
    """Check actions against the schema and the Tenant's jobs and connectors."""
    normalized, problems = validate_actions(
        body.actions, session=session, tenant_id=principal.tenant_id
    )
    digest = plan_hash(normalized) if not problems else None
    AuditLog(session).record(
        "plan.validated",
        principal.email,
        tenant_id=principal.tenant_id,
        valid=not problems,
        actions=len(body.actions),
        plan_hash=digest,
    )
    session.commit()
    return PlanValidationOut(
        valid=not problems,
        plan_hash=digest,
        actions=normalized,
        errors=[PlanProblemOut(path=p.path, message=p.message) for p in problems],
    )


@router.get("/{plan_id}")
def get_plan(principal: Reader, plan_id: uuid.UUID, session: SessionDep) -> PlanOut:
    return plan_out(session, plan_or_404(session, principal, plan_id))


@router.put("/{plan_id}")
def edit_plan(
    principal: Writer, plan_id: uuid.UUID, body: PlanEdit, session: SessionDep
) -> PlanOut:
    """Save changed actions as a new version; it needs a new Plan_Approval (Req 21.8)."""
    plan = plan_or_404(session, principal, plan_id)
    new = PlanService(session).edit(plan, principal.email, actions=body.actions, name=body.name)
    session.commit()
    return plan_out(session, new)


@router.get("/{plan_id}/diff")
def diff_plan(
    principal: Reader,
    plan_id: uuid.UUID,
    session: SessionDep,
    against: Annotated[uuid.UUID | None, Query()] = None,
) -> PlanDiffOut:
    """Changes from ``against`` (default: the previous version) to this plan."""
    plan = plan_or_404(session, principal, plan_id)
    base: MigrationPlan | None
    if against is not None:
        base = plan_or_404(session, principal, against)
    else:
        base = session.scalar(
            select(MigrationPlan).where(
                MigrationPlan.tenant_id == principal.tenant_id,
                MigrationPlan.lineage_id == plan.lineage_id,
                MigrationPlan.version == plan.version - 1,
            )
        )
    diff = diff_actions(base.actions_json if base else [], plan.actions_json or [])
    return PlanDiffOut(
        from_plan_id=base.id if base else None,
        from_version=base.version if base else None,
        to_plan_id=plan.id,
        to_version=plan.version,
        added=diff.added,
        removed=diff.removed,
        changed=diff.changed,
    )


@router.post("/{plan_id}/approve")
def approve_plan(
    principal: Approver, plan_id: uuid.UUID, body: PlanApprove, session: SessionDep
) -> PlanOut:
    """Approve the reviewed version; ``409 PLAN_HASH_MISMATCH`` if it changed since."""
    plan = plan_or_404(session, principal, plan_id)
    PlanService(session).approve(plan, principal.email, reviewed_hash=body.plan_hash)
    session.commit()
    return plan_out(session, plan)


@router.post("/{plan_id}/apply")
def apply_plan(
    principal: Writer, plan_id: uuid.UUID, session: SessionDep, dispatcher: DispatcherDep
) -> PlanApplyOut:
    """Create the plan's jobs, Batches, mappings and schedules (Req 21.7); items reset by
    ``retry_items`` are dispatched at once."""
    plan = plan_or_404(session, principal, plan_id)
    result = PlanApplier(session).apply(plan, principal.email)
    session.commit()
    for job_id in result.dispatch_jobs:
        try:
            dispatcher.dispatch_job(job_id)
        except Exception as exc:
            # The periodic dispatch sweep claims the reset items within its interval.
            _log.warning("plan_dispatch_failed", job_id=str(job_id), error=type(exc).__name__)
    return PlanApplyOut(
        plan=plan_out(session, plan),
        jobs=result.jobs,
        batches=result.batches,
        schedules=result.schedules,
        mappings=result.mappings,
        retried_items=result.retried_items,
    )
