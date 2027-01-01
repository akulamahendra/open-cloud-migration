"""DirectoryImporter: users and groups from a job's Connectors into ``directory_entries``.

Each import is a snapshot of one ConnectorInstance's directory (Req 5.1): entries are read
in full first, then rows are inserted, updated, or deleted to match, so a listing that fails
part way changes nothing. Rows keep their ids across imports.

The source passed in is anything with ``supports``, ``list_users`` and ``list_groups``: a
:class:`~ocm.connectors.client.ConnectorClient` (retries and token refresh) or a bare
Connector. ``list_groups`` raising :class:`CapabilityNotSupportedError` means the provider
has no groups.

After each import the :class:`~ocm.mapping.validator.MappingValidator` re-validates the
mappings of unfinished jobs whose destination is the imported connector (Req 5.3).
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.connectors.interface import Capability, CapabilityNotSupportedError, DirectoryEntry
from ocm.db.mapping import IDENTITY_LENGTH, DirectoryKind, DirectoryRecord
from ocm.db.models import ConnectorInstance, MigrationJob
from ocm.mapping.formats import identity_key
from ocm.mapping.validator import MappingValidator

__all__ = ["DirectoryImportResult", "DirectoryImporter", "DirectorySource"]

MAX_PRINCIPAL_ID_LENGTH = 1024
MAX_DISPLAY_NAME_LENGTH = 500


def _utcnow() -> datetime:
    return datetime.now(UTC)


class DirectorySource(Protocol):
    def supports(self, capability: Capability) -> bool: ...

    def list_users(self) -> AsyncIterator[DirectoryEntry]: ...

    def list_groups(self) -> AsyncIterator[DirectoryEntry]: ...


@dataclass(frozen=True, slots=True)
class DirectoryImportResult:
    connector_id: uuid.UUID
    users: int
    groups: int
    added: int
    updated: int
    removed: int
    skipped: int  # entries without a usable principal id
    groups_supported: bool


class DirectoryImporter:
    """Imports directories in the caller's transaction; the caller commits."""

    def __init__(self, session: Session, *, clock: Callable[[], datetime] = _utcnow) -> None:
        self._session = session
        self._audit = AuditLog(session)
        self._clock = clock

    async def import_job(
        self,
        job: MigrationJob,
        source: DirectorySource,
        dest: DirectorySource,
        *,
        actor: str,
    ) -> list[DirectoryImportResult]:
        """Import the job's source and destination directories (one import if they match)."""
        results = [
            await self.import_connector(self._instance(job, job.source_conn), source, actor=actor)
        ]
        if job.dest_conn != job.source_conn:
            results.append(
                await self.import_connector(self._instance(job, job.dest_conn), dest, actor=actor)
            )
        return results

    async def import_connector(
        self, instance: ConnectorInstance, source: DirectorySource, *, actor: str
    ) -> DirectoryImportResult:
        """Replace ``instance``'s stored directory with what ``source`` lists now.

        Raises :class:`CapabilityNotSupportedError` when the connector has no directory.
        """
        if not source.supports(Capability.DIRECTORY):
            raise CapabilityNotSupportedError(Capability.DIRECTORY)
        users = [e async for e in source.list_users()]
        groups_supported = True
        try:
            groups = [e async for e in source.list_groups()]
        except CapabilityNotSupportedError:
            groups, groups_supported = [], False

        incoming: dict[tuple[DirectoryKind, str], DirectoryEntry] = {}
        skipped = 0
        for kind, entries in ((DirectoryKind.USER, users), (DirectoryKind.GROUP, groups)):
            for entry in entries:
                pid = entry.principal_id
                if not pid or len(pid) > MAX_PRINCIPAL_ID_LENGTH or (kind, pid) in incoming:
                    skipped += 1
                    continue
                incoming[(kind, pid)] = entry

        existing = {
            (row.kind, row.principal_id): row
            for row in self._session.scalars(
                select(DirectoryRecord).where(
                    DirectoryRecord.tenant_id == instance.tenant_id,
                    DirectoryRecord.connector_id == instance.id,
                )
            )
        }
        now = self._clock()
        added = updated = 0
        for key, entry in incoming.items():
            values = _values(entry)
            row = existing.pop(key, None)
            if row is None:
                self._session.add(
                    DirectoryRecord(
                        tenant_id=instance.tenant_id,
                        connector_id=instance.id,
                        kind=key[0],
                        principal_id=key[1],
                        imported_at=now,
                        **values,
                    )
                )
                added += 1
                continue
            changed = False
            for name, value in values.items():
                if getattr(row, name) != value:
                    setattr(row, name, value)
                    changed = True
            row.imported_at = now
            updated += changed
        for row in existing.values():
            self._session.delete(row)
        removed = len(existing)
        self._session.flush()

        result = DirectoryImportResult(
            connector_id=instance.id,
            users=sum(1 for kind, _ in incoming if kind is DirectoryKind.USER),
            groups=sum(1 for kind, _ in incoming if kind is DirectoryKind.GROUP),
            added=added,
            updated=updated,
            removed=removed,
            skipped=skipped,
            groups_supported=groups_supported,
        )
        self._audit.record(
            "directory.import",
            actor,
            tenant_id=instance.tenant_id,
            connector_id=str(instance.id),
            users=result.users,
            groups=result.groups,
            added=added,
            updated=updated,
            removed=removed,
            skipped=skipped,
        )
        # Jobs writing to this connector check their mappings against the new snapshot.
        MappingValidator(self._session).validate_connector(instance, actor=actor)
        return result

    def _instance(self, job: MigrationJob, connector_id: uuid.UUID) -> ConnectorInstance:
        instance = self._session.get(ConnectorInstance, connector_id)
        if instance is None or instance.tenant_id != job.tenant_id:
            raise LookupError(f"connector {connector_id} not found for job {job.id}")
        return instance


def _values(entry: DirectoryEntry) -> dict[str, object]:
    email = (entry.email or "").strip() or None
    if email is not None and len(email) > IDENTITY_LENGTH:
        email = None  # not an address the Platform can map
    name = (entry.display_name or "").strip() or None
    return {
        "email": email,
        "email_key": identity_key(email) if email is not None else None,
        "display_name": name[:MAX_DISPLAY_NAME_LENGTH] if name else None,
        "active": bool(entry.active),
        "extra_json": {str(k): str(v) for k, v in entry.extra.items()},
    }
