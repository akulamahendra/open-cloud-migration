"""``/api/v1/jobs/{job_id}/mappings`` and ``/permissions``: user mapping review (Req 5, 6).

Mappings come from CSV upload, manual entry, and case-insensitive exact email matching
over the imported directories (Req 5.2); CSV export uses the import format (Req 5.5).
Every change re-runs the MappingValidator, so a mapping to a missing destination account
is flagged invalid at once (Req 5.3), and the response carries the mapping gate that
``POST /jobs/{id}/run`` enforces (Req 5.4). The permission report lists the job's
``permission_results`` rows (Req 6.3, 6.4).

Mutations are audited by :class:`~ocm.mapping.users.UserMapper` and
:class:`~ocm.mapping.validator.MappingValidator` in the request's transaction.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query, Response
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.api.deps import PageDep, count_rows, job_or_404
from ocm.api.schemas import (
    AutoMatchOut,
    MappingConfirm,
    MappingCsvImport,
    MappingCsvIssue,
    MappingCsvResult,
    MappingGate,
    MappingList,
    MappingPut,
    MappingValidation,
    Page,
    PermissionResultOut,
    UserMappingOut,
)
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.db.mapping import UserMapping
from ocm.db.models import MigrationJob
from ocm.db.permissions import PermissionOutcome, PermissionRecord
from ocm.errors import AppError
from ocm.mapping.gate import job_gate
from ocm.mapping.users import InvalidIdentityError, UserMapper
from ocm.mapping.validator import MappingValidator

__all__ = ["router"]

router = APIRouter(prefix="/jobs/{job_id}", tags=["mappings"])

Reader = Annotated[Principal, requires(Permission.JOBS_READ)]
Writer = Annotated[Principal, requires(Permission.JOBS_WRITE)]


def _gate(session: Session, job: MigrationJob) -> MappingGate:
    decision = job_gate(session, job)
    return MappingGate(required=decision.required, ready=decision.ready, **decision.details())


def _list(session: Session, job: MigrationJob) -> MappingList:
    items = [UserMappingOut.model_validate(m) for m in UserMapper(session).mappings(job)]
    return MappingList(items=items, total=len(items), gate=_gate(session, job))


def _revalidate(session: Session, job: MigrationJob, principal: Principal) -> None:
    MappingValidator(session).validate_job(job, actor=principal.email)


@router.get("/mappings")
def list_mappings(principal: Reader, job_id: uuid.UUID, session: SessionDep) -> MappingList:
    """The job's mappings with invalid flags, and whether the job may start."""
    return _list(session, job_or_404(session, principal, job_id))


@router.get(
    "/mappings/export",
    response_class=Response,
    responses={200: {"content": {"text/csv": {"schema": {"type": "string"}}}}},
)
def export_mappings(principal: Reader, job_id: uuid.UUID, session: SessionDep) -> Response:
    """The job's mappings as CSV, in the import format (Req 5.5)."""
    job = job_or_404(session, principal, job_id)
    return Response(
        UserMapper(session).export_csv(job),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="mappings-{job_id}.csv"'},
    )


@router.post("/mappings/import")
def import_mappings(
    principal: Writer, job_id: uuid.UUID, body: MappingCsvImport, session: SessionDep
) -> MappingCsvResult:
    """Apply a CSV file, all rows or none (``422 MAPPING_CSV_INVALID`` lists the issues)."""
    job = job_or_404(session, principal, job_id)
    result = UserMapper(session).import_csv(job, body.csv, actor=principal.email)
    if not result.ok:
        session.rollback()
        issues = [
            MappingCsvIssue(line=e.line, code=e.code, message=e.message, column=e.column)
            for e in result.errors
        ]
        raise AppError(
            "MAPPING_CSV_INVALID",
            "errors.mapping.csv_invalid",
            status_code=422,
            details={"errors": [i.model_dump() for i in issues]},
        )
    _revalidate(session, job, principal)
    session.commit()
    return MappingCsvResult(
        created=result.created, updated=result.updated, unchanged=result.unchanged
    )


@router.put("/mappings")
def put_mapping(
    principal: Writer, job_id: uuid.UUID, body: MappingPut, session: SessionDep
) -> UserMappingOut:
    """Manually map one source user; manual mappings are confirmed (Req 5.2)."""
    job = job_or_404(session, principal, job_id)
    try:
        mapping = UserMapper(session).set(
            job, body.source_identity, body.dest_identity, actor=principal.email
        )
    except InvalidIdentityError as exc:
        session.rollback()
        raise AppError(
            "INVALID_IDENTITY",
            "errors.mapping.invalid_identity",
            status_code=422,
            details={"field": exc.field, "problem": exc.problem},
        ) from None
    _revalidate(session, job, principal)
    session.commit()
    session.refresh(mapping)
    return UserMappingOut.model_validate(mapping)


@router.delete("/mappings/{mapping_id}", status_code=204)
def delete_mapping(
    principal: Writer, job_id: uuid.UUID, mapping_id: uuid.UUID, session: SessionDep
) -> Response:
    job = job_or_404(session, principal, job_id)
    mapping = session.scalar(
        select(UserMapping).where(
            UserMapping.id == mapping_id,
            UserMapping.job_id == job.id,
            UserMapping.tenant_id == principal.tenant_id,
        )
    )
    if mapping is None or not UserMapper(session).unset(
        job, mapping.source_identity, actor=principal.email
    ):
        raise AppError("MAPPING_NOT_FOUND", "errors.mapping.not_found", status_code=404)
    session.commit()
    return Response(status_code=204)


@router.post("/mappings/confirm")
def confirm_mappings(
    principal: Writer, job_id: uuid.UUID, body: MappingConfirm, session: SessionDep
) -> MappingList:
    """Confirm the listed mappings, or all of them (Req 5.4)."""
    job = job_or_404(session, principal, job_id)
    mapper = UserMapper(session)
    identities = (
        [m.source_identity for m in mapper.mappings(job)] if body.all else body.source_identities
    )
    mapper.confirm(job, identities, actor=principal.email)
    session.commit()
    return _list(session, job)


@router.post("/mappings/auto-match")
def auto_match_mappings(principal: Writer, job_id: uuid.UUID, session: SessionDep) -> AutoMatchOut:
    """Propose unconfirmed mappings by case-insensitive exact email (Req 5.2)."""
    job = job_or_404(session, principal, job_id)
    result = UserMapper(session).auto_match(job, actor=principal.email)
    _revalidate(session, job, principal)
    session.commit()
    return AutoMatchOut(
        created=result.created,
        updated=result.updated,
        unchanged=result.unchanged,
        kept_explicit=result.kept_explicit,
    )


@router.post("/mappings/validate")
def validate_mappings(
    principal: Writer, job_id: uuid.UUID, session: SessionDep
) -> MappingValidation:
    """Check every mapping's destination account against the imported directory (Req 5.3)."""
    job = job_or_404(session, principal, job_id)
    result = MappingValidator(session).validate_job(job, actor=principal.email)
    session.commit()
    return MappingValidation(
        valid=result.valid,
        invalid=result.invalid,
        unvalidated=result.unvalidated,
        changed=result.changed,
        directory_imported=result.directory_imported,
    )


@router.get("/permissions")
def list_permission_results(
    principal: Annotated[Principal, requires(Permission.REPORTS_READ)],
    job_id: uuid.UUID,
    session: SessionDep,
    page: PageDep,
    outcome: Annotated[PermissionOutcome | None, Query()] = None,
) -> Page[PermissionResultOut]:
    """The permission report: one row per source permission considered (Req 6.3, 6.4)."""
    job_or_404(session, principal, job_id)
    stmt = select(PermissionRecord).where(
        PermissionRecord.job_id == job_id, PermissionRecord.tenant_id == principal.tenant_id
    )
    if outcome is not None:
        stmt = stmt.where(PermissionRecord.outcome == outcome)
    total = count_rows(session, stmt)
    rows = session.scalars(
        stmt.order_by(PermissionRecord.created_at, PermissionRecord.id)
        .limit(page.limit)
        .offset(page.offset)
    ).all()
    return Page(
        items=[PermissionResultOut.model_validate(r) for r in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )
