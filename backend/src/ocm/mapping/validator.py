"""MappingValidator: flag user mappings whose destination account is unusable (Req 5.3).

A mapping's ``dest_identity`` is looked up, ignoring case, among the ``email`` values of the
destination connector's ``directory_entries`` (imported by the DirectoryImporter). It is
valid when at least one matching entry is an active user. Otherwise ``valid`` is False with
``invalid_reason``:

* ``DEST_NOT_FOUND``: no entry has that address;
* ``DEST_NOT_USER``: only groups have that address;
* ``DEST_INACTIVE``: every user with that address is inactive (suspended, disabled).

When the destination directory has no entries (not imported yet) mappings are left
unvalidated (``valid`` NULL), which the mapping gate treats as not ready.

Several source users mapped to the same destination account are allowed (account
consolidation); the design does not ask for them to be flagged.

The DirectoryImporter calls :meth:`MappingValidator.validate_connector` after every import,
so a re-imported destination directory re-validates the mappings of the jobs that write to
it. Changes write one Audit_Log entry per job. Methods flush; the caller commits.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.db.mapping import DirectoryKind, DirectoryRecord, UserMapping
from ocm.db.models import ConnectorInstance, JobStatus, MigrationJob
from ocm.mapping.formats import identity_key

__all__ = [
    "DEST_INACTIVE",
    "DEST_NOT_FOUND",
    "DEST_NOT_USER",
    "DestinationEntry",
    "MappingValidator",
    "ValidationResult",
    "check_destination",
]

DEST_NOT_FOUND: Final = "DEST_NOT_FOUND"
DEST_NOT_USER: Final = "DEST_NOT_USER"
DEST_INACTIVE: Final = "DEST_INACTIVE"

FINISHED_JOB_STATUSES: Final = frozenset(
    {JobStatus.COMPLETED, JobStatus.CANCELLED, JobStatus.FAILED}
)


@dataclass(frozen=True, slots=True)
class DestinationEntry:
    kind: DirectoryKind
    active: bool


def check_destination(entries: Iterable[DestinationEntry]) -> str | None:
    """Why a destination with these directory entries is invalid, or None when it is valid."""
    found = list(entries)
    users = [e for e in found if e.kind is DirectoryKind.USER]
    if not users:
        return DEST_NOT_USER if found else DEST_NOT_FOUND
    if not any(u.active for u in users):
        return DEST_INACTIVE
    return None


@dataclass(frozen=True, slots=True)
class ValidationResult:
    job_id: uuid.UUID
    valid: int
    invalid: int
    unvalidated: int
    changed: int
    directory_imported: bool


class MappingValidator:
    def __init__(self, session: Session) -> None:
        self._session = session
        self._audit = AuditLog(session)

    def validate_job(self, job: MigrationJob, *, actor: str) -> ValidationResult:
        """Set ``valid`` and ``invalid_reason`` on every mapping of ``job``."""
        imported, directory = self._directory(job.tenant_id, job.dest_conn)
        mappings = list(
            self._session.scalars(
                select(UserMapping).where(
                    UserMapping.tenant_id == job.tenant_id, UserMapping.job_id == job.id
                )
            )
        )
        changed = 0
        for mapping in mappings:
            if imported:
                reason = check_destination(directory.get(identity_key(mapping.dest_identity), ()))
                state: tuple[bool | None, str | None] = (reason is None, reason)
            else:
                state = (None, None)
            if (mapping.valid, mapping.invalid_reason) != state:
                mapping.valid, mapping.invalid_reason = state
                changed += 1
        self._session.flush()
        result = ValidationResult(
            job_id=job.id,
            valid=sum(1 for m in mappings if m.valid is True),
            invalid=sum(1 for m in mappings if m.valid is False),
            unvalidated=sum(1 for m in mappings if m.valid is None),
            changed=changed,
            directory_imported=imported,
        )
        if changed:
            self._audit.record(
                "user_mapping.validate",
                actor,
                tenant_id=job.tenant_id,
                job_id=str(job.id),
                valid=result.valid,
                invalid=result.invalid,
                unvalidated=result.unvalidated,
                changed=changed,
            )
        return result

    def validate_connector(
        self, instance: ConnectorInstance, *, actor: str
    ) -> list[ValidationResult]:
        """Re-validate the jobs that are not finished and write to ``instance``."""
        jobs = self._session.scalars(
            select(MigrationJob)
            .where(
                MigrationJob.tenant_id == instance.tenant_id,
                MigrationJob.dest_conn == instance.id,
                MigrationJob.status.not_in(list(FINISHED_JOB_STATUSES)),
            )
            .order_by(MigrationJob.created_at, MigrationJob.id)
        )
        return [self.validate_job(job, actor=actor) for job in list(jobs)]

    def _directory(
        self, tenant_id: uuid.UUID, connector_id: uuid.UUID
    ) -> tuple[bool, dict[str, list[DestinationEntry]]]:
        """Whether the connector has any entries, and its entries by email key."""
        rows = self._session.execute(
            select(DirectoryRecord.kind, DirectoryRecord.active, DirectoryRecord.email_key).where(
                DirectoryRecord.tenant_id == tenant_id,
                DirectoryRecord.connector_id == connector_id,
            )
        )
        by_key: dict[str, list[DestinationEntry]] = defaultdict(list)
        imported = False
        for row in rows:
            imported = True
            if row.email_key is not None:
                by_key[row.email_key].append(DestinationEntry(row.kind, bool(row.active)))
        return imported, dict(by_key)
