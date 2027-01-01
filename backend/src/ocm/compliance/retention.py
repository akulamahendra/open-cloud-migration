"""Item-level metadata retention (Req 14.7; design: ``RetentionJob``).

:func:`purge_item_metadata` deletes item-level rows created before ``cutoff``:
Migration_Items and the rows that describe them (write records, permission results,
validation results), validation runs, rollback runs (their per-item reports), stored
reports (assessments list item paths), and concurrency events.

It never touches ``audit_log``, and it keeps everything that belongs to a job that can still
run (pending, enumerating, running, paused, blocked_residency): purging those would lose
the state needed to finish or resume the job. Their rows are purged once the job is
completed, failed, or cancelled.

Children are deleted explicitly before their parents, so the purge does not depend on
``ON DELETE CASCADE`` being enforced (SQLite only enforces it with a PRAGMA).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final

import structlog
from sqlalchemy import Delete, delete, select
from sqlalchemy.orm import Session

from ocm.db.compliance import Report, ValidationResult, ValidationRun
from ocm.db.models import JobStatus, MigrationItem, MigrationJob, WriteRecord
from ocm.db.permissions import PermissionRecord
from ocm.db.scheduling import ConcurrencyEvent, RollbackRun
from ocm.engine.retry import utcnow

__all__ = [
    "ITEM_LEVEL_TABLES",
    "RETAINED_JOB_STATUSES",
    "RetentionResult",
    "purge_item_metadata",
    "run_retention",
]

_log = structlog.get_logger(__name__)

RETAINED_JOB_STATUSES: Final = frozenset(
    {
        JobStatus.PENDING,
        JobStatus.ENUMERATING,
        JobStatus.RUNNING,
        JobStatus.PAUSED,
        JobStatus.BLOCKED_RESIDENCY,
    }
)
ITEM_LEVEL_TABLES: Final = (
    "validation_results",
    "permission_results",
    "write_records",
    "migration_items",
    "validation_runs",
    "rollback_runs",
    "reports",
    "concurrency_events",
)


@dataclass(frozen=True, slots=True)
class RetentionResult:
    cutoff: datetime
    deleted: dict[str, int] = field(default_factory=dict)

    @property
    def total(self) -> int:
        return sum(self.deleted.values())


def _rowcount(result: Any) -> int:
    return int(getattr(result, "rowcount", 0) or 0)


def purge_item_metadata(session: Session, cutoff: datetime) -> RetentionResult:
    """Delete item-level rows created before ``cutoff`` (module docstring); commits."""
    finished_jobs = select(MigrationJob.id).where(MigrationJob.status.not_in(RETAINED_JOB_STATUSES))
    old_items = select(MigrationItem.id).where(
        MigrationItem.created_at < cutoff, MigrationItem.job_id.in_(finished_jobs)
    )
    old_runs = select(ValidationRun.id).where(
        ValidationRun.created_at < cutoff, ValidationRun.job_id.in_(finished_jobs)
    )
    statements: list[tuple[str, Delete]] = [
        (
            "validation_results",
            delete(ValidationResult).where(
                ValidationResult.job_id.in_(finished_jobs),
                (ValidationResult.created_at < cutoff)
                | ValidationResult.item_id.in_(old_items)
                | ValidationResult.run_id.in_(old_runs),
            ),
        ),
        (
            "permission_results",
            delete(PermissionRecord).where(
                PermissionRecord.job_id.in_(finished_jobs),
                (PermissionRecord.created_at < cutoff) | PermissionRecord.item_id.in_(old_items),
            ),
        ),
        (
            "write_records",
            delete(WriteRecord).where(
                (WriteRecord.created_at < cutoff) | WriteRecord.item_id.in_(old_items),
                WriteRecord.item_id.in_(
                    select(MigrationItem.id).where(MigrationItem.job_id.in_(finished_jobs))
                ),
            ),
        ),
        (
            "migration_items",
            delete(MigrationItem).where(
                MigrationItem.created_at < cutoff, MigrationItem.job_id.in_(finished_jobs)
            ),
        ),
        (
            "validation_runs",
            delete(ValidationRun).where(
                ValidationRun.created_at < cutoff, ValidationRun.job_id.in_(finished_jobs)
            ),
        ),
        (
            "rollback_runs",
            delete(RollbackRun).where(
                RollbackRun.requested_at < cutoff, RollbackRun.job_id.in_(finished_jobs)
            ),
        ),
        (
            "reports",
            delete(Report).where(Report.created_at < cutoff, Report.job_id.in_(finished_jobs)),
        ),
        (
            "concurrency_events",
            delete(ConcurrencyEvent).where(
                ConcurrencyEvent.ts < cutoff, ConcurrencyEvent.job_id.in_(finished_jobs)
            ),
        ),
    ]
    deleted: dict[str, int] = {}
    for table, stmt in statements:
        deleted[table] = _rowcount(
            session.execute(stmt.execution_options(synchronize_session=False))
        )
    session.commit()
    result = RetentionResult(cutoff, deleted)
    _log.info("retention_purged", cutoff=cutoff.isoformat(), **deleted)
    return result


def run_retention(
    session: Session,
    retention_days: int | None,
    *,
    clock: Callable[[], datetime] = utcnow,
) -> RetentionResult | None:
    """Purge with ``cutoff = now - retention_days``; ``None`` days disables the purge."""
    if retention_days is None:
        return None
    if retention_days < 1:
        raise ValueError("retention period must be at least one day")
    return purge_item_metadata(session, clock() - timedelta(days=retention_days))
