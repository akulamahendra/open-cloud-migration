"""Self-healing routes (Req 23).

* ``GET/PUT /self-healing/allowlist`` (Administrators): the Remediation_Allowlist. Every
  save is a new, audited version (23.7); an entry whose action deletes items or changes
  permissions is refused with ``422 ALLOWLIST_INVALID`` (23.4).
* ``GET /jobs/{job_id}/remediations``: the job's remediations, executed and held.
* ``POST /jobs/{job_id}/remediations/{remediation_id}/confirm`` (``plans:approve``): run or
  decline a held remediation (23.3).
"""

from __future__ import annotations

import uuid
from typing import Annotated

import structlog
from fastapi import APIRouter, Query
from sqlalchemy import select

from ocm.api.automation_schemas import (
    RemediationAllowlistEntry,
    RemediationAllowlistOut,
    RemediationAllowlistPut,
    RemediationConfirm,
    RemediationOut,
)
from ocm.api.deps import DispatcherDep, PageDep, count_rows, job_or_404
from ocm.api.schemas import Page
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.db.automation import Remediation, RemediationStatus
from ocm.errors import AppError
from ocm.healing.allowlist import (
    ACTION_EFFECTS,
    FORBIDDEN_EFFECTS,
    ActiveRemediationAllowlist,
    InvalidRemediationAllowlistError,
    RemediationAllowlistStore,
)
from ocm.healing.controller import SelfHealingController

__all__ = ["job_router", "router"]

router = APIRouter(prefix="/self-healing", tags=["self-healing"])
job_router = APIRouter(prefix="/jobs/{job_id}/remediations", tags=["self-healing"])
_log = structlog.get_logger(__name__)

Admin = Annotated[Principal, requires(Permission.SETTINGS_MANAGE)]
Reader = Annotated[Principal, requires(Permission.JOBS_READ)]
Approver = Annotated[Principal, requires(Permission.PLANS_APPROVE)]


def _out(active: ActiveRemediationAllowlist) -> RemediationAllowlistOut:
    return RemediationAllowlistOut(
        version=active.version,
        entries=[
            RemediationAllowlistEntry(
                error_class=e.error_class, action=e.action, effects=list(e.effects)
            )
            for e in active.entries
        ],
        actions={name: sorted(effects) for name, effects in ACTION_EFFECTS.items()},
        forbidden_effects=sorted(FORBIDDEN_EFFECTS),
    )


@router.get("/allowlist")
def get_remediation_allowlist(principal: Admin, session: SessionDep) -> RemediationAllowlistOut:
    return _out(RemediationAllowlistStore(session).active(principal.tenant_id))


@router.put("/allowlist")
def put_remediation_allowlist(
    principal: Admin, body: RemediationAllowlistPut, session: SessionDep
) -> RemediationAllowlistOut:
    """Save a new Remediation_Allowlist version (Req 23.4, 23.7)."""
    try:
        active = RemediationAllowlistStore(session).save(
            principal.tenant_id,
            [e.model_dump(exclude_none=True) for e in body.entries],
            actor=principal.email,
        )
    except InvalidRemediationAllowlistError as exc:
        raise AppError(
            "ALLOWLIST_INVALID",
            "errors.self_healing.allowlist_invalid",
            status_code=422,
            details={"index": exc.index, "reason": str(exc)},
        ) from None
    session.commit()
    return _out(active)


@job_router.get("")
def list_remediations(
    principal: Reader,
    job_id: uuid.UUID,
    session: SessionDep,
    page: PageDep,
    status: Annotated[RemediationStatus | None, Query()] = None,
) -> Page[RemediationOut]:
    job = job_or_404(session, principal, job_id)
    stmt = select(Remediation).where(
        Remediation.job_id == job.id, Remediation.tenant_id == principal.tenant_id
    )
    if status is not None:
        stmt = stmt.where(Remediation.status == status)
    total = count_rows(session, stmt)
    rows = session.scalars(
        stmt.order_by(Remediation.created_at.desc(), Remediation.id)
        .limit(page.limit)
        .offset(page.offset)
    ).all()
    return Page(
        items=[RemediationOut.model_validate(r) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@job_router.post("/{remediation_id}/confirm")
def confirm_remediation(
    principal: Approver,
    job_id: uuid.UUID,
    remediation_id: uuid.UUID,
    body: RemediationConfirm,
    session: SessionDep,
    dispatcher: DispatcherDep,
) -> RemediationOut:
    """Run (``approve: true``) or decline a held remediation (Req 23.3)."""
    job = job_or_404(session, principal, job_id)
    row = session.get(Remediation, remediation_id)
    if row is None or row.job_id != job.id or row.tenant_id != principal.tenant_id:
        raise AppError("REMEDIATION_NOT_FOUND", "errors.remediation.not_found", status_code=404)
    SelfHealingController(session).confirm(row, principal.email, approve=body.approve)
    session.commit()
    if body.approve:
        try:
            dispatcher.dispatch_job(job.id)
        except Exception as exc:
            _log.warning(
                "remediation_dispatch_failed", job_id=str(job.id), error=type(exc).__name__
            )
    session.refresh(row)
    return RemediationOut.model_validate(row)
