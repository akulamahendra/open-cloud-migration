"""Live job progress as Server-Sent Events (Req 12.6).

``GET /api/v1/jobs/{job_id}/progress`` sends one ``progress`` event right away and then one
every ``ProgressSettings.interval`` seconds (default 5 s, well inside the 10 s refresh the
frontend needs). Each event carries the job status and item counts by status. The stream
ends after the event that reports a terminal job status (completed, failed, cancelled), when
the job disappears, or after ``ProgressSettings.max_events`` events.

Each poll opens its own short session in a worker thread, so the stream holds no database
connection between events and never blocks the event loop.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from typing import Annotated, Final

import anyio
from fastapi import APIRouter
from fastapi.responses import StreamingResponse
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ocm.api.deps import (
    ProgressSettings,
    ProgressSettingsDep,
    SessionFactory,
    SessionFactoryDep,
    job_or_404,
)
from ocm.api.schemas import JobProgress, JobReport
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.db.models import ItemStatus, JobStatus, MigrationItem, MigrationJob
from ocm.reports.service import job_summary

__all__ = ["TERMINAL_JOB_STATUSES", "job_progress", "job_report", "router", "sse_event"]

TERMINAL_JOB_STATUSES: Final = frozenset(
    {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED}
)

router = APIRouter(prefix="/jobs", tags=["jobs"])


def job_progress(session: Session, job: MigrationJob) -> JobProgress:
    rows = session.execute(
        select(
            MigrationItem.status,
            func.count(),
            func.coalesce(func.sum(MigrationItem.size), 0),
        )
        .where(MigrationItem.job_id == job.id, MigrationItem.tenant_id == job.tenant_id)
        .group_by(MigrationItem.status)
    ).all()
    counts = dict.fromkeys(ItemStatus, 0)
    bytes_by_status = dict.fromkeys(ItemStatus, 0)
    for status, count, size in rows:
        counts[ItemStatus(status)] = int(count)
        bytes_by_status[ItemStatus(status)] = int(size)
    return JobProgress(
        job_id=job.id,
        status=job.status,
        counts=counts,
        total_items=sum(counts.values()),
        bytes_total=sum(bytes_by_status.values()),
        bytes_done=bytes_by_status[ItemStatus.DONE],
    )


def job_report(session: Session, job: MigrationJob) -> JobReport:
    progress = job_progress(session, job)
    errors = session.execute(
        select(MigrationItem.error_code, func.count())
        .where(
            MigrationItem.job_id == job.id,
            MigrationItem.tenant_id == job.tenant_id,
            MigrationItem.status == ItemStatus.FAILED,
        )
        .group_by(MigrationItem.error_code)
    ).all()
    summary = job_summary(session, job)
    return JobReport(
        **progress.model_dump(),
        errors_by_code={str(code or "UNKNOWN"): int(count) for code, count in errors},
        generated_at=datetime.now(UTC),
        duration_s=summary["duration_s"],
        throughput_bytes_per_s=summary["throughput_bytes_per_s"],
        throughput_items_per_s=summary["throughput_items_per_s"],
        started_at=job.started_at,
        finished_at=job.finished_at,
    )


def sse_event(event: str, data: str) -> str:
    # ``data`` is single-line JSON, so one ``data:`` field holds it.
    return f"event: {event}\ndata: {data}\n\n"


def _snapshot(
    factory: SessionFactory, tenant_id: uuid.UUID, job_id: uuid.UUID
) -> JobProgress | None:
    with factory() as session:
        from ocm.db.isolation import bind_scope

        bind_scope(session, tenant_id)
        job = session.scalar(
            select(MigrationJob).where(
                MigrationJob.id == job_id, MigrationJob.tenant_id == tenant_id
            )
        )
        return None if job is None else job_progress(session, job)


async def _events(
    factory: SessionFactory,
    settings: ProgressSettings,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
) -> AsyncIterator[str]:
    sent = 0
    while True:
        progress = await anyio.to_thread.run_sync(_snapshot, factory, tenant_id, job_id)
        if progress is None:
            yield sse_event("gone", f'{{"job_id":"{job_id}"}}')
            return
        yield sse_event("progress", progress.model_dump_json())
        sent += 1
        if progress.status in TERMINAL_JOB_STATUSES:
            return
        if settings.max_events is not None and sent >= settings.max_events:
            return
        await anyio.sleep(settings.interval)


@router.get(
    "/{job_id}/progress",
    response_class=StreamingResponse,
    responses={200: {"content": {"text/event-stream": {}}}},
)
def stream_progress(
    principal: Annotated[Principal, requires(Permission.JOBS_READ)],
    job_id: uuid.UUID,
    session: SessionDep,
    factory: SessionFactoryDep,
    settings: ProgressSettingsDep,
) -> StreamingResponse:
    job_or_404(session, principal, job_id)  # 404 before the stream starts
    return StreamingResponse(
        _events(factory, settings, principal.tenant_id, job_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )
