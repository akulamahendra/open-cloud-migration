"""Publish pending starts after commit. Delivery is at least once."""

from collections.abc import Callable

from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.celery_app import celery_app
from ocm.db.models import JobKind, JobStatus, MigrationJob
from ocm.db.session import get_engine
from ocm.engine.passes import delta_task_name, start_task_name


def drain(session: Session, send: Callable[[str, str], None]) -> int:
    delivered = 0
    for _ in range(100):
        row = session.scalar(
            select(MigrationJob)
            .where(
                MigrationJob.pending_dispatch.is_not(None), MigrationJob.status != JobStatus.PAUSED
            )
            .order_by(MigrationJob.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        if row is None or row.pending_dispatch is None:
            session.rollback()
            break
        mode, kind, _id = row.pending_dispatch.split(":")
        if mode == "delta" and row.status == JobStatus.COMPLETED:
            send(delta_task_name(JobKind(kind)), str(row.id))
            delivered += 1
        elif mode == "start" and row.status in (JobStatus.ENUMERATING, JobStatus.RUNNING):
            send(start_task_name(JobKind(kind)), str(row.id))
            delivered += 1
        row.pending_dispatch = None
        session.commit()
    return delivered


@celery_app.task(name="ocm.engine.recover_dispatch")
def recover_dispatch() -> int:
    def publish(name: str, key: str) -> None:
        celery_app.send_task(name, args=(key,))

    with Session(get_engine()) as session:
        return drain(session, publish)
