"""User mapping tables (design: Phase 3, Data Models ``UserMapping``; Req 5).

``directory_entries`` holds the users and groups imported from each ConnectorInstance by the
DirectoryImporter (Req 5.1). ``user_mappings`` holds one row per source user of a job: the
destination identity, how the mapping was made (Req 5.2), whether an Administrator has
confirmed it, and whether the MappingValidator found the destination account (Req 5.3).

Identities are email addresses compared case-insensitively. ``*_key`` columns hold the
lowercased form (:func:`ocm.mapping.formats.identity_key`) so lookups and uniqueness ignore
case while the display form is kept as entered.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ocm.db.base import Base
from ocm.db.models import TenantScoped, _enum
from ocm.db.types import JSONType

__all__ = ["DirectoryKind", "DirectoryRecord", "MappingMethod", "UserMapping"]

IDENTITY_LENGTH = 320  # RFC 5321 maximum address length, as users.email
# Lowercasing can lengthen a string (for example U+0130), so keys get more room.
KEY_LENGTH = 1024


class DirectoryKind(enum.StrEnum):
    USER = "user"
    GROUP = "group"


class MappingMethod(enum.StrEnum):
    AUTO_EMAIL = "auto_email"  # case-insensitive exact email match
    CSV = "csv"
    MANUAL = "manual"


class DirectoryRecord(TenantScoped, Base):
    """One user or group from a ConnectorInstance's directory (Req 5.1). Metadata only."""

    __tablename__ = "directory_entries"
    __table_args__ = (
        UniqueConstraint(
            "connector_id",
            "kind",
            "principal_id",
            name="uq_directory_entries_connector_id_kind_principal_id",
        ),
        Index("ix_directory_entries_connector_id_email_key", "connector_id", "email_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    connector_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("connector_instances.id", ondelete="CASCADE")
    )
    kind: Mapped[DirectoryKind] = mapped_column(_enum(DirectoryKind, "directory_kind"))
    principal_id: Mapped[str] = mapped_column(String(1024))
    email: Mapped[str | None] = mapped_column(String(IDENTITY_LENGTH))
    email_key: Mapped[str | None] = mapped_column(String(KEY_LENGTH))
    display_name: Mapped[str | None] = mapped_column(String(500))
    active: Mapped[bool] = mapped_column(Boolean, default=True)
    extra_json: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    imported_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )


class UserMapping(TenantScoped, Base):
    """Source user to destination user for one job (Req 5.2).

    ``valid`` is NULL until the MappingValidator checks the destination account, then True
    or False with ``invalid_reason``. Any change of ``dest_identity`` resets it to NULL.
    Items of a user run only when the mapping is ``confirmed`` and ``valid`` (Req 5.4).
    """

    __tablename__ = "user_mappings"
    __table_args__ = (
        UniqueConstraint("job_id", "source_key", name="uq_user_mappings_job_id_source_key"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("migration_jobs.id", ondelete="CASCADE"), index=True
    )
    source_identity: Mapped[str] = mapped_column(String(IDENTITY_LENGTH))
    source_key: Mapped[str] = mapped_column(String(KEY_LENGTH))
    dest_identity: Mapped[str] = mapped_column(String(IDENTITY_LENGTH))
    method: Mapped[MappingMethod] = mapped_column(_enum(MappingMethod, "mapping_method"))
    confirmed: Mapped[bool] = mapped_column(Boolean, default=False)
    valid: Mapped[bool | None] = mapped_column(Boolean)
    invalid_reason: Mapped[str | None] = mapped_column(String(200))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
