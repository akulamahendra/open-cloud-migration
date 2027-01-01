"""``/api/v1/jobs/{job_id}/wizard``: the Map and Plan screens of the Migration_Wizard (Req 21).

The wizard's six screens are Connect (``/connectors``), Discover (``/jobs`` and
``/jobs/{job_id}/assessment``), Map and Plan (these routes), Estimate (the plan's estimate
and destructive options) and Approve (``/plans/{plan_id}/approve`` and ``/apply``).

* ``POST /mappings`` proposes User_Mappings: exact email first, then the AI_Assistant, or
  rule-based name matching without an LLM_Provider (21.3, 21.9). Nothing is stored.
* ``POST /plan`` stores the reviewed mappings, Batches, pass schedule, Cutover and
  destructive options as a ``pending_approval`` Migration_Plan (origin ``wizard``) with the
  Cost_Estimator estimate (21.4-21.6).
"""

from __future__ import annotations

import uuid
from typing import Annotated, Final

from fastapi import APIRouter
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.ai.features import DirectoryUser
from ocm.ai.gateway import AIGateway
from ocm.ai.router import LLMRouter
from ocm.api.ai import FactoryDep, _store, _zone
from ocm.api.automation_schemas import (
    WizardMappingOut,
    WizardMappingsOut,
    WizardPlanIn,
)
from ocm.api.deps import CredentialStoreProviderDep, job_or_404
from ocm.api.plan_schemas import PlanOut
from ocm.api.plans import plan_out
from ocm.audit import AuditLog
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.config import get_settings
from ocm.db.mapping import DirectoryKind, DirectoryRecord
from ocm.db.models import MigrationJob
from ocm.engine.retry import utcnow
from ocm.plans.planner import default_start
from ocm.wizard.service import WizardPlanRequest, build_plan, propose_mappings

__all__ = ["router"]

router = APIRouter(prefix="/jobs/{job_id}/wizard", tags=["wizard"])

Writer = Annotated[Principal, requires(Permission.PLANS_WRITE)]
MAX_DIRECTORY: Final = 5000


def _directory(session: Session, job: MigrationJob, connector_id: uuid.UUID) -> list[DirectoryUser]:
    rows = session.scalars(
        select(DirectoryRecord)
        .where(
            DirectoryRecord.tenant_id == job.tenant_id,
            DirectoryRecord.connector_id == connector_id,
            DirectoryRecord.kind == DirectoryKind.USER,
            DirectoryRecord.active.is_(True),
        )
        .order_by(DirectoryRecord.principal_id)
        .limit(MAX_DIRECTORY)
    ).all()
    return [
        DirectoryUser(id=r.principal_id, email=r.email, display_name=r.display_name) for r in rows
    ]


def _gateway(
    session: Session, factory: FactoryDep, stores: CredentialStoreProviderDep
) -> AIGateway | None:
    if not get_settings().ai_enabled:
        return None
    return AIGateway(session, LLMRouter(session, _store(stores), factory))


@router.post("/mappings")
def wizard_mappings(
    principal: Writer,
    job_id: uuid.UUID,
    session: SessionDep,
    factory: FactoryDep,
    stores: CredentialStoreProviderDep,
) -> WizardMappingsOut:
    """Proposed User_Mappings for review and editing (Req 21.3); nothing is stored."""
    job = job_or_404(session, principal, job_id)
    source = _directory(session, job, job.source_conn)
    dest = _directory(session, job, job.dest_conn)
    proposals, provider = propose_mappings(
        _gateway(session, factory, stores), principal, source, dest
    )
    exact = sum(p.method == "email" for p in proposals)
    AuditLog(session).record(
        "wizard.mappings_proposed",
        principal.email,
        tenant_id=principal.tenant_id,
        job_id=str(job.id),
        source_users=len(source),
        exact_matches=exact,
        proposals=len(proposals),
        provider=provider,
        rule_based=any(p.method == "rules" for p in proposals),
    )
    session.commit()
    return WizardMappingsOut(
        provider=provider,
        source_users=len(source),
        dest_users=len(dest),
        exact_matches=exact,
        proposals=[
            WizardMappingOut(
                source_identity=p.source_identity,
                dest_identity=p.dest_identity,
                method=p.method,
                confidence=p.confidence,
            )
            for p in proposals
        ],
    )


@router.post("/plan", status_code=201)
def wizard_plan(
    principal: Writer,
    job_id: uuid.UUID,
    body: WizardPlanIn,
    session: SessionDep,
    factory: FactoryDep,
    stores: CredentialStoreProviderDep,
) -> PlanOut:
    """The reviewed proposals as one Migration_Plan awaiting approval (Req 21.4-21.7)."""
    job = job_or_404(session, principal, job_id)
    tz = _zone(body.tz)
    request = WizardPlanRequest(
        name=body.name or f"Wizard plan for job {job.id}",
        tz=tz,
        start=body.start_at or default_start(utcnow(), tz),
        mappings=[(m.source_identity, m.dest_identity, m.method == "ai") for m in body.mappings],
        batches=[(b.name, b.owners) for b in body.batches] if body.batches is not None else None,
        overwrite_objects=body.overwrite_objects,
        workers=body.workers,
        use_ai=body.use_ai,
        compute_price=body.compute_price,
        egress_price=body.egress_price,
        currency=body.currency,
    )
    plan = build_plan(session, _gateway(session, factory, stores), principal, job, request)
    session.commit()
    return plan_out(session, plan)
