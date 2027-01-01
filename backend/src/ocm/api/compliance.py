"""Audit_Log viewer and export, and the Residency_Policy (Req 12.4, 12.5, 14.1, 14.6).

- ``GET /audit`` pages the Tenant's entries, newest first, filtered by time range, actor,
  and action. ``GET /audit/export?since=&until=&format=csv|jsonl`` downloads the entries
  of ``[since, until)`` in chain order; the ``X-Content-SHA256`` header carries the SHA-256
  of the downloaded bytes and ``X-Audit-Entries`` the entry count (Req 14.6). Both need
  ``audit:read`` (Administrators). There is no route that updates or deletes an entry
  (Req 12.5); the export itself is audited.
- ``GET /residency`` and ``PUT /residency`` read and set the Tenant's Residency_Policy and
  list the regions that have a live worker. ``PUT`` needs ``settings:manage`` and is
  audited.
"""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Query
from fastapi.responses import Response
from sqlalchemy import Select, select

from ocm.api.deps import PageDep, WorkerRegistryDep, count_rows
from ocm.api.report_schemas import AuditEntryOut, ResidencyOut, ResidencyPut
from ocm.api.schemas import Page
from ocm.audit import AuditLog, export_entries
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.db.compliance import ResidencyPolicy
from ocm.db.models import AuditEntry, Tenant
from ocm.errors import AppError

__all__ = ["DIGEST_HEADER", "ENTRIES_HEADER", "audit_router", "residency_router"]

DIGEST_HEADER: Final = "X-Content-SHA256"
ENTRIES_HEADER: Final = "X-Audit-Entries"

audit_router = APIRouter(prefix="/audit", tags=["audit"])
residency_router = APIRouter(prefix="/residency", tags=["compliance"])

AuditReader = Annotated[Principal, requires(Permission.AUDIT_READ)]
SettingsAdmin = Annotated[Principal, requires(Permission.SETTINGS_MANAGE)]
TimeQuery = Annotated[datetime | None, Query()]


def _aware(value: datetime | None, name: str) -> datetime | None:
    if value is not None and value.tzinfo is None:
        raise AppError(
            "VALIDATION_ERROR",
            "errors.audit.timezone_required",
            status_code=422,
            details={"field": name},
        )
    return value


def _range(stmt: Select[Any], since: datetime | None, until: datetime | None) -> Select[Any]:
    since, until = _aware(since, "since"), _aware(until, "until")
    if since is not None and until is not None and since >= until:
        raise AppError(
            "VALIDATION_ERROR",
            "errors.audit.bad_range",
            status_code=422,
            details={"field": "until"},
        )
    if since is not None:
        stmt = stmt.where(AuditEntry.ts >= since)
    if until is not None:
        stmt = stmt.where(AuditEntry.ts < until)
    return stmt


def _entry_out(entry: AuditEntry) -> AuditEntryOut:
    return AuditEntryOut(
        id=entry.id,
        ts=entry.ts,
        actor=entry.actor,
        action=entry.action,
        details=entry.details_json,
        prev_hash=entry.prev_hash,
        entry_hash=entry.entry_hash,
    )


@audit_router.get("")
def list_audit(
    principal: AuditReader,
    session: SessionDep,
    page: PageDep,
    since: TimeQuery = None,
    until: TimeQuery = None,
    actor: Annotated[str | None, Query(max_length=320)] = None,
    action: Annotated[str | None, Query(max_length=128)] = None,
) -> Page[AuditEntryOut]:
    """Audit_Log entries of the caller's Tenant, newest first (Req 12.4)."""
    stmt = _range(
        select(AuditEntry).where(AuditEntry.tenant_id == principal.tenant_id), since, until
    )
    if actor:
        stmt = stmt.where(AuditEntry.actor == actor)
    if action:
        stmt = stmt.where(AuditEntry.action == action)
    total = count_rows(session, stmt)
    rows = session.scalars(
        stmt.order_by(AuditEntry.id.desc()).limit(page.limit).offset(page.offset)
    )
    return Page[AuditEntryOut](
        items=[_entry_out(r) for r in rows], total=total, limit=page.limit, offset=page.offset
    )


@audit_router.get(
    "/export",
    response_class=Response,
    responses={
        200: {
            "content": {
                "text/csv": {"schema": {"type": "string"}},
                "application/x-ndjson": {"schema": {"type": "string"}},
            },
            "headers": {
                DIGEST_HEADER: {
                    "description": "SHA-256 of the response body, lowercase hex.",
                    "schema": {"type": "string"},
                },
                ENTRIES_HEADER: {"description": "Exported entries.", "schema": {"type": "integer"}},
            },
        }
    },
)
def export_audit(
    principal: AuditReader,
    session: SessionDep,
    since: TimeQuery = None,
    until: TimeQuery = None,
    format: Annotated[Literal["csv", "jsonl"], Query()] = "jsonl",
) -> Response:
    """Entries of ``[since, until)`` as CSV or JSON Lines with their SHA-256 (Req 14.6)."""
    stmt = _range(
        select(AuditEntry).where(AuditEntry.tenant_id == principal.tenant_id), since, until
    )
    result = export_entries(
        session.scalars(stmt.order_by(AuditEntry.id).execution_options(yield_per=500)), format
    )
    AuditLog(session).record(
        "audit.exported",
        principal.email,
        tenant_id=principal.tenant_id,
        since=None if since is None else since.isoformat(),
        until=None if until is None else until.isoformat(),
        format=format,
        entries=result.count,
        digest=result.digest,
    )
    session.commit()
    extension = "csv" if format == "csv" else "jsonl"
    return Response(
        result.content,
        media_type=result.media_type,
        headers={
            DIGEST_HEADER: result.digest,
            ENTRIES_HEADER: str(result.count),
            "Content-Disposition": f'attachment; filename="audit-log.{extension}"',
            "Cache-Control": "no-store",
        },
    )


# ----- residency --------------------------------------------------------------------------


def _residency_out(policy: ResidencyPolicy | None, regions: frozenset[str]) -> ResidencyOut:
    return ResidencyOut(
        enabled=policy is not None,
        allowed_regions=[] if policy is None else list(policy.allowed_regions),
        worker_regions=sorted(regions),
        updated_by=None if policy is None else policy.updated_by,
        updated_at=None if policy is None else policy.updated_at,
    )


def _policy(session: SessionDep, principal: Principal) -> ResidencyPolicy | None:
    return session.scalar(
        select(ResidencyPolicy).where(ResidencyPolicy.tenant_id == principal.tenant_id)
    )


@residency_router.get("")
def get_residency(
    principal: SettingsAdmin, session: SessionDep, registry: WorkerRegistryDep
) -> ResidencyOut:
    """The Tenant's Residency_Policy and the regions with a live worker (Req 14.1)."""
    return _residency_out(_policy(session, principal), registry.regions())


@residency_router.put("")
def put_residency(
    principal: SettingsAdmin,
    body: ResidencyPut,
    session: SessionDep,
    registry: WorkerRegistryDep,
) -> ResidencyOut:
    """Set or remove the Residency_Policy. Jobs already routed keep their region."""
    policy = _policy(session, principal)
    previous = None if policy is None else list(policy.allowed_regions)
    if not body.enabled:
        if policy is not None:
            session.delete(policy)
        policy = None
    elif policy is None:
        policy = ResidencyPolicy(
            tenant_id=principal.tenant_id,
            allowed_regions=list(body.allowed_regions),
            updated_by=principal.email,
        )
        session.add(policy)
    else:
        policy.allowed_regions = list(body.allowed_regions)
        policy.updated_by = principal.email
    session.flush()
    tenant = session.get(Tenant, principal.tenant_id)
    if tenant is not None:
        tenant.residency_policy_id = None if policy is None else policy.id
    AuditLog(session).record(
        "residency.updated",
        principal.email,
        tenant_id=principal.tenant_id,
        enabled=body.enabled,
        allowed_regions=list(body.allowed_regions) if body.enabled else [],
        previous_regions=previous,
    )
    session.commit()
    if policy is not None:
        session.refresh(policy)
    return _residency_out(policy, registry.regions())
