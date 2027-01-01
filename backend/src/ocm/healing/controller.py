"""Self-healing controller: RemediationPolicy and the remediation actions (Req 23).

:meth:`SelfHealingController.handle` runs for a Migration_Item that reached ``failed``
after its Connector-level retries, on a job with ``self_healing`` enabled:

1. the :class:`~ocm.healing.classifier.ErrorClassifier` assigns an error class (rules,
   then the AI_Assistant);
2. the RemediationPolicy looks the class up in the active Remediation_Allowlist version. A
   hit executes the mapped action, which re-queues the item; a miss stores a ``held``
   remediation that waits for an Administrator's confirmation (23.3);
3. every attempt writes an Audit_Log entry with actor ``self-healing``, the item, the error
   class, the action and the outcome (23.5);
4. after the same action has run 3 times on one item and the item failed each time, the
   remediation is ``failed``, the item stays failed and no further remediation runs for it
   (23.6).

Actions only rename, delay, re-queue or refresh credentials: none deletes items or changes
permissions (the allowlist validator enforces that, 23.4). Rename and shorten actions
record their request in the item's ``source_meta_json["remediation"]`` for the next
transfer attempt. Nothing here commits.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.db.automation import Remediation, RemediationStatus
from ocm.db.models import ItemStatus, MigrationItem, MigrationJob
from ocm.engine.retry import HandoffEvent, utcnow
from ocm.errors import AppError
from ocm.healing.allowlist import DEFAULT_ENTRIES, RemediationAllowlistStore
from ocm.healing.classifier import ErrorClassifier, FailureInfo

__all__ = [
    "ACTOR",
    "DEFAULT_ACTIONS",
    "FALLBACK_ACTION",
    "MAX_ATTEMPTS",
    "HealingOutcome",
    "RemediationAction",
    "SelfHealingController",
]

ACTOR: Final = "self-healing"
MAX_ATTEMPTS: Final = 3
FALLBACK_ACTION: Final = "retry_transient"

RemediationAction = Callable[[MigrationItem, int, datetime], str]
"""``(item, attempt, now) -> outcome``: changes the item (not committed)."""


def _requeue(item: MigrationItem, now: datetime, delay_s: float = 0) -> None:
    item.status = ItemStatus.PENDING
    item.error_code = None
    item.claimed_at = None
    item.failure_count = 0
    item.next_attempt_at = now + timedelta(seconds=delay_s) if delay_s else None


def _flag(item: MigrationItem, name: str) -> None:
    meta = dict(item.source_meta_json or {})
    requested = dict(meta.get("remediation") or {})
    requested[name] = True
    meta["remediation"] = requested
    item.source_meta_json = meta


def _rename(item: MigrationItem, attempt: int, now: datetime) -> str:
    _flag(item, "rename_invalid_chars")
    _requeue(item, now)
    return "requeued"


def _shorten(item: MigrationItem, attempt: int, now: datetime) -> str:
    _flag(item, "shorten_path")
    _requeue(item, now)
    return "requeued"


def _backoff(item: MigrationItem, attempt: int, now: datetime) -> str:
    _requeue(item, now, min(60.0 * 2 ** (attempt - 1), 900.0))
    return "requeued_with_backoff"


def _refresh(item: MigrationItem, attempt: int, now: datetime) -> str:
    # The ConnectorClient refreshes an expired token before its next request (Req 1.4).
    _flag(item, "refresh_token")
    _requeue(item, now)
    return "requeued_for_token_refresh"


def _transient(item: MigrationItem, attempt: int, now: datetime) -> str:
    _requeue(item, now, 10.0 * attempt)
    return "requeued"


DEFAULT_ACTIONS: Final[Mapping[str, RemediationAction]] = {
    "rename_invalid_chars": _rename,
    "shorten_path": _shorten,
    "requeue_with_backoff": _backoff,
    "refresh_token": _refresh,
    "retry_transient": _transient,
}
_DEFAULT_FOR_CLASS: Final = {e.error_class: e.action for e in DEFAULT_ENTRIES}


@dataclass(frozen=True, slots=True)
class HealingOutcome:
    status: Literal["executed", "held", "exhausted", "skipped"]
    reason: str | None = None
    remediation_id: uuid.UUID | None = None
    error_class: str | None = None
    action: str | None = None
    attempt: int = 0


class SelfHealingController:
    def __init__(
        self,
        session: Session,
        classifier: ErrorClassifier | None = None,
        *,
        actions: Mapping[str, RemediationAction] = DEFAULT_ACTIONS,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self._session = session
        self._classifier = classifier or ErrorClassifier()
        self._actions = actions
        self._clock = clock
        self._audit = AuditLog(session)

    def _rows(self, item_id: uuid.UUID) -> list[Remediation]:
        return list(
            self._session.scalars(
                select(Remediation)
                .where(Remediation.item_id == item_id)
                .order_by(Remediation.created_at, Remediation.id)
            )
        )

    def _record(
        self, event: str, row: Remediation, item: MigrationItem, outcome: str, actor: str = ACTOR
    ) -> None:
        self._audit.record(
            event,
            actor,
            tenant_id=row.tenant_id,
            job_id=str(row.job_id),
            item_id=str(item.id),
            remediation_id=str(row.id),
            error_code=row.error_code,
            error_class=row.error_class,
            classified_by=row.classified_by,
            action=row.action,
            allowlist_version=row.allowlist_version,
            attempt=row.attempts,
            outcome=outcome,
        )

    def handle(self, event: HandoffEvent) -> HealingOutcome:
        """Classify and remediate one failed item (module docstring). Not committed."""
        job = self._session.get(MigrationJob, event.job_id)
        if job is None or job.tenant_id != event.tenant_id:
            return HealingOutcome("skipped", "job_not_found")
        if not job.self_healing:
            return HealingOutcome("skipped", "disabled")
        item = self._session.get(MigrationItem, event.item_id)
        if item is None or item.job_id != job.id or item.status is not ItemStatus.FAILED:
            return HealingOutcome("skipped", "not_failed")
        rows = self._rows(item.id)
        if any(r.status is RemediationStatus.FAILED for r in rows):
            return HealingOutcome("skipped", "remediation_stopped")
        if any(r.status is RemediationStatus.HELD for r in rows):
            return HealingOutcome("skipped", "awaiting_confirmation")
        if any(r.status is RemediationStatus.REJECTED for r in rows):
            return HealingOutcome("skipped", "rejected_by_administrator")

        mime = (item.source_meta_json or {}).get("mime_type")
        failure = FailureInfo(item.error_code, item.source_path, item.size, mime)
        classification = self._classifier.classify(failure, job.tenant_id)
        allow = RemediationAllowlistStore(self._session).active(job.tenant_id)
        entry = allow.lookup(classification.error_class)

        if entry is None:
            proposed = classification.proposed_action or _DEFAULT_FOR_CLASS.get(
                classification.error_class, FALLBACK_ACTION
            )
            held = Remediation(
                tenant_id=job.tenant_id,
                job_id=job.id,
                item_id=item.id,
                error_code=item.error_code,
                error_class=classification.error_class,
                classified_by=classification.classified_by,
                action=proposed[:64],
                allowlist_version=allow.version,
                status=RemediationStatus.HELD,
                attempts=0,
            )
            self._session.add(held)
            self._session.flush()
            self._record("remediation.held", held, item, "held_for_confirmation")
            return HealingOutcome(
                "held", "not_allowlisted", held.id, held.error_class, held.action, 0
            )

        row = next(
            (
                r
                for r in rows
                if r.action == entry.action and r.status is RemediationStatus.EXECUTED
            ),
            None,
        )
        if row is not None and row.attempts >= MAX_ATTEMPTS:
            row.status = RemediationStatus.FAILED
            self._session.flush()
            self._record("remediation.exhausted", row, item, "item_failed")
            return HealingOutcome(
                "exhausted", "max_attempts", row.id, row.error_class, row.action, row.attempts
            )
        if row is None:
            row = Remediation(
                tenant_id=job.tenant_id,
                job_id=job.id,
                item_id=item.id,
                action=entry.action,
                status=RemediationStatus.EXECUTED,
                attempts=0,
            )
            self._session.add(row)
        row.error_code = item.error_code
        row.error_class = classification.error_class
        row.classified_by = classification.classified_by
        row.allowlist_version = allow.version
        row.attempts += 1
        self._session.flush()
        outcome = self._actions[entry.action](item, row.attempts, self._clock())
        self._session.flush()
        self._record("remediation.executed", row, item, outcome)
        return HealingOutcome(
            "executed", outcome, row.id, row.error_class, row.action, row.attempts
        )

    def confirm(self, row: Remediation, actor: str, *, approve: bool) -> Remediation:
        """An Administrator's decision on a held remediation. Not committed."""
        if row.status is not RemediationStatus.HELD:
            raise AppError(
                "REMEDIATION_NOT_HELD",
                "errors.remediation.not_held",
                status_code=409,
                details={"remediation_id": str(row.id), "status": row.status.value},
            )
        item = self._session.get(MigrationItem, row.item_id)
        if item is None:
            raise AppError("ITEM_NOT_FOUND", "errors.item_not_found", status_code=404)
        action = self._actions.get(row.action)
        if approve and action is None:
            raise AppError(
                "REMEDIATION_UNKNOWN_ACTION",
                "errors.remediation.unknown_action",
                status_code=409,
                details={"action": row.action},
            )
        row.decided_by = actor
        if not approve:
            row.status = RemediationStatus.REJECTED
            self._session.flush()
            self._record("remediation.rejected", row, item, "rejected", actor)
            return row
        if action is None:  # unreachable: checked above
            raise AppError("REMEDIATION_UNKNOWN_ACTION", "errors.remediation.unknown_action")
        row.status = RemediationStatus.EXECUTED
        row.attempts += 1
        outcome = (
            action(item, row.attempts, self._clock())
            if item.status is ItemStatus.FAILED
            else "item_not_failed"
        )
        self._session.flush()
        self._record("remediation.confirmed", row, item, outcome, actor)
        return row
