"""UserMapper: a job's user mappings from CSV, manual entry and email matching (Req 5.2, 5.5).

Precedence follows the design order (CSV import, manual entries, email matching):

* CSV import and manual entry are explicit Administrator actions; each replaces whatever
  mapping the source user had. CSV rows are confirmed unless the row says
  ``confirmed=false``; manual entries are confirmed.
* :meth:`UserMapper.auto_match` only fills gaps. It pairs imported source and destination
  directory users whose emails are equal ignoring case (no fuzzy matching), never touches
  CSV or manual mappings, and creates unconfirmed mappings for review.

Changing a mapping's destination clears ``valid`` (the MappingValidator checks it again).
Every change writes one Audit_Log entry. Methods flush; the caller commits.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass

from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.db.mapping import DirectoryKind, DirectoryRecord, MappingMethod, UserMapping
from ocm.db.models import MigrationJob
from ocm.mapping.formats import (
    CsvIssue,
    MappingRow,
    identity_error,
    identity_key,
    match_by_email,
    parse_mappings_csv,
    serialize_mappings_csv,
)

__all__ = [
    "AutoMatchResult",
    "CsvImportResult",
    "InvalidIdentityError",
    "UserMapper",
]


class InvalidIdentityError(ValueError):
    def __init__(self, field: str, value: str, problem: str) -> None:
        super().__init__(f"{field} {value!r} {problem}")
        self.field = field
        self.value = value
        self.problem = problem


@dataclass(frozen=True, slots=True)
class CsvImportResult:
    """Outcome of a CSV import. With ``errors`` nothing was applied."""

    created: int = 0
    updated: int = 0
    unchanged: int = 0
    errors: tuple[CsvIssue, ...] = ()

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass(frozen=True, slots=True)
class AutoMatchResult:
    created: int = 0
    updated: int = 0
    unchanged: int = 0
    kept_explicit: int = 0  # matches skipped because a CSV or manual mapping exists


class UserMapper:
    def __init__(self, session: Session) -> None:
        self._session = session
        self._audit = AuditLog(session)

    # ----- reads ------------------------------------------------------------------------

    def mappings(self, job: MigrationJob) -> list[UserMapping]:
        """The job's mappings, ordered by source key."""
        return list(
            self._session.scalars(
                select(UserMapping)
                .where(UserMapping.tenant_id == job.tenant_id, UserMapping.job_id == job.id)
                .order_by(UserMapping.source_key)
            )
        )

    def get(self, job: MigrationJob, source_identity: str) -> UserMapping | None:
        return self._session.scalar(
            select(UserMapping).where(
                UserMapping.tenant_id == job.tenant_id,
                UserMapping.job_id == job.id,
                UserMapping.source_key == identity_key(source_identity),
            )
        )

    def export_csv(self, job: MigrationJob) -> str:
        """The job's mappings in the import format (Req 5.5)."""
        return serialize_mappings_csv(
            MappingRow(m.source_identity, m.dest_identity, m.confirmed) for m in self.mappings(job)
        )

    # ----- CSV import -------------------------------------------------------------------

    def import_csv(self, job: MigrationJob, data: str | bytes, *, actor: str) -> CsvImportResult:
        """Apply an uploaded CSV file, all rows or none.

        Rows replace the mappings of their source users; mappings not in the file stay.
        """
        parsed = parse_mappings_csv(data)
        if not parsed.ok:
            return CsvImportResult(errors=parsed.errors)
        existing = self._by_key(job)
        created = updated = unchanged = 0
        for row in parsed.rows:
            mapping = existing.get(identity_key(row.source_identity))
            if mapping is None:
                self._add(
                    job, row.source_identity, row.dest_identity, MappingMethod.CSV, row.confirmed
                )
                created += 1
            elif (mapping.source_identity, mapping.dest_identity, mapping.confirmed) == (
                row.source_identity,
                row.dest_identity,
                row.confirmed,
            ):
                unchanged += 1
            else:
                self._replace(
                    mapping,
                    row.source_identity,
                    row.dest_identity,
                    MappingMethod.CSV,
                    row.confirmed,
                )
                updated += 1
        self._session.flush()
        self._audit.record(
            "user_mapping.csv_import",
            actor,
            tenant_id=job.tenant_id,
            job_id=str(job.id),
            rows=len(parsed.rows),
            created=created,
            updated=updated,
            unchanged=unchanged,
        )
        return CsvImportResult(created, updated, unchanged)

    # ----- manual entry -----------------------------------------------------------------

    def set(
        self, job: MigrationJob, source_identity: str, dest_identity: str, *, actor: str
    ) -> UserMapping:
        """Map ``source_identity`` to ``dest_identity`` as a confirmed manual mapping."""
        source_identity, dest_identity = source_identity.strip(), dest_identity.strip()
        for field, value in (
            ("source_identity", source_identity),
            ("dest_identity", dest_identity),
        ):
            problem = identity_error(value)
            if problem is not None:
                raise InvalidIdentityError(field, value, problem)
        mapping = self.get(job, source_identity)
        if mapping is None:
            mapping = self._add(job, source_identity, dest_identity, MappingMethod.MANUAL, True)
        else:
            self._replace(mapping, source_identity, dest_identity, MappingMethod.MANUAL, True)
        self._session.flush()
        self._audit.record(
            "user_mapping.set",
            actor,
            tenant_id=job.tenant_id,
            job_id=str(job.id),
            source_identity=source_identity,
            dest_identity=dest_identity,
        )
        return mapping

    def unset(self, job: MigrationJob, source_identity: str, *, actor: str) -> bool:
        """Remove the source user's mapping. Returns False when there was none."""
        mapping = self.get(job, source_identity.strip())
        if mapping is None:
            return False
        self._session.delete(mapping)
        self._session.flush()
        self._audit.record(
            "user_mapping.unset",
            actor,
            tenant_id=job.tenant_id,
            job_id=str(job.id),
            source_identity=mapping.source_identity,
            dest_identity=mapping.dest_identity,
            method=mapping.method.value,
        )
        return True

    def confirm(self, job: MigrationJob, source_identities: Iterable[str], *, actor: str) -> int:
        """Confirm the listed source users' mappings. Returns how many changed."""
        keys = {identity_key(s.strip()) for s in source_identities}
        changed = [m for k, m in self._by_key(job).items() if k in keys and not m.confirmed]
        for mapping in changed:
            mapping.confirmed = True
        self._session.flush()
        if changed:
            self._audit.record(
                "user_mapping.confirm",
                actor,
                tenant_id=job.tenant_id,
                job_id=str(job.id),
                source_identities=sorted(m.source_identity for m in changed),
            )
        return len(changed)

    # ----- email matching ---------------------------------------------------------------

    def auto_match(self, job: MigrationJob, *, actor: str) -> AutoMatchResult:
        """Map imported source users to destination users with the same email (any case).

        Uses the ``directory_entries`` of the job's connectors (import them first). Creates
        unconfirmed ``auto_email`` mappings for unmapped users and updates earlier
        ``auto_email`` mappings whose match changed; CSV and manual mappings are kept.
        """
        matches = match_by_email(
            self._directory_emails(job, job.source_conn), self._directory_emails(job, job.dest_conn)
        )
        existing = self._by_key(job)
        created = updated = unchanged = kept = 0
        for match in matches:
            mapping = existing.get(identity_key(match.source_identity))
            if mapping is None:
                self._add(
                    job, match.source_identity, match.dest_identity, MappingMethod.AUTO_EMAIL, False
                )
                created += 1
            elif mapping.method is not MappingMethod.AUTO_EMAIL:
                kept += 1
            elif identity_key(mapping.dest_identity) == identity_key(match.dest_identity):
                unchanged += 1
            else:
                self._replace(
                    mapping,
                    match.source_identity,
                    match.dest_identity,
                    MappingMethod.AUTO_EMAIL,
                    False,
                )
                updated += 1
        self._session.flush()
        self._audit.record(
            "user_mapping.auto_email",
            actor,
            tenant_id=job.tenant_id,
            job_id=str(job.id),
            matched=len(matches),
            created=created,
            updated=updated,
            unchanged=unchanged,
            kept_explicit=kept,
        )
        return AutoMatchResult(created, updated, unchanged, kept)

    # ----- internals --------------------------------------------------------------------

    def _by_key(self, job: MigrationJob) -> dict[str, UserMapping]:
        return {m.source_key: m for m in self.mappings(job)}

    def _directory_emails(self, job: MigrationJob, connector_id: uuid.UUID) -> list[str]:
        emails = self._session.scalars(
            select(DirectoryRecord.email).where(
                DirectoryRecord.tenant_id == job.tenant_id,
                DirectoryRecord.connector_id == connector_id,
                DirectoryRecord.kind == DirectoryKind.USER,
                DirectoryRecord.email.is_not(None),
            )
        )
        return [e for e in emails if e is not None and identity_error(e) is None]

    def _add(
        self,
        job: MigrationJob,
        source_identity: str,
        dest_identity: str,
        method: MappingMethod,
        confirmed: bool,
    ) -> UserMapping:
        mapping = UserMapping(
            tenant_id=job.tenant_id,
            job_id=job.id,
            source_identity=source_identity,
            source_key=identity_key(source_identity),
            dest_identity=dest_identity,
            method=method,
            confirmed=confirmed,
            valid=None,
            invalid_reason=None,
        )
        self._session.add(mapping)
        return mapping

    @staticmethod
    def _replace(
        mapping: UserMapping,
        source_identity: str,
        dest_identity: str,
        method: MappingMethod,
        confirmed: bool,
    ) -> None:
        if identity_key(mapping.dest_identity) != identity_key(dest_identity):
            mapping.valid = None  # a new destination has not been validated
            mapping.invalid_reason = None
        mapping.source_identity = source_identity
        mapping.dest_identity = dest_identity
        mapping.method = method
        mapping.confirmed = confirmed
