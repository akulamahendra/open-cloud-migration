"""Delta passes: DeltaPlanner, ConflictResolver, and deletion-sync (Req 7.1-7.4).

A Delta_Pass transfers only the items created or modified at the source since the previous
successful pass (design: Phase 4).

**Selection** (:class:`DeltaPlanner`). When the source declares ``CHANGE_FEED`` and the job
has a committed ``delta_cursor``, the planner reads ``changes(cursor)`` and keeps the last
change per item. Otherwise it enumerates the scope and compares each item's ``created_at``
and ``modified_at`` with the high-water mark ``delta_high_water_at`` (strictly later means
changed); known items that are no longer enumerated were deleted. Both strategies measure
"since the previous pass" from the same point, the start of that pass: the feed cursor is
captured before the pass reads the source, and the high-water mark is the pass start time.
So on the same history they select the same items (Property 20).

**Commit on success.** A pass records its new position in ``pass_cursor`` and
``pass_started_at``. :func:`commit_pass` promotes them to ``delta_cursor`` and
``delta_high_water_at`` when the job reaches ``completed``; a pass that is cancelled or
never completes leaves the previous position, so the next pass reads its changes again.
Items that failed are re-queued by the next pass.

**Conflicts** (:class:`ConflictResolver`, Req 7.3). A changed item that already exists at
the destination follows the job's ``conflict`` policy: ``overwrite`` and ``keep_both``
re-queue it (``transfer_item`` then replaces it or writes a second copy), ``skip`` leaves it
unchanged.

**Deletion-sync** (Req 7.4). With ``options_json.deletion_sync`` enabled, the destination
object of every source-deleted item is deleted, children first, and recorded as
``WriteRecord(action="deleted")``; the item ends ``skipped`` with ``SOURCE_DELETED``.
Without it, destination objects are left alone.
"""

from __future__ import annotations

import enum
import uuid
from collections.abc import AsyncIterator, Callable, Collection, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal, Protocol, cast

import structlog
from sqlalchemy import CursorResult, exists, select, update
from sqlalchemy.orm import Session

from ocm.connectors.interface import (
    Capability,
    Change,
    ConflictPolicy,
    ConnectorError,
    DestRef,
    ItemMeta,
    ItemNotFoundError,
    Scope,
)
from ocm.db.models import (
    ItemStatus,
    JobStatus,
    MigrationItem,
    MigrationJob,
    WriteAction,
    WriteRecord,
)
from ocm.engine.enumerate import insert_items, item_row, scope_from_json
from ocm.engine.retry import utcnow
from ocm.engine.transfer import TransferOptions

__all__ = [
    "DELETE_FAILED",
    "SOURCE_DELETED",
    "ChangeSet",
    "ConflictResolution",
    "ConflictResolver",
    "DeltaNotAllowedError",
    "DeltaPlanner",
    "DeltaResult",
    "DeltaStrategy",
    "begin_initial_pass",
    "changes_by_feed",
    "changes_by_timestamp",
    "commit_pass",
    "feed_start_cursor",
]

_log = structlog.get_logger(__name__)

SOURCE_DELETED: Final = "SOURCE_DELETED"
DELETE_FAILED: Final = "DELETE_FAILED"
DeltaStrategy = Literal["change_feed", "timestamp"]
# A delta pass starts only from a completed job (the previous pass ended).
DELTA_START_STATUSES: Final = frozenset({JobStatus.COMPLETED})


class DeltaSource(Protocol):
    """What the planner reads: a Connector or a ConnectorClient."""

    def supports(self, capability: Capability) -> bool: ...

    def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]: ...

    def changes(self, cursor: str | None) -> AsyncIterator[Change]: ...


class DeletionTarget(Protocol):
    async def delete(self, ref: DestRef) -> None: ...


@dataclass(frozen=True, slots=True)
class ChangeSet:
    """Items to transfer and items deleted at the source since the previous pass."""

    strategy: DeltaStrategy
    changed: Mapping[str, ItemMeta]
    deleted: frozenset[str]
    cursor: str | None = None  # feed position after the last change read


async def feed_start_cursor(source: object) -> str | None:
    """The source's change-feed position "now", or None when it cannot report one.

    Connectors expose it as ``latest_cursor()`` (Dropbox, the fakes) or ``start_cursor()``
    (Google Drive); a ConnectorClient is unwrapped to its connector. Connectors without
    either start from a timestamp pass and switch to the feed once a pass has read it.
    """
    supports = getattr(source, "supports", None)
    if not callable(supports) or not supports(Capability.CHANGE_FEED):
        return None
    target = getattr(source, "connector", source)
    for name in ("latest_cursor", "start_cursor"):
        method = getattr(target, name, None)
        if callable(method):
            return str(await cast(Callable[[], Any], method)())
    return None


def _in_scope(
    meta: ItemMeta, known: Collection[str], roots: Collection[str], accepted: Collection[str]
) -> bool:
    if not roots or meta.source_id in known or meta.source_id in roots:
        return True
    parent = meta.parent_id
    return parent is not None and (parent in known or parent in roots or parent in accepted)


async def changes_by_feed(
    source: DeltaSource,
    cursor: str | None,
    known: Collection[str],
    scope: Scope | None = None,
) -> ChangeSet:
    """Read the change feed after ``cursor``; the last change of each item wins."""
    roots = frozenset((scope or Scope()).root_ids)
    last: dict[str, Change] = {}
    position = cursor
    async for change in source.changes(cursor):
        last.pop(change.source_id, None)  # keep feed order of the latest change
        last[change.source_id] = change
        position = change.cursor
    changed: dict[str, ItemMeta] = {}
    deleted: set[str] = set()
    for source_id, change in last.items():
        if change.kind == "deleted" or change.item is None:
            if source_id in known:
                deleted.add(source_id)
        elif _in_scope(change.item, known, roots, changed):
            changed[source_id] = change.item
    return ChangeSet("change_feed", changed, frozenset(deleted), position)


def _aware(value: datetime) -> datetime:
    # SQLite returns naive datetimes; every stored time is UTC.
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def _after(value: datetime | None, since: datetime | None) -> bool:
    if since is None:
        return True
    return value is not None and _aware(value) > _aware(since)


async def changes_by_timestamp(
    source: DeltaSource,
    scope: Scope,
    since: datetime | None,
    known: Collection[str],
) -> ChangeSet:
    """Enumerate the scope and keep items created or modified strictly after ``since``.

    Items not recorded yet are new. Known items missing from the enumeration were deleted.
    """
    seen: set[str] = set()
    changed: dict[str, ItemMeta] = {}
    # The whole scope is read: deletions are found only by their absence.
    async for meta in source.enumerate(Scope(root_ids=scope.root_ids)):
        seen.add(meta.source_id)
        if (
            meta.source_id not in known
            or _after(meta.modified_at, since)
            or _after(meta.created_at, since)
        ):
            changed[meta.source_id] = meta
    deleted = frozenset(k for k in known if k not in seen)
    return ChangeSet("timestamp", changed, deleted)


class ConflictResolution(enum.StrEnum):
    TRANSFER = "transfer"  # re-queue; transfer_item applies overwrite or keep_both
    SKIP = "skip"  # leave the destination item unchanged


@dataclass(frozen=True, slots=True)
class ConflictResolver:
    """Applies the job's conflict policy to a changed item (Req 7.3)."""

    policy: ConflictPolicy = "overwrite"

    def resolve(self, exists_at_destination: bool) -> ConflictResolution:
        if exists_at_destination and self.policy == "skip":
            return ConflictResolution.SKIP
        return ConflictResolution.TRANSFER


class DeltaNotAllowedError(Exception):
    """The job cannot start a Delta_Pass in its current state."""

    def __init__(self, job_id: uuid.UUID, reason: str) -> None:
        super().__init__(f"job {job_id}: delta pass not allowed ({reason})")
        self.job_id = job_id
        self.reason = reason


@dataclass(frozen=True, slots=True)
class DeltaResult:
    job_id: uuid.UUID
    strategy: DeltaStrategy
    created: int = 0  # new items recorded
    requeued: int = 0  # changed items re-queued (overwrite or keep_both)
    skipped: int = 0  # changed items left alone by the skip policy
    retried: int = 0  # failed items of earlier passes re-queued
    deleted: int = 0  # destination objects deleted by deletion-sync
    delete_failed: int = 0
    deleted_ids: tuple[str, ...] = field(default=())


def _deletion_sync(options: Mapping[str, Any] | None) -> bool:
    value = (options or {}).get("deletion_sync", False)
    if not isinstance(value, bool):
        raise ValueError("options_json.deletion_sync must be a boolean")
    return value


def _rowcount(result: object) -> int:
    return cast(CursorResult[Any], result).rowcount


def _requeue_values() -> dict[str, Any]:
    return {
        "status": ItemStatus.PENDING,
        "error_code": None,
        "failure_count": 0,
        "claimed_at": None,
        "next_attempt_at": None,
    }


def _depth(path: str | None) -> int:
    return (path or "").count("/")


@dataclass
class DeltaPlanner:
    """Plans and starts one Delta_Pass of a completed job (module docstring)."""

    clock: Callable[[], datetime] = utcnow

    async def select(self, session: Session, job: MigrationJob, source: DeltaSource) -> ChangeSet:
        """Choose the strategy and read the changes; no database writes."""
        known = set(
            session.scalars(
                select(MigrationItem.source_id).where(
                    MigrationItem.job_id == job.id,
                    MigrationItem.error_code.is_distinct_from(SOURCE_DELETED),
                )
            )
        )
        scope = scope_from_json(job.scope_json)
        if source.supports(Capability.CHANGE_FEED) and job.delta_cursor is not None:
            return await changes_by_feed(source, job.delta_cursor, known, scope)
        since = job.delta_high_water_at or job.last_pass_at
        return await changes_by_timestamp(source, scope, since, known)

    async def run(
        self,
        session: Session,
        job_id: uuid.UUID,
        source: DeltaSource,
        dest: DeletionTarget,
    ) -> DeltaResult:
        """Select changes, re-queue items, sync deletions, and set the job ``running``."""
        job = session.get(MigrationJob, job_id, populate_existing=True)
        if job is None:
            raise LookupError(f"migration job {job_id} not found")
        if job.status not in DELTA_START_STATUSES:
            raise DeltaNotAllowedError(job_id, f"status {job.status.value}")
        if job.last_pass_at is None and job.delta_high_water_at is None:
            raise DeltaNotAllowedError(job_id, "no successful pass yet")
        try:
            opts = TransferOptions.from_json(job.options_json)
            deletion_sync = _deletion_sync(job.options_json)
        except (TypeError, ValueError) as exc:
            raise DeltaNotAllowedError(job_id, str(exc)) from None

        started = self.clock()
        start_cursor = None
        if job.delta_cursor is None:  # timestamp pass: start using the feed from now on
            start_cursor = await feed_start_cursor(source)
        changes = await self.select(session, job, source)
        next_cursor = changes.cursor if changes.strategy == "change_feed" else start_cursor

        rows = {
            r.source_id: r
            for r in session.execute(
                select(
                    MigrationItem.id,
                    MigrationItem.source_id,
                    MigrationItem.status,
                    MigrationItem.dest_id,
                    MigrationItem.dest_path,
                    MigrationItem.error_code,
                ).where(MigrationItem.job_id == job_id)
            )
        }
        resolver = ConflictResolver(opts.conflict)
        new_rows: list[dict[str, Any]] = []
        requeued = skipped = 0
        for source_id, meta in changes.changed.items():
            row = rows.get(source_id)
            if row is None:
                new_rows.append(item_row(job, meta))
                continue
            if row.status is ItemStatus.IN_PROGRESS:  # pragma: no cover - job is completed
                continue
            exists_at_dest = row.dest_id is not None and row.status in (
                ItemStatus.DONE,
                ItemStatus.SKIPPED,
            )
            if resolver.resolve(exists_at_dest) is ConflictResolution.SKIP:
                skipped += 1
                continue
            values = {k: v for k, v in item_row(job, meta).items() if k not in ("tenant_id",)}
            values.pop("job_id")
            values.pop("source_id")
            session.execute(
                update(MigrationItem)
                .where(MigrationItem.id == row.id)
                .values(**values, **_requeue_values())
                .execution_options(synchronize_session=False)
            )
            requeued += 1
        created = insert_items(session, new_rows)

        # Failed items of earlier passes get another pass (their changes were not applied).
        retried = _rowcount(
            session.execute(
                update(MigrationItem)
                .where(
                    MigrationItem.job_id == job_id,
                    MigrationItem.status == ItemStatus.FAILED,
                    MigrationItem.error_code.is_distinct_from(DELETE_FAILED),
                    MigrationItem.source_id.not_in(list(changes.deleted) or [""]),
                )
                .values(**_requeue_values())
                .execution_options(synchronize_session=False)
            )
        )

        deleted = delete_failed = 0
        deleted_ids: list[str] = []
        if deletion_sync:
            targets = set(changes.deleted) | {
                sid for sid, r in rows.items() if r.error_code == DELETE_FAILED
            }
            ordered = sorted(
                (rows[sid] for sid in targets if sid in rows and rows[sid].dest_id is not None),
                key=lambda r: (-_depth(r.dest_path), r.source_id),
            )
            for row in ordered:
                ref = DestRef(cast(str, row.dest_id), row.dest_path or "/")
                try:
                    await dest.delete(ref)
                except ItemNotFoundError:
                    pass  # already gone, for example with its deleted parent folder
                except ConnectorError as exc:
                    _log.warning(
                        "delta_delete_failed", job_id=str(job_id), item_id=str(row.id),
                        error=exc.code,
                    )  # fmt: skip
                    session.execute(
                        update(MigrationItem)
                        .where(MigrationItem.id == row.id)
                        .values(status=ItemStatus.FAILED, error_code=DELETE_FAILED)
                        .execution_options(synchronize_session=False)
                    )
                    delete_failed += 1
                    continue
                session.add(
                    WriteRecord(
                        tenant_id=job.tenant_id,
                        item_id=row.id,
                        dest_id=ref.dest_id,
                        action=WriteAction.DELETED,
                    )
                )
                session.execute(
                    update(MigrationItem)
                    .where(MigrationItem.id == row.id)
                    .values(status=ItemStatus.SKIPPED, error_code=SOURCE_DELETED, dest_id=None)
                    .execution_options(synchronize_session=False)
                )
                deleted += 1
                deleted_ids.append(row.source_id)

        job.status = JobStatus.RUNNING
        job.pass_cursor = next_cursor
        job.pass_started_at = started
        session.commit()
        result = DeltaResult(
            job_id=job_id,
            strategy=changes.strategy,
            created=created,
            requeued=requeued,
            skipped=skipped,
            retried=retried,
            deleted=deleted,
            delete_failed=delete_failed,
            deleted_ids=tuple(deleted_ids),
        )
        _log.info(
            "delta_pass_started",
            job_id=str(job_id),
            strategy=changes.strategy,
            created=created,
            requeued=requeued,
            skipped=skipped,
            retried=retried,
            deleted=deleted,
            delete_failed=delete_failed,
        )
        return result


async def begin_initial_pass(
    job: MigrationJob, source: object, clock: Callable[[], datetime] = utcnow
) -> None:
    """Record the start of a job's first pass, before enumeration reads the source.

    Changes made while the pass runs are picked up by the first Delta_Pass. A redelivered
    enumeration keeps the first recorded start, which only widens the next delta.
    """
    if job.last_pass_at is not None or job.pass_started_at is not None:
        return
    job.pass_started_at = clock()
    job.pass_cursor = await feed_start_cursor(source)


def commit_pass(session: Session, job_id: uuid.UUID) -> bool:
    """Promote the finished pass's position (call when the job turns ``completed``).

    Flushes without committing; returns False when no pass was in progress.
    """
    job = session.get(MigrationJob, job_id, populate_existing=True)
    if job is None or job.pass_started_at is None:
        return False
    if job.pass_cursor is not None:
        job.delta_cursor = job.pass_cursor
    job.delta_high_water_at = job.pass_started_at
    job.last_pass_at = job.pass_started_at
    job.pass_cursor = None
    job.pass_started_at = None
    session.flush()
    failed = session.scalar(
        select(
            exists().where(
                MigrationItem.job_id == job_id, MigrationItem.status == ItemStatus.FAILED
            )
        )
    )
    _log.info("delta_pass_committed", job_id=str(job_id), failed_items=bool(failed))
    return True
