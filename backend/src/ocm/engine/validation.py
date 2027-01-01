"""Post-migration validation and reconciliation (Req 13.1-13.5; design: Validation loop).

After a job (or a Batch) completes, :func:`run_validation` enumerates the destination scope
once and compares it with the migrated scope: every Migration_Item in status ``done``.

Per item (:func:`classify`):

- ``missing``: no destination object with the item's ``dest_id``;
- ``mismatched``: the object exists but differs: ``type`` (folder vs file), ``size``,
  ``structure`` (its parent is not the destination of the item's source parent), ``hash``
  (only where both sides report a hash with the same algorithm, Req 13.2), or
  ``permissions`` (an applied permission recorded from the PermissionTranslator output is
  absent at the destination, Req 13.3);
- ``matched`` otherwise.

The three classes partition the scope. Reasons and permission differences are stored per
item in ``validation_results``; scope totals (counts, bytes, folders on each side, Req 13.1)
in ``validation_runs.summary_json``.

With ``options_json.validation.auto_retry`` the mismatched and missing items are re-queued
(status ``pending``) while ``validation_attempts`` is below ``options_json.validation.retries``
(default 2), and a completed job goes back to ``running`` so the dispatcher transfers them
again (Req 13.4). When that pass completes, validation runs again, so the loop is bounded by
the retry count. Only metadata is read; Content never is.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Protocol

import structlog
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.connectors.interface import Capability, ItemMeta, Permission, Scope
from ocm.db.compliance import ReportStatus, ValidationOutcome, ValidationResult, ValidationRun
from ocm.db.models import Batch, ItemStatus, JobStatus, MigrationItem, MigrationJob
from ocm.db.permissions import PermissionOutcome, PermissionRecord
from ocm.engine.transfer import TransferOptions

__all__ = [
    "DEFAULT_VALIDATION_RETRIES",
    "VALIDATION_ACTOR",
    "Classification",
    "Expectation",
    "ValidationDestination",
    "ValidationOptions",
    "classify",
    "run_validation",
]

_log = structlog.get_logger(__name__)

VALIDATION_ACTOR: Final = "validation"
DEFAULT_VALIDATION_RETRIES: Final = 2
_APPLIED: Final = frozenset({PermissionOutcome.APPLIED, PermissionOutcome.DOWNGRADED})
PermissionKey = tuple[str, str]  # (principal lowercased, role)


class ValidationDestination(Protocol):
    def supports(self, capability: Capability) -> bool: ...

    def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]: ...

    async def read_permissions(self, item: ItemMeta) -> list[Permission]: ...


@dataclass(frozen=True, slots=True)
class ValidationOptions:
    auto_retry: bool = False
    retries: int = DEFAULT_VALIDATION_RETRIES

    @classmethod
    def from_json(cls, options: Mapping[str, Any] | None) -> ValidationOptions:
        raw = (options or {}).get("validation") or {}
        if not isinstance(raw, Mapping):
            raise ValueError("options_json.validation must be an object")
        auto = raw.get("auto_retry", False)
        retries = raw.get("retries", DEFAULT_VALIDATION_RETRIES)
        if not isinstance(auto, bool):
            raise ValueError("options_json.validation.auto_retry must be a boolean")
        if isinstance(retries, bool) or not isinstance(retries, int) or not 0 <= retries <= 10:
            raise ValueError("options_json.validation.retries must be an integer 0-10")
        return cls(auto_retry=auto, retries=retries)


@dataclass(frozen=True, slots=True)
class Expectation:
    """What the destination should hold for one migrated item."""

    item_id: uuid.UUID
    dest_id: str | None
    is_container: bool
    size: int | None
    hash: str | None = None
    hash_algorithm: str | None = None
    dest_parent_id: str | None = None  # None: parent not checked (scope root)
    permissions: frozenset[PermissionKey] | None = None  # None: not checked


@dataclass(frozen=True, slots=True)
class Classification:
    outcome: ValidationOutcome
    reasons: tuple[str, ...] = ()
    details: Mapping[str, Any] = field(default_factory=dict)


def _perm_key(principal: str, role: str) -> PermissionKey:
    return (principal.strip().lower(), role)


def classify(
    expected: Expectation,
    actual: ItemMeta | None,
    actual_permissions: frozenset[PermissionKey] | None,
) -> Classification:
    """Classify one item (module docstring). Pure."""
    if actual is None or expected.dest_id is None:
        return Classification(ValidationOutcome.MISSING, ("missing",))
    reasons: list[str] = []
    details: dict[str, Any] = {}
    if actual.type.is_container != expected.is_container:
        reasons.append("type")
    if not expected.is_container and expected.size is not None and actual.size != expected.size:
        reasons.append("size")
        details["size"] = {"expected": expected.size, "actual": actual.size}
    if expected.dest_parent_id is not None and actual.parent_id != expected.dest_parent_id:
        reasons.append("structure")
    if (
        not expected.is_container
        and expected.hash
        and actual.hash
        and expected.hash_algorithm
        and expected.hash_algorithm == actual.hash_algorithm
        and expected.hash.lower() != actual.hash.lower()
    ):
        reasons.append("hash")
    if expected.permissions is not None and actual_permissions is not None:
        absent = expected.permissions - actual_permissions
        if absent:
            reasons.append("permissions")
            details["permissions_missing"] = [list(p) for p in sorted(absent)]
        unexpected = actual_permissions - expected.permissions
        if unexpected:
            details["permissions_unexpected"] = [list(p) for p in sorted(unexpected)]
    if reasons:
        return Classification(ValidationOutcome.MISMATCHED, tuple(reasons), details)
    return Classification(ValidationOutcome.MATCHED, (), details)


def _expectations(
    session: Session, job: MigrationJob, items: Sequence[MigrationItem]
) -> list[Expectation]:
    dest_of_source = {
        source_id: dest_id
        for source_id, dest_id in session.execute(
            select(MigrationItem.source_id, MigrationItem.dest_id).where(
                MigrationItem.job_id == job.id, MigrationItem.dest_id.is_not(None)
            )
        )
    }
    perms: dict[uuid.UUID, set[PermissionKey]] = {}
    for item_id, principal, role in session.execute(
        select(
            PermissionRecord.item_id, PermissionRecord.dest_principal, PermissionRecord.dest_role
        ).where(PermissionRecord.job_id == job.id, PermissionRecord.outcome.in_(_APPLIED))
    ):
        if principal and role:
            perms.setdefault(item_id, set()).add(_perm_key(principal, role))
    out = []
    for item in items:
        meta = item.source_meta_json or {}
        parent = dest_of_source.get(item.source_parent_id) if item.source_parent_id else None
        expected_perms = perms.get(item.id)
        out.append(
            Expectation(
                item_id=item.id,
                dest_id=item.dest_id,
                is_container=item.type in ("folder", "channel", "table"),
                size=item.size,
                hash=item.source_hash,
                hash_algorithm=meta.get("hash_algorithm"),
                dest_parent_id=parent,
                permissions=frozenset(expected_perms) if expected_perms else None,
            )
        )
    return out


async def run_validation(
    session: Session,
    run_id: uuid.UUID,
    dest: ValidationDestination,
    *,
    now: datetime | None = None,
) -> ValidationRun:
    """Execute validation run ``run_id`` against ``dest`` (module docstring); commits."""
    run = session.get(ValidationRun, run_id)
    if run is None:
        raise LookupError(f"validation run {run_id} not found")
    job = session.get(MigrationJob, run.job_id)
    if job is None:
        raise LookupError(f"migration job {run.job_id} not found")
    run.status = ReportStatus.RUNNING
    session.commit()
    vopts = ValidationOptions.from_json(job.options_json)
    root = TransferOptions.from_json(job.options_json).dest_root

    stmt = select(MigrationItem).where(
        MigrationItem.job_id == job.id, MigrationItem.status == ItemStatus.DONE
    )
    if run.batch_id is not None:
        stmt = stmt.where(MigrationItem.batch_id == run.batch_id)
    items = list(session.scalars(stmt.order_by(MigrationItem.source_path, MigrationItem.id)))
    expectations = _expectations(session, job, items)
    session.commit()  # no transaction stays open while the destination is enumerated

    actual: dict[str, ItemMeta] = {}
    async for meta in dest.enumerate(Scope(root_ids=(root.dest_id,))):
        actual[meta.source_id] = meta
    check_perms = dest.supports(Capability.PERMISSIONS)

    by_item = {item.id: item for item in items}
    counts = dict.fromkeys(ValidationOutcome, 0)
    requeue: list[uuid.UUID] = []
    summary = {
        "source_items": len(items),
        "source_bytes": sum(i.size or 0 for i in items if i.type != "folder"),
        "source_folders": sum(1 for i in items if i.type == "folder"),
        "dest_items": 0,
        "dest_bytes": 0,
        "dest_folders": 0,
    }
    results: list[ValidationResult] = []
    for exp in expectations:
        found = actual.get(exp.dest_id) if exp.dest_id else None
        found_perms: frozenset[PermissionKey] | None = None
        if found is not None:
            summary["dest_items"] += 1
            if found.type.is_container:
                summary["dest_folders"] += 1
            else:
                summary["dest_bytes"] += found.size
            if check_perms and exp.permissions is not None:
                found_perms = frozenset(
                    _perm_key(p.principal, p.role)
                    for p in await dest.read_permissions(found)
                    if not p.inherited
                )
        result = classify(exp, found, found_perms)
        counts[result.outcome] += 1
        item = by_item[exp.item_id]
        requeued = (
            vopts.auto_retry
            and result.outcome is not ValidationOutcome.MATCHED
            and item.validation_attempts < vopts.retries
        )
        if requeued:
            requeue.append(item.id)
        results.append(
            ValidationResult(
                tenant_id=job.tenant_id,
                run_id=run.id,
                job_id=job.id,
                item_id=item.id,
                outcome=result.outcome,
                reason=",".join(result.reasons) or None,
                details_json=dict(result.details) or None,
                requeued=requeued,
            )
        )
    session.add_all(results)
    if requeue:
        session.execute(
            update(MigrationItem)
            .where(MigrationItem.id.in_(requeue), MigrationItem.status == ItemStatus.DONE)
            .values(
                status=ItemStatus.PENDING,
                validation_attempts=MigrationItem.validation_attempts + 1,
                failure_count=0,
                error_code=None,
                next_attempt_at=None,
                claimed_at=None,
            )
            .execution_options(synchronize_session=False)
        )
        session.execute(
            update(MigrationJob)
            .where(MigrationJob.id == job.id, MigrationJob.status == JobStatus.COMPLETED)
            .values(status=JobStatus.RUNNING, finished_at=None)
            .execution_options(synchronize_session=False)
        )
    stamp = now or datetime.now(UTC)
    if run.batch_id is not None:
        session.execute(update(Batch).where(Batch.id == run.batch_id).values(validated_at=stamp))
    run.matched = counts[ValidationOutcome.MATCHED]
    run.mismatched = counts[ValidationOutcome.MISMATCHED]
    run.missing = counts[ValidationOutcome.MISSING]
    run.requeued = len(requeue)
    run.summary_json = summary
    run.status = ReportStatus.COMPLETED
    run.finished_at = stamp
    AuditLog(session).record(
        "validation.completed",
        VALIDATION_ACTOR,
        tenant_id=job.tenant_id,
        job_id=str(job.id),
        validation_id=str(run.id),
        matched=run.matched,
        mismatched=run.mismatched,
        missing=run.missing,
        requeued=run.requeued,
    )
    session.commit()
    _log.info(
        "validation_completed",
        job_id=str(job.id),
        matched=run.matched,
        mismatched=run.mismatched,
        missing=run.missing,
        requeued=run.requeued,
    )
    return run
