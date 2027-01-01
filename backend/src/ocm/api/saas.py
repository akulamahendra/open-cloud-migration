"""``/api/v1/saas``: SaaS applications, licenses, inactive cost, offboarding (Req 17).

* ``POST /saas/sync`` queues a read of an admin connector's OAuth grants, SSO apps,
  license assignments and sign-in activity (Req 17.1, 17.2).
* ``GET /saas/apps`` and ``GET /saas/licenses`` list what the last syncs found. A license
  is ``inactive`` when its user has no sign-in within ``inactive_days`` (default
  ``OCM_SAAS_INACTIVE_DAYS``, 90) (Req 17.3).
* ``PUT /saas/prices`` stores the monthly price of a SKU; ``GET /saas/summary`` reports the
  monthly cost of the inactive licenses from those prices (Req 17.5).
* ``POST /saas/offboarding`` saves an offboarding plan (transfer job, license removal,
  suspension); nothing runs until ``POST /saas/offboarding/{id}/confirm`` with
  ``{"confirm": true}`` (Req 17.4). Confirmation creates and starts the transfer job (under
  the same mapping gate and Residency_Policy as ``/jobs/{id}/run``) and queues the provider
  steps on a worker.

Every route is Administrator-only: reads and sync need ``settings:manage``, offboarding
needs ``users:manage``.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Final

import structlog
from fastapi import APIRouter, Query
from sqlalchemy import Select, func, or_, select
from sqlalchemy.orm import Session

from ocm.api.deps import DispatcherDep, PageDep, WorkerRegistryDep, count_rows
from ocm.api.saas_schemas import (
    LicenseOut,
    LicensePriceOut,
    LicensePricePut,
    OffboardingConfirm,
    OffboardingCreate,
    OffboardingOut,
    SaaSAppOut,
    SaaSSummaryOut,
    SaaSSyncOut,
    SaaSSyncRequest,
    SkuCostOut,
)
from ocm.api.schemas import Page
from ocm.audit import AuditLog
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.compliance.residency import assign_region
from ocm.config import get_settings
from ocm.db.models import ConnectorInstance, JobKind, JobStatus, MigrationJob
from ocm.db.saas import License, OffboardingPlan, OffboardingStatus, SaaSApp, SaaSProvider
from ocm.engine.passes import job_pass_kind
from ocm.engine.retry import utcnow
from ocm.errors import AppError
from ocm.mapping.gate import job_gate
from ocm.saas.licenses import inactive_cutoff, is_inactive, summarize
from ocm.saas.service import STEP_TRANSFER, plan_steps, set_price

__all__ = ["router"]

_log = structlog.get_logger(__name__)

router = APIRouter(prefix="/saas", tags=["saas"])

Admin = Annotated[Principal, requires(Permission.SETTINGS_MANAGE)]
Offboarder = Annotated[Principal, requires(Permission.USERS_MANAGE)]
InactiveDays = Annotated[int | None, Query(ge=1, le=3650)]
MAX_SUMMARY_LICENSES: Final = 200_000


def _days(value: int | None) -> int:
    return value if value is not None else get_settings().saas_inactive_days


def _connector(
    session: Session, principal: Principal, connector_id: uuid.UUID, field: str
) -> ConnectorInstance:
    connector = session.get(ConnectorInstance, connector_id)
    if connector is None or connector.tenant_id != principal.tenant_id:
        raise AppError(
            "CONNECTOR_NOT_FOUND",
            "errors.connector_not_found",
            status_code=404,
            details={"field": field},
        )
    return connector


def _money(value: Decimal | None) -> float | None:
    return float(value) if value is not None else None


# ----- sync -------------------------------------------------------------------------------


@router.post("/sync", status_code=202)
def request_sync(
    principal: Admin, body: SaaSSyncRequest, session: SessionDep, dispatcher: DispatcherDep
) -> SaaSSyncOut:
    """Queue a read of the connector's apps, licenses and sign-in activity (Req 17.1, 17.2)."""
    _connector(session, principal, body.connector_id, "connector_id")
    AuditLog(session).record(
        "saas.sync_requested",
        principal.email,
        tenant_id=principal.tenant_id,
        connector_id=str(body.connector_id),
        provider=body.provider.value,
    )
    session.commit()
    try:
        dispatcher.saas_sync(body.connector_id, body.provider.value)
    except Exception as exc:
        _log.error("saas_sync_enqueue_failed", error=type(exc).__name__)
        raise AppError(
            "DISPATCH_UNAVAILABLE", "errors.job.dispatch_unavailable", status_code=503
        ) from None
    return SaaSSyncOut(connector_id=body.connector_id, provider=body.provider)


# ----- apps and licenses ------------------------------------------------------------------


@router.get("/apps")
def list_apps(
    principal: Admin,
    session: SessionDep,
    page: PageDep,
    provider: Annotated[SaaSProvider | None, Query()] = None,
) -> Page[SaaSAppOut]:
    """SaaS applications found through OAuth grants and SSO configurations (Req 17.1)."""
    stmt = select(SaaSApp).where(SaaSApp.tenant_id == principal.tenant_id)
    if provider is not None:
        stmt = stmt.where(SaaSApp.provider == provider)
    total = count_rows(session, stmt)
    rows = session.scalars(
        stmt.order_by(SaaSApp.users.desc(), SaaSApp.name, SaaSApp.id)
        .limit(page.limit)
        .offset(page.offset)
    ).all()
    items = [
        SaaSAppOut(
            id=a.id,
            connector_id=a.connector_id,
            provider=a.provider,
            app_id=a.app_id,
            name=a.name,
            source=a.source,
            users=a.users,
            scopes=list(a.scopes_json or []),
            synced_at=a.synced_at,
        )
        for a in rows
    ]
    return Page(items=items, total=total, limit=page.limit, offset=page.offset)


def _inactive_clause(cutoff: datetime) -> Any:
    return or_(License.last_sign_in.is_(None), License.last_sign_in < cutoff)


def _license_query(
    principal: Principal, provider: SaaSProvider | None, user: str | None
) -> Select[License]:
    stmt = select(License).where(License.tenant_id == principal.tenant_id)
    if provider is not None:
        stmt = stmt.where(License.provider == provider)
    if user:
        stmt = stmt.where(License.user == user.strip().lower())
    return stmt


@router.get("/licenses")
def list_licenses(
    principal: Admin,
    session: SessionDep,
    page: PageDep,
    provider: Annotated[SaaSProvider | None, Query()] = None,
    inactive: Annotated[bool | None, Query()] = None,
    inactive_days: InactiveDays = None,
    user: Annotated[str | None, Query(max_length=320)] = None,
) -> Page[LicenseOut]:
    """License assignments per user (Req 17.2), flagged against ``inactive_days`` (17.3)."""
    days = _days(inactive_days)
    now = utcnow()
    cutoff = inactive_cutoff(now, days)
    stmt = _license_query(principal, provider, user)
    if inactive is True:
        stmt = stmt.where(_inactive_clause(cutoff))
    elif inactive is False:
        stmt = stmt.where(License.last_sign_in.is_not(None), License.last_sign_in >= cutoff)
    total = count_rows(session, stmt)
    rows = session.scalars(
        stmt.order_by(License.user, License.sku, License.id).limit(page.limit).offset(page.offset)
    ).all()
    items = [
        LicenseOut(
            id=lic.id,
            connector_id=lic.connector_id,
            provider=lic.provider,
            sku=lic.sku,
            sku_name=lic.sku_name,
            user=lic.user,
            last_sign_in=lic.last_sign_in,
            inactive=is_inactive(lic.last_sign_in, now, days),
            unit_price=_money(lic.unit_price),
            synced_at=lic.synced_at,
        )
        for lic in rows
    ]
    return Page(items=items, total=total, limit=page.limit, offset=page.offset)


@router.put("/prices")
def put_price(principal: Admin, body: LicensePricePut, session: SessionDep) -> LicensePriceOut:
    """Set (or clear, with ``null``) the monthly price of every license of a SKU (Req 17.5)."""
    count = set_price(session, principal.tenant_id, body.provider, body.sku, body.unit_price)
    if count == 0:
        raise AppError(
            "SKU_NOT_FOUND",
            "errors.saas.sku_not_found",
            status_code=404,
            details={"provider": body.provider.value, "sku": body.sku},
        )
    AuditLog(session).record(
        "saas.price_set",
        principal.email,
        tenant_id=principal.tenant_id,
        provider=body.provider.value,
        sku=body.sku,
        unit_price=str(body.unit_price) if body.unit_price is not None else None,
        licenses=count,
    )
    session.commit()
    return LicensePriceOut(
        provider=body.provider, sku=body.sku, unit_price=_money(body.unit_price), licenses=count
    )


@router.get("/summary")
def get_summary(
    principal: Admin,
    session: SessionDep,
    inactive_days: InactiveDays = None,
    provider: Annotated[SaaSProvider | None, Query()] = None,
) -> SaaSSummaryOut:
    """Inactive licenses and their monthly cost from the entered prices (Req 17.3, 17.5)."""
    days = _days(inactive_days)
    now = utcnow()
    rows = session.scalars(
        _license_query(principal, provider, None)
        .order_by(License.provider, License.sku, License.id)
        .limit(MAX_SUMMARY_LICENSES)
    ).all()
    apps_stmt = select(func.count(SaaSApp.id)).where(SaaSApp.tenant_id == principal.tenant_id)
    if provider is not None:
        apps_stmt = apps_stmt.where(SaaSApp.provider == provider)
    apps = session.scalar(apps_stmt) or 0
    overall = summarize(rows, now, days)
    groups: dict[tuple[SaaSProvider, str], list[License]] = defaultdict(list)
    for lic in rows:
        groups[(lic.provider, lic.sku)].append(lic)
    skus: list[SkuCostOut] = []
    for (prov, sku), members in groups.items():
        part = summarize(members, now, days)
        priced = [m.unit_price for m in members if m.unit_price is not None]
        skus.append(
            SkuCostOut(
                provider=prov,
                sku=sku,
                sku_name=next((m.sku_name for m in members if m.sku_name), None),
                unit_price=_money(priced[0]) if priced else None,
                licenses=part.total,
                inactive=part.inactive,
                monthly_cost=float(part.monthly_cost),
            )
        )
    skus.sort(key=lambda s: (-s.monthly_cost, -s.inactive, s.provider.value, s.sku))
    return SaaSSummaryOut(
        inactive_days=days,
        apps=apps,
        licenses=overall.total,
        inactive=overall.inactive,
        unpriced_inactive=overall.unpriced,
        monthly_inactive_cost=float(overall.monthly_cost),
        skus=skus,
    )


# ----- offboarding ------------------------------------------------------------------------


def _plan_out(plan: OffboardingPlan) -> OffboardingOut:
    return OffboardingOut(
        id=plan.id,
        connector_id=plan.connector_id,
        provider=plan.provider,
        user=plan.user,
        status=plan.status,
        steps=list(plan.steps_json or []),
        transfer_job_id=plan.transfer_job_id,
        created_by=plan.created_by,
        created_at=plan.created_at,
        confirmed_by=plan.confirmed_by,
        confirmed_at=plan.confirmed_at,
        finished_at=plan.finished_at,
        error=plan.error,
    )


def _plan_or_404(session: Session, principal: Principal, plan_id: uuid.UUID) -> OffboardingPlan:
    plan = session.scalar(
        select(OffboardingPlan).where(
            OffboardingPlan.id == plan_id, OffboardingPlan.tenant_id == principal.tenant_id
        )
    )
    if plan is None:
        raise AppError(
            "OFFBOARDING_NOT_FOUND", "errors.saas.offboarding_not_found", status_code=404
        )
    return plan


@router.post("/offboarding", status_code=201)
def create_offboarding(
    principal: Offboarder, body: OffboardingCreate, session: SessionDep
) -> OffboardingOut:
    """Save an offboarding plan; it runs only after confirmation (Req 17.4)."""
    _connector(session, principal, body.connector_id, "connector_id")
    transfer: dict[str, Any] | None = None
    if body.transfer is not None:
        _connector(session, principal, body.transfer.source_conn, "transfer.source_conn")
        _connector(session, principal, body.transfer.dest_conn, "transfer.dest_conn")
        transfer = {
            "source_conn": str(body.transfer.source_conn),
            "dest_conn": str(body.transfer.dest_conn),
            "kind": body.transfer.kind.value,
            "scope": body.transfer.scope,
        }
    steps = plan_steps(
        transfer=transfer, remove_licenses=body.remove_licenses, suspend=body.suspend
    )
    if not steps:
        raise AppError(
            "OFFBOARDING_EMPTY",
            "errors.saas.offboarding_empty",
            status_code=422,
            details={"field": "steps"},
        )
    plan = OffboardingPlan(
        tenant_id=principal.tenant_id,
        connector_id=body.connector_id,
        provider=body.provider,
        user=body.user,
        status=OffboardingStatus.PLANNED,
        steps_json=steps,
        created_by=principal.email,
    )
    session.add(plan)
    session.flush()
    AuditLog(session).record(
        "saas.offboarding_planned",
        principal.email,
        tenant_id=principal.tenant_id,
        plan_id=str(plan.id),
        user=body.user,
        provider=body.provider.value,
        steps=[s["step"] for s in steps],
    )
    session.commit()
    session.refresh(plan)
    return _plan_out(plan)


@router.get("/offboarding")
def list_offboarding(
    principal: Offboarder,
    session: SessionDep,
    page: PageDep,
    status: Annotated[OffboardingStatus | None, Query()] = None,
) -> Page[OffboardingOut]:
    stmt = select(OffboardingPlan).where(OffboardingPlan.tenant_id == principal.tenant_id)
    if status is not None:
        stmt = stmt.where(OffboardingPlan.status == status)
    total = count_rows(session, stmt)
    rows = session.scalars(
        stmt.order_by(OffboardingPlan.created_at.desc(), OffboardingPlan.id)
        .limit(page.limit)
        .offset(page.offset)
    ).all()
    return Page(
        items=[_plan_out(p) for p in rows], total=total, limit=page.limit, offset=page.offset
    )


@router.get("/offboarding/{plan_id}")
def get_offboarding(
    principal: Offboarder, plan_id: uuid.UUID, session: SessionDep
) -> OffboardingOut:
    return _plan_out(_plan_or_404(session, principal, plan_id))


def _start_transfer(
    session: Session,
    principal: Principal,
    plan: OffboardingPlan,
    step: dict[str, Any],
    registry: Any,
) -> tuple[uuid.UUID, JobKind] | None:
    """Create the transfer job (once) and start it when the gate and residency allow."""
    job: MigrationJob | None = None
    if step.get("job_id"):
        job = session.get(MigrationJob, uuid.UUID(str(step["job_id"])))
    if job is None:
        for field in ("source_conn", "dest_conn"):
            _connector(session, principal, uuid.UUID(str(step[field])), f"transfer.{field}")
        job = MigrationJob(
            tenant_id=principal.tenant_id,
            kind=JobKind(step.get("kind", JobKind.STORAGE.value)),
            source_conn=uuid.UUID(str(step["source_conn"])),
            dest_conn=uuid.UUID(str(step["dest_conn"])),
            scope_json=dict(step.get("scope") or {}),
            options_json={"offboarding": {"plan_id": str(plan.id), "user": plan.user}},
            status=JobStatus.PENDING,
        )
        session.add(job)
        session.flush()
        AuditLog(session).record(
            "job.created",
            principal.email,
            tenant_id=principal.tenant_id,
            job_id=str(job.id),
            kind=job.kind.value,
            source_conn=str(job.source_conn),
            dest_conn=str(job.dest_conn),
            offboarding_plan_id=str(plan.id),
        )
        step["job_id"] = str(job.id)
        plan.transfer_job_id = job.id
    if job.status is not JobStatus.PENDING:  # started by a previous confirmation
        return None
    if not job_gate(session, job).ready:
        step["status"] = "mappings_not_ready"
        return None
    route = assign_region(session, job, registry)
    if route.blocked:
        job.status = JobStatus.BLOCKED_RESIDENCY
        step["status"] = "blocked_residency"
        return None
    job.status = JobStatus.ENUMERATING
    job.started_at = utcnow()
    step["status"] = "started"
    AuditLog(session).record(
        "job.run",
        principal.email,
        tenant_id=principal.tenant_id,
        job_id=str(job.id),
        region=route.region,
    )
    return job.id, job_pass_kind(session, job)


@router.post("/offboarding/{plan_id}/confirm", status_code=202)
def confirm_offboarding(
    principal: Offboarder,
    plan_id: uuid.UUID,
    body: OffboardingConfirm,
    session: SessionDep,
    dispatcher: DispatcherDep,
    registry: WorkerRegistryDep,
) -> OffboardingOut:
    """Run the plan: start the transfer job, then queue license removal and suspension."""
    plan = _plan_or_404(session, principal, plan_id)
    if plan.status is not OffboardingStatus.PLANNED:
        raise AppError(
            "OFFBOARDING_NOT_PLANNED",
            "errors.saas.offboarding_not_planned",
            status_code=409,
            details={"plan_id": str(plan_id), "status": plan.status.value},
        )
    steps = [dict(s) for s in plan.steps_json]
    started: tuple[uuid.UUID, JobKind] | None = None
    for step in steps:
        if step["step"] == STEP_TRANSFER:
            started = _start_transfer(session, principal, plan, step, registry)
    provider_steps = [s for s in steps if s["step"] != STEP_TRANSFER]
    now = utcnow()
    plan.steps_json = steps
    plan.confirmed_by = principal.email
    plan.confirmed_at = now
    if provider_steps:
        plan.status = OffboardingStatus.RUNNING
    else:
        plan.status = OffboardingStatus.COMPLETED
        plan.finished_at = now
    AuditLog(session).record(
        "saas.offboarding_confirmed",
        principal.email,
        tenant_id=principal.tenant_id,
        plan_id=str(plan.id),
        user=plan.user,
        steps=[{"step": s["step"], "status": s["status"]} for s in steps],
    )
    session.commit()
    if started is not None:
        try:
            dispatcher.start_job(*started)
        except Exception as exc:
            # Like a failed /run: the job goes back to pending and can be run again.
            _log.error("offboarding_transfer_enqueue_failed", error=type(exc).__name__)
            job = session.get(MigrationJob, started[0])
            if job is not None and job.status is JobStatus.ENUMERATING:
                job.status = JobStatus.PENDING
            plan.steps_json = [
                {**s, "status": "enqueue_failed"} if s["step"] == STEP_TRANSFER else dict(s)
                for s in plan.steps_json
            ]
            session.commit()
    if provider_steps:
        try:
            dispatcher.offboard(plan.id)
        except Exception as exc:
            _log.error("offboarding_enqueue_failed", error=type(exc).__name__)
            plan.status = OffboardingStatus.PLANNED
            plan.confirmed_by = None
            plan.confirmed_at = None
            session.commit()
            raise AppError(
                "DISPATCH_UNAVAILABLE", "errors.job.dispatch_unavailable", status_code=503
            ) from None
    session.refresh(plan)
    return _plan_out(plan)
