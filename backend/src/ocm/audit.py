"""Append-only, hash-chained Audit_Log writer (Req 12.4, 12.5; design: Audit_Log writer).

Each Tenant has its own chain, ordered by ``audit_log.id``::

    entry_hash = sha256(prev_hash || canonical_json(entry))

``prev_hash`` is the previous entry's ``entry_hash`` (the empty string for the first entry of a
chain, stored as NULL). ``entry`` is the hashed body: tenant_id, ts, actor, action, details.
Editing, reordering, or deleting any entry other than the newest breaks verification; detecting
removal of the newest entries needs a head hash recorded elsewhere (``expected_head``).

:class:`AuditLog` is the only write path and exposes INSERT only. As a guard inside the app,
ORM flushes that would update or delete an ``AuditEntry`` raise :class:`AuditLogAppendOnlyError`.
On PostgreSQL, migration 0009 adds database-level enforcement: an INSERT-only grant for the
app role and a trigger that raises on UPDATE, DELETE, and TRUNCATE. There is no API route
that updates or deletes an entry.

:func:`export_entries` writes a time range as CSV or JSON Lines and returns the SHA-256
digest of the exported bytes (Req 14.6).
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import uuid
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal

from sqlalchemy import Connection, event, func, select, text
from sqlalchemy.orm import Mapper, Session

from ocm.db.models import DEFAULT_TENANT_ID, AuditEntry

__all__ = [
    "AUDIT_EXPORT_COLUMNS",
    "AuditExport",
    "AuditLog",
    "AuditLogAppendOnlyError",
    "ChainVerification",
    "canonical_json",
    "compute_entry_hash",
    "entry_body",
    "export_entries",
    "verify_chain",
    "verify_entries",
]


class AuditLogAppendOnlyError(RuntimeError):
    """Raised when code tries to update or delete an Audit_Log entry."""


def _normalize(value: Any) -> Any:
    """Converts a value to the JSON form that survives a round trip through JSON/JSONB.

    Integral floats become ints because PostgreSQL JSONB renders ``1e20`` as an integer.
    Raises ``TypeError`` for non-JSON values and ``ValueError`` for NaN or infinity.
    """
    if value is None or isinstance(value, bool | int | str):
        return value
    if isinstance(value, float):
        if value != value or value in (float("inf"), float("-inf")):
            raise ValueError("audit details must not contain NaN or infinity")
        return int(value) if value.is_integer() else value
    if isinstance(value, Mapping):
        out: dict[str, Any] = {}
        for key, item in value.items():
            if not isinstance(key, str):
                raise TypeError(f"audit detail keys must be str, got {type(key).__name__}")
            out[key] = _normalize(item)
        return out
    if isinstance(value, list | tuple):
        return [_normalize(item) for item in value]
    raise TypeError(f"audit details must be JSON values, got {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """Deterministic JSON: normalized values, sorted keys, no whitespace, UTF-8 text."""
    return json.dumps(
        _normalize(value),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _canonical_ts(ts: datetime) -> str:
    # SQLite returns naive datetimes; the writer always stores UTC, so naive means UTC.
    aware = ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts.astimezone(UTC)
    return aware.isoformat(timespec="microseconds")


def entry_body(
    *,
    tenant_id: uuid.UUID,
    ts: datetime,
    actor: str,
    action: str,
    details: Mapping[str, Any],
) -> dict[str, Any]:
    """The hashed part of an entry. ``id``, ``prev_hash``, and ``entry_hash`` are excluded."""
    return {
        "tenant_id": str(tenant_id),
        "ts": _canonical_ts(ts),
        "actor": actor,
        "action": action,
        "details": dict(details),
    }


def compute_entry_hash(prev_hash: str | None, body: Mapping[str, Any]) -> str:
    """``sha256(prev_hash || canonical_json(body))`` as lowercase hex."""
    data = (prev_hash or "") + canonical_json(body)
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def _hash_of(entry: AuditEntry) -> str:
    body = entry_body(
        tenant_id=entry.tenant_id,
        ts=entry.ts,
        actor=entry.actor,
        action=entry.action,
        details=entry.details_json,
    )
    return compute_entry_hash(entry.prev_hash, body)


@dataclass(frozen=True, slots=True)
class ChainVerification:
    """Result of a chain check. ``head_hash`` is the last verified entry_hash."""

    ok: bool
    entries_checked: int
    head_hash: str | None
    first_bad_id: int | None = None
    reason: str | None = None


def verify_entries(
    entries: Iterable[AuditEntry], *, expected_head: str | None = None
) -> ChainVerification:
    """Verifies one Tenant's entries, given in chain (``id``) order.

    Checks that every entry links to its predecessor and that its stored hash matches the
    recomputed hash. With ``expected_head``, also checks that the chain ends at that hash,
    which detects removal of the newest entries.
    """
    prev: str | None = None
    count = 0
    for entry in entries:
        if entry.prev_hash != prev:
            return ChainVerification(False, count, prev, entry.id, "prev_hash does not link")
        if _hash_of(entry) != entry.entry_hash:
            return ChainVerification(False, count, prev, entry.id, "entry_hash mismatch")
        prev = entry.entry_hash
        count += 1
    if expected_head is not None and prev != expected_head:
        return ChainVerification(False, count, prev, None, "chain head does not match")
    return ChainVerification(True, count, prev)


def verify_chain(
    session: Session,
    tenant_id: uuid.UUID = DEFAULT_TENANT_ID,
    *,
    expected_head: str | None = None,
) -> ChainVerification:
    """Verifies a Tenant's stored chain, streaming rows in ``id`` order."""
    rows = session.scalars(
        select(AuditEntry)
        .where(AuditEntry.tenant_id == tenant_id)
        .order_by(AuditEntry.id)
        .execution_options(yield_per=500)
    )
    return verify_entries(rows, expected_head=expected_head)


def _advisory_lock_key(tenant_id: uuid.UUID) -> int:
    # pg_advisory_xact_lock takes a signed 64-bit key.
    return int.from_bytes(tenant_id.bytes[:8], "big", signed=True)


class AuditLog:
    """INSERT-only repository for the Audit_Log.

    ``record`` runs inside the caller's transaction, so the entry commits or rolls back with
    the action it describes. On PostgreSQL it takes a transaction-scoped advisory lock per
    Tenant, so concurrent writers append in sequence instead of forking the chain.
    """

    def __init__(self, session: Session) -> None:
        self._session = session

    def record(
        self,
        action: str,
        actor: str,
        /,
        *,
        tenant_id: uuid.UUID = DEFAULT_TENANT_ID,
        ts: datetime | None = None,
        **details: Any,
    ) -> AuditEntry:
        """Appends one entry and flushes it. ``details`` must be JSON-serializable."""
        if not action:
            raise ValueError("audit action must not be empty")
        if not actor:
            raise ValueError("audit actor must not be empty")
        if ts is not None and ts.tzinfo is None:
            raise ValueError("audit ts must be timezone-aware")
        stamp = (ts or datetime.now(UTC)).astimezone(UTC)
        stored_details: dict[str, Any] = json.loads(canonical_json(details))

        self._lock_chain(tenant_id)
        prev_hash = self._session.scalar(
            select(AuditEntry.entry_hash)
            .where(AuditEntry.tenant_id == tenant_id)
            .order_by(AuditEntry.id.desc())
            .limit(1)
        )
        body = entry_body(
            tenant_id=tenant_id, ts=stamp, actor=actor, action=action, details=stored_details
        )
        entry = AuditEntry(
            tenant_id=tenant_id,
            ts=stamp,
            actor=actor,
            action=action,
            details_json=stored_details,
            prev_hash=prev_hash,
            entry_hash=compute_entry_hash(prev_hash, body),
        )
        self._session.add(entry)
        self._session.flush()
        return entry

    def entries(
        self,
        tenant_id: uuid.UUID = DEFAULT_TENANT_ID,
        *,
        since: datetime | None = None,
        until: datetime | None = None,
    ) -> Iterator[AuditEntry]:
        """Yields a Tenant's entries in chain order, optionally within ``[since, until)``."""
        stmt = select(AuditEntry).where(AuditEntry.tenant_id == tenant_id)
        if since is not None:
            stmt = stmt.where(AuditEntry.ts >= since)
        if until is not None:
            stmt = stmt.where(AuditEntry.ts < until)
        yield from self._session.scalars(
            stmt.order_by(AuditEntry.id).execution_options(yield_per=500)
        )

    def count(self, tenant_id: uuid.UUID = DEFAULT_TENANT_ID) -> int:
        return (
            self._session.scalar(
                select(func.count())
                .select_from(AuditEntry)
                .where(AuditEntry.tenant_id == tenant_id)
            )
            or 0
        )

    def verify(
        self, tenant_id: uuid.UUID = DEFAULT_TENANT_ID, *, expected_head: str | None = None
    ) -> ChainVerification:
        return verify_chain(self._session, tenant_id, expected_head=expected_head)

    def _lock_chain(self, tenant_id: uuid.UUID) -> None:
        if self._session.get_bind().dialect.name == "postgresql":
            self._session.execute(
                text("SELECT pg_advisory_xact_lock(:key)"),
                {"key": _advisory_lock_key(tenant_id)},
            )


# ----- export (Req 14.6) ----------------------------------------------------------------

AuditExportFormat = Literal["csv", "jsonl"]
AUDIT_EXPORT_COLUMNS: Final = (
    "id",
    "tenant_id",
    "ts",
    "actor",
    "action",
    "details",
    "prev_hash",
    "entry_hash",
)


@dataclass(frozen=True, slots=True)
class AuditExport:
    content: bytes
    digest: str  # SHA-256 of ``content``, lowercase hex
    count: int
    media_type: str


def _export_row(entry: AuditEntry) -> dict[str, Any]:
    return {
        "id": entry.id,
        "tenant_id": str(entry.tenant_id),
        "ts": _canonical_ts(entry.ts),
        "actor": entry.actor,
        "action": entry.action,
        "details": entry.details_json,
        "prev_hash": entry.prev_hash,
        "entry_hash": entry.entry_hash,
    }


def export_entries(entries: Iterable[AuditEntry], fmt: AuditExportFormat) -> AuditExport:
    """CSV (``details`` as canonical JSON) or JSON Lines, with the SHA-256 of the bytes.

    Every exported row carries ``prev_hash`` and ``entry_hash``, so a reader can re-verify
    the chain of a complete export.
    """
    count = 0
    if fmt == "jsonl":
        lines = []
        for entry in entries:
            lines.append(canonical_json(_export_row(entry)) + "\n")
            count += 1
        content = "".join(lines).encode("utf-8")
        media_type = "application/x-ndjson"
    else:
        buffer = io.StringIO()
        writer = csv.writer(buffer, lineterminator="\r\n")
        writer.writerow(AUDIT_EXPORT_COLUMNS)
        for entry in entries:
            row = _export_row(entry)
            row["details"] = canonical_json(row["details"])
            writer.writerow(["" if row[c] is None else row[c] for c in AUDIT_EXPORT_COLUMNS])
            count += 1
        content = buffer.getvalue().encode("utf-8")
        media_type = "text/csv; charset=utf-8"
    return AuditExport(content, hashlib.sha256(content).hexdigest(), count, media_type)


def _reject_mutation(operation: str) -> Any:
    def listener(_mapper: Mapper[Any], _connection: Connection, target: AuditEntry) -> None:
        raise AuditLogAppendOnlyError(
            f"Audit_Log is append-only: {operation} of entry {target.id} rejected"
        )

    return listener


event.listen(AuditEntry, "before_update", _reject_mutation("update"))
event.listen(AuditEntry, "before_delete", _reject_mutation("delete"))
