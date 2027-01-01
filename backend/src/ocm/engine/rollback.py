"""RollbackService: preview and execute the rollback of a Batch (Req 8.1-8.6).

Every destination write of a Migration_Item has a :class:`~ocm.db.models.WriteRecord`
(destination id, ``created`` | ``overwritten`` | ``deleted``, prior version, applied
permission ids, notification sent; Req 8.1). From the records not reversed yet,
:func:`plan_item` decides per item:

- a destination object the Batch **created** is deleted (its permissions go with it, and
  later overwrites of it by delta passes are moot);
- an object it **overwrote** is restored to the prior version kept by its earliest
  overwrite, and the permissions the Batch applied to it are removed. Without a prior
  version (a provider without versions) the overwrite is irreversible;
- a destination object removed by deletion-sync is irreversible;
- a sharing notification that was sent cannot be unsent, so the item is irreversible.

``preview`` partitions the Batch into reversible and irreversible items with counts
(Req 8.5); items with nothing to reverse are reversible. ``execute`` runs after the
Administrator confirms: it performs every possible reversal, overwrites first and then
deletions deepest first, marks reversed records, and returns the per-item report that
lists irreversible items (Req 8.4). The caller stores the report and writes the Audit_Log
entry with the outcome counts (Req 8.6).
"""

from __future__ import annotations

import enum
import uuid
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Protocol

import structlog
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ocm.connectors.interface import (
    CapabilityNotSupportedError,
    ConnectorError,
    DestRef,
    ItemNotFoundError,
)
from ocm.db.models import (
    Batch,
    BatchStatus,
    ItemStatus,
    MigrationItem,
    WriteAction,
    WriteRecord,
)
from ocm.engine.retry import utcnow

__all__ = [
    "DELETED_AT_DESTINATION",
    "NOTIFICATION_SENT",
    "NO_PRIOR_VERSION",
    "PERMISSIONS_NOT_REMOVABLE",
    "ROLLED_BACK",
    "ItemPlan",
    "ItemReport",
    "RollbackOutcome",
    "RollbackPreview",
    "RollbackReport",
    "RollbackService",
    "RollbackTarget",
    "plan_item",
]

_log = structlog.get_logger(__name__)

NO_PRIOR_VERSION: Final = "NO_PRIOR_VERSION"
NOTIFICATION_SENT: Final = "NOTIFICATION_SENT"
DELETED_AT_DESTINATION: Final = "DELETED_AT_DESTINATION"
PERMISSIONS_NOT_REMOVABLE: Final = "PERMISSIONS_NOT_REMOVABLE"
ROLLED_BACK: Final = "ROLLED_BACK"
"""``error_code`` of an item whose destination writes were reversed."""


class RollbackTarget(Protocol):
    """Destination operations rollback needs: a Connector or a ConnectorClient."""

    async def delete(self, ref: DestRef) -> None: ...

    async def restore_version(self, ref: DestRef, version_id: str) -> None: ...

    async def remove_permissions(self, ref: DestRef, permission_ids: list[str]) -> None: ...


class RollbackOutcome(enum.StrEnum):
    REVERSED = "reversed"  # every write of the item was reversed
    IRREVERSIBLE = "irreversible"  # reversible parts were reversed; the rest cannot be
    FAILED = "failed"  # a reversal failed at the destination
    NOTHING = "nothing"  # the item had no write to reverse


@dataclass(frozen=True, slots=True)
class Restore:
    ref: DestRef
    version_id: str
    permission_ids: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class ItemPlan:
    item_id: uuid.UUID
    source_path: str
    record_ids: tuple[uuid.UUID, ...]
    deletes: tuple[DestRef, ...] = ()
    restores: tuple[Restore, ...] = ()
    reasons: tuple[str, ...] = ()  # why the item is irreversible; empty when reversible

    @property
    def reversible(self) -> bool:
        return not self.reasons


@dataclass(frozen=True, slots=True)
class _Record:
    id: uuid.UUID
    dest_id: str
    action: WriteAction
    prior_version_id: str | None
    applied_permission_ids: Sequence[str]
    notification_sent: bool


def plan_item(
    item_id: uuid.UUID,
    source_path: str,
    dest_id: str | None,
    dest_path: str | None,
    records: Sequence[_Record],
) -> ItemPlan:
    """What reversing ``records`` (oldest first) takes, and what cannot be reversed."""
    reasons: list[str] = []

    def ref(object_id: str) -> DestRef:
        return DestRef(object_id, (dest_path or "/") if object_id == dest_id else "/")

    created = {r.dest_id for r in records if r.action is WriteAction.CREATED}
    deletes = [ref(d) for d in dict.fromkeys(r.dest_id for r in records) if d in created]
    restores: list[Restore] = []
    overwritten: dict[str, list[_Record]] = {}
    for record in records:
        if record.action is WriteAction.OVERWRITTEN and record.dest_id not in created:
            overwritten.setdefault(record.dest_id, []).append(record)
        if record.action is WriteAction.DELETED:
            reasons.append(DELETED_AT_DESTINATION)
        if record.notification_sent:
            reasons.append(NOTIFICATION_SENT)
    for object_id, writes in overwritten.items():
        prior = writes[0].prior_version_id
        if prior is None:
            reasons.append(NO_PRIOR_VERSION)
            continue
        perms = tuple(dict.fromkeys(p for w in writes for p in w.applied_permission_ids))
        restores.append(Restore(ref(object_id), prior, perms))
    return ItemPlan(
        item_id=item_id,
        source_path=source_path,
        record_ids=tuple(r.id for r in records),
        deletes=tuple(deletes),
        restores=tuple(restores),
        reasons=tuple(dict.fromkeys(reasons)),
    )


@dataclass(frozen=True, slots=True)
class RollbackPreview:
    batch_id: uuid.UUID
    items: tuple[ItemPlan, ...]

    @property
    def reversible(self) -> list[ItemPlan]:
        return [p for p in self.items if p.reversible]

    @property
    def irreversible(self) -> list[ItemPlan]:
        return [p for p in self.items if not p.reversible]

    def reasons(self) -> dict[str, int]:
        return dict(Counter(r for p in self.items for r in p.reasons))


@dataclass(frozen=True, slots=True)
class ItemReport:
    item_id: uuid.UUID
    source_path: str
    outcome: RollbackOutcome
    reasons: tuple[str, ...] = ()

    def to_json(self) -> dict[str, Any]:
        return {
            "item_id": str(self.item_id),
            "source_path": self.source_path,
            "outcome": self.outcome.value,
            "reasons": list(self.reasons),
        }


@dataclass(frozen=True, slots=True)
class RollbackReport:
    batch_id: uuid.UUID
    reversible: int
    irreversible: int
    items: tuple[ItemReport, ...] = field(default=())

    def counts(self) -> dict[str, int]:
        """Outcome counts for the Audit_Log entry (Req 8.6)."""
        counts = {o.value: 0 for o in RollbackOutcome}
        counts.update(Counter(i.outcome.value for i in self.items))
        return counts


def _not_reversed(
    session: Session, item_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, list[_Record]]:
    records: dict[uuid.UUID, list[_Record]] = {}
    if not item_ids:
        return records
    rows = session.execute(
        select(WriteRecord)
        .where(WriteRecord.item_id.in_(item_ids), WriteRecord.reversed_at.is_(None))
        .order_by(WriteRecord.created_at, WriteRecord.id)
    ).scalars()
    for row in rows:
        records.setdefault(row.item_id, []).append(
            _Record(
                row.id,
                row.dest_id,
                row.action,
                row.prior_version_id,
                list(row.applied_permission_ids or []),
                bool(row.notification_sent),
            )
        )
    return records


@dataclass
class RollbackService:
    """Rollback of one Batch (module docstring)."""

    clock: Callable[[], datetime] = utcnow

    def preview(self, session: Session, batch_id: uuid.UUID) -> RollbackPreview:
        """Partition the Batch into reversible and irreversible items (Req 8.5)."""
        items = session.execute(
            select(
                MigrationItem.id,
                MigrationItem.source_path,
                MigrationItem.dest_id,
                MigrationItem.dest_path,
            )
            .where(MigrationItem.batch_id == batch_id)
            .order_by(MigrationItem.source_path, MigrationItem.id)
        ).all()
        records = _not_reversed(session, [i.id for i in items])
        plans = tuple(
            plan_item(i.id, i.source_path, i.dest_id, i.dest_path, records.get(i.id, []))
            for i in items
        )
        return RollbackPreview(batch_id, plans)

    async def execute(
        self, session: Session, batch_id: uuid.UUID, dest: RollbackTarget
    ) -> RollbackReport:
        """Reverse the Batch's writes and mark the Batch ``rolled_back`` (Req 8.2, 8.3).

        Commits once at the end; destination calls run with no transaction open.
        """
        preview = self.preview(session, batch_id)
        session.commit()
        failures: dict[uuid.UUID, list[str]] = {}

        def failed(plan: ItemPlan, code: str) -> None:
            failures.setdefault(plan.item_id, []).append(code)

        for plan in preview.items:
            for restore in plan.restores:
                try:
                    await dest.restore_version(restore.ref, restore.version_id)
                    if restore.permission_ids:
                        await dest.remove_permissions(restore.ref, list(restore.permission_ids))
                except CapabilityNotSupportedError:
                    failed(plan, PERMISSIONS_NOT_REMOVABLE)
                except ConnectorError as exc:
                    failed(plan, exc.code)
        deletes = sorted(
            ((plan, ref) for plan in preview.items for ref in plan.deletes),
            key=lambda pr: (-pr[0].source_path.count("/"), pr[0].source_path),
        )
        for plan, ref in deletes:
            try:
                await dest.delete(ref)
            except ItemNotFoundError:
                pass  # gone already, e.g. with a deleted parent folder
            except ConnectorError as exc:
                failed(plan, exc.code)

        now = self.clock()
        reports: list[ItemReport] = []
        for plan in preview.items:
            if plan.item_id in failures:
                outcome = RollbackOutcome.FAILED
                reasons = (*plan.reasons, *failures[plan.item_id])
            elif not plan.record_ids:
                outcome, reasons = RollbackOutcome.NOTHING, plan.reasons
            else:
                outcome = (
                    RollbackOutcome.REVERSED if plan.reversible else RollbackOutcome.IRREVERSIBLE
                )
                reasons = plan.reasons
            reports.append(ItemReport(plan.item_id, plan.source_path, outcome, reasons))
            if outcome in (RollbackOutcome.REVERSED, RollbackOutcome.IRREVERSIBLE):
                session.execute(
                    update(WriteRecord)
                    .where(WriteRecord.id.in_(plan.record_ids))
                    .values(reversed_at=now)
                    .execution_options(synchronize_session=False)
                )
                session.execute(
                    update(MigrationItem)
                    .where(MigrationItem.id == plan.item_id)
                    .values(status=ItemStatus.SKIPPED, error_code=ROLLED_BACK, dest_id=None)
                    .execution_options(synchronize_session=False)
                )
        if not failures:
            session.execute(
                update(Batch)
                .where(Batch.id == batch_id)
                .values(status=BatchStatus.ROLLED_BACK)
                .execution_options(synchronize_session=False)
            )
        session.commit()
        report = RollbackReport(
            batch_id,
            reversible=len(preview.reversible),
            irreversible=len(preview.irreversible),
            items=tuple(reports),
        )
        _log.info("batch_rolled_back", batch_id=str(batch_id), **report.counts())
        return report
