"""``/api/v1/jobs/{job_id}/items`` and ``/api/v1/jobs/{job_id}/batches``.

Items are read-only here; the engine owns their state. A Batch is a named subset of a job's
items; its rollback is in :mod:`ocm.api.rollback`.
"""

from __future__ import annotations

import uuid
from typing import Annotated

from fastapi import APIRouter, Query
from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from ocm.api.deps import PageDep, count_rows, job_or_404
from ocm.api.schemas import BatchCreate, BatchOut, ItemOut, Page
from ocm.audit import AuditLog
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.db.models import Batch, ItemStatus, MigrationItem
from ocm.errors import AppError

__all__ = ["router"]

router = APIRouter(prefix="/jobs/{job_id}", tags=["items"])

Reader = Annotated[Principal, requires(Permission.JOBS_READ)]
Writer = Annotated[Principal, requires(Permission.JOBS_WRITE)]


def _item_out(item: MigrationItem) -> ItemOut:
    return ItemOut.model_validate(item)


def _batch_out(batch: Batch, item_count: int) -> BatchOut:
    return BatchOut(
        id=batch.id,
        job_id=batch.job_id,
        name=batch.name,
        status=batch.status,
        validated_at=batch.validated_at,
        created_at=batch.created_at,
        item_count=item_count,
    )


def _batch_or_404(
    session: Session, principal: Principal, job_id: uuid.UUID, batch_id: uuid.UUID
) -> Batch:
    batch = session.scalar(
        select(Batch).where(
            Batch.id == batch_id, Batch.job_id == job_id, Batch.tenant_id == principal.tenant_id
        )
    )
    if batch is None:
        raise AppError("BATCH_NOT_FOUND", "errors.batch_not_found", status_code=404)
    return batch


def _item_counts(session: Session, batch_ids: list[uuid.UUID]) -> dict[uuid.UUID, int]:
    if not batch_ids:
        return {}
    rows = session.execute(
        select(MigrationItem.batch_id, func.count())
        .where(MigrationItem.batch_id.in_(batch_ids))
        .group_by(MigrationItem.batch_id)
    ).all()
    return {batch_id: int(count) for batch_id, count in rows if batch_id is not None}


# ----- items ----------------------------------------------------------------------------


@router.get("/items")
def list_items(
    principal: Reader,
    job_id: uuid.UUID,
    session: SessionDep,
    page: PageDep,
    status: Annotated[ItemStatus | None, Query()] = None,
    batch_id: Annotated[uuid.UUID | None, Query()] = None,
    error_code: Annotated[str | None, Query(max_length=64)] = None,
) -> Page[ItemOut]:
    job_or_404(session, principal, job_id)
    stmt = select(MigrationItem).where(
        MigrationItem.job_id == job_id, MigrationItem.tenant_id == principal.tenant_id
    )
    if status is not None:
        stmt = stmt.where(MigrationItem.status == status)
    if batch_id is not None:
        stmt = stmt.where(MigrationItem.batch_id == batch_id)
    if error_code is not None:
        stmt = stmt.where(MigrationItem.error_code == error_code)
    total = count_rows(session, stmt)
    rows = session.scalars(
        stmt.order_by(MigrationItem.source_path, MigrationItem.id)
        .limit(page.limit)
        .offset(page.offset)
    ).all()
    return Page(
        items=[_item_out(i) for i in rows], total=total, limit=page.limit, offset=page.offset
    )


@router.get("/items/{item_id}")
def get_item(
    principal: Reader, job_id: uuid.UUID, item_id: uuid.UUID, session: SessionDep
) -> ItemOut:
    item = session.scalar(
        select(MigrationItem).where(
            MigrationItem.id == item_id,
            MigrationItem.job_id == job_id,
            MigrationItem.tenant_id == principal.tenant_id,
        )
    )
    if item is None:
        raise AppError("ITEM_NOT_FOUND", "errors.item_not_found", status_code=404)
    return _item_out(item)


# ----- batches --------------------------------------------------------------------------


@router.get("/batches")
def list_batches(
    principal: Reader, job_id: uuid.UUID, session: SessionDep, page: PageDep
) -> Page[BatchOut]:
    job_or_404(session, principal, job_id)
    stmt = select(Batch).where(Batch.job_id == job_id, Batch.tenant_id == principal.tenant_id)
    total = count_rows(session, stmt)
    rows = session.scalars(
        stmt.order_by(Batch.created_at, Batch.id).limit(page.limit).offset(page.offset)
    ).all()
    counts = _item_counts(session, [b.id for b in rows])
    return Page(
        items=[_batch_out(b, counts.get(b.id, 0)) for b in rows],
        total=total,
        limit=page.limit,
        offset=page.offset,
    )


@router.post("/batches", status_code=201)
def create_batch(
    principal: Writer, job_id: uuid.UUID, body: BatchCreate, session: SessionDep
) -> BatchOut:
    """Create a Batch and move the listed items of this job into it."""
    job_or_404(session, principal, job_id)
    item_ids = list(dict.fromkeys(body.item_ids))
    if item_ids:
        found = set(
            session.scalars(
                select(MigrationItem.id).where(
                    MigrationItem.id.in_(item_ids),
                    MigrationItem.job_id == job_id,
                    MigrationItem.tenant_id == principal.tenant_id,
                )
            )
        )
        missing = [str(i) for i in item_ids if i not in found]
        if missing:
            raise AppError(
                "ITEM_NOT_FOUND",
                "errors.item_not_found",
                status_code=404,
                details={"item_ids": missing[:20], "missing": len(missing)},
            )
    batch = Batch(tenant_id=principal.tenant_id, job_id=job_id, name=body.name)
    session.add(batch)
    session.flush()
    if item_ids:
        session.execute(
            update(MigrationItem)
            .where(MigrationItem.id.in_(item_ids), MigrationItem.job_id == job_id)
            .values(batch_id=batch.id)
            .execution_options(synchronize_session=False)
        )
    AuditLog(session).record(
        "batch.created",
        principal.email,
        tenant_id=principal.tenant_id,
        job_id=str(job_id),
        batch_id=str(batch.id),
        name=body.name,
        item_count=len(item_ids),
    )
    session.commit()
    return _batch_out(batch, len(item_ids))


@router.get("/batches/{batch_id}")
def get_batch(
    principal: Reader, job_id: uuid.UUID, batch_id: uuid.UUID, session: SessionDep
) -> BatchOut:
    batch = _batch_or_404(session, principal, job_id, batch_id)
    return _batch_out(batch, _item_counts(session, [batch.id]).get(batch.id, 0))
