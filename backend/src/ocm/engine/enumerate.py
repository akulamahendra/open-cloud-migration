"""Enumeration: stream a job's source scope into ``migration_items`` (Req 2.2, 2.13).

Each :class:`ItemMeta` becomes one Migration_Item. Rows are inserted in batches with
``ON CONFLICT (job_id, source_id) DO NOTHING`` (PostgreSQL) or SQLite's equivalent
``INSERT ... ON CONFLICT DO NOTHING``, so enumerating the same scope again, or resuming
after a worker crash, adds only nodes that are not yet recorded and never duplicates one.

This module holds the database logic and takes the session and the source explicitly, so
tests can run it on SQLite with the in-memory fake connectors. The Celery wrapper is in
:mod:`ocm.engine.tasks`.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol, cast

from sqlalchemy import Insert, Table
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from ocm.connectors.interface import ItemMeta, Scope
from ocm.db.models import JobStatus, MigrationItem, MigrationJob
from ocm.engine.item_meta import meta_to_json

DEFAULT_BATCH_SIZE = 500

# Jobs in these states may be (re-)enumerated. ``enumerating`` and ``running`` cover a
# redelivered task after a worker crash and an explicit re-enumeration of a running job.
ENUMERABLE_STATUSES = frozenset({JobStatus.PENDING, JobStatus.ENUMERATING, JobStatus.RUNNING})

_CONFLICT_COLUMNS = ("job_id", "source_id")


class ItemSource(Protocol):
    """Anything that can enumerate a scope: a Connector or a ConnectorClient."""

    def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]: ...


class JobNotEnumerableError(Exception):
    """The job is paused, cancelled, completed, or failed, so it must not be enumerated."""

    def __init__(self, job_id: object, status: JobStatus) -> None:
        super().__init__(f"job {job_id} is {status.value}; enumeration not allowed")
        self.job_id = job_id
        self.status = status


@dataclass(frozen=True, slots=True)
class EnumerationResult:
    seen: int  # ItemMeta received from the source
    inserted: int  # new Migration_Items; seen - inserted were already recorded


def scope_from_json(scope_json: Mapping[str, Any] | None) -> Scope:
    """Build a :class:`Scope` from ``migration_jobs.scope_json``.

    Recognized keys: ``root_ids`` (list of source ids) and ``modified_since`` (ISO 8601).
    """
    if not scope_json:
        return Scope()
    raw_roots = scope_json.get("root_ids") or ()
    if isinstance(raw_roots, str) or not isinstance(raw_roots, Sequence):
        raise ValueError("scope_json.root_ids must be a list of ids")
    raw_since = scope_json.get("modified_since")
    if raw_since is not None and not isinstance(raw_since, str):
        raise ValueError("scope_json.modified_since must be an ISO 8601 string")
    return Scope(
        root_ids=tuple(str(r) for r in raw_roots),
        modified_since=datetime.fromisoformat(raw_since) if raw_since else None,
    )


def item_row(job: MigrationJob, meta: ItemMeta) -> dict[str, Any]:
    """Column values for the Migration_Item that represents ``meta`` in ``job``."""
    return {
        "tenant_id": job.tenant_id,
        "job_id": job.id,
        "source_id": meta.source_id,
        "source_parent_id": meta.parent_id,
        "source_path": meta.path,
        "source_meta_json": meta_to_json(meta),
        "type": meta.type.value,
        "size": meta.size,
        "source_hash": meta.hash,
        "owner_source_user": meta.owner,
    }


def _insert_ignore(session: Session, table: Table) -> Insert:
    dialect = session.get_bind().dialect.name
    if dialect == "postgresql":
        return postgresql.insert(table).on_conflict_do_nothing(index_elements=_CONFLICT_COLUMNS)
    if dialect == "sqlite":
        return sqlite.insert(table).on_conflict_do_nothing(index_elements=_CONFLICT_COLUMNS)
    raise NotImplementedError(f"insert-or-ignore not implemented for dialect {dialect!r}")


def insert_items(session: Session, rows: Sequence[Mapping[str, Any]]) -> int:
    """Insert Migration_Item rows, skipping existing ``(job_id, source_id)``; return new count."""
    if not rows:
        return 0
    table = cast(Table, MigrationItem.__table__)
    stmt = _insert_ignore(session, table).returning(table.c.id)
    return len(session.execute(stmt, list(rows)).all())


async def enumerate_into(
    session: Session,
    job: MigrationJob,
    source: ItemSource,
    *,
    batch_size: int = DEFAULT_BATCH_SIZE,
    commit: bool = False,
) -> EnumerationResult:
    """Enumerate ``job``'s scope from ``source`` into ``migration_items``.

    Sets the job to ``enumerating`` while streaming and to ``running`` once every node is
    recorded. With ``commit=True`` each batch is committed, so a crash keeps the progress
    made so far and a redelivered task skips it; otherwise the caller owns the transaction
    and rows are only flushed.

    Raises :class:`JobNotEnumerableError` for paused or terminal jobs. Source errors
    propagate with the job left in ``enumerating``, so a retry resumes idempotently.
    """
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    if job.status not in ENUMERABLE_STATUSES:
        raise JobNotEnumerableError(job.id, job.status)

    def checkpoint() -> None:
        if commit:
            session.commit()
        else:
            session.flush()

    job.status = JobStatus.ENUMERATING
    checkpoint()

    scope = scope_from_json(job.scope_json)
    seen = inserted = 0
    batch: dict[str, dict[str, Any]] = {}  # keyed by source_id: a batch never repeats a key
    async for meta in source.enumerate(scope):
        seen += 1
        batch.setdefault(meta.source_id, item_row(job, meta))
        if len(batch) >= batch_size:
            inserted += insert_items(session, list(batch.values()))
            batch.clear()
            checkpoint()
    inserted += insert_items(session, list(batch.values()))

    job.status = JobStatus.RUNNING
    checkpoint()
    return EnumerationResult(seen=seen, inserted=inserted)
