"""Permission results (design: Data Models ``PermissionResult``; Req 6, 8.1).

One row per source permission considered for a written item: who it was for, the source
and destination roles, and what happened (applied, downgraded, skipped, failed) with a
reason code. Rows feed the permission report (Req 6.3, 6.4) and rollback, which removes
destination permissions by ``applied_id`` (Req 8.1).
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, String, func
from sqlalchemy.orm import Mapped, mapped_column

from ocm.db.base import Base
from ocm.db.models import TenantScoped, _enum

__all__ = ["PermissionOutcome", "PermissionRecord", "PrincipalKind"]

PRINCIPAL_LENGTH = 1024
ROLE_LENGTH = 100


class PermissionOutcome(enum.StrEnum):
    APPLIED = "applied"
    DOWNGRADED = "downgraded"  # applied with a destination role ranked below the source role
    SKIPPED_EXTERNAL = "skipped_external"  # external sharing disabled for the job (Req 6.3)
    SKIPPED_UNMAPPED = "skipped_unmapped"  # no valid mapping for the principal (Req 6.1)
    FAILED = "failed"


class PrincipalKind(enum.StrEnum):
    USER = "user"
    GROUP = "group"
    DOMAIN = "domain"
    ANYONE = "anyone"


class PermissionRecord(TenantScoped, Base):
    """What happened to one source permission of one item."""

    __tablename__ = "permission_results"
    __table_args__ = (Index("ix_permission_results_job_id_outcome", "job_id", "outcome"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("migration_jobs.id", ondelete="CASCADE"))
    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("migration_items.id", ondelete="CASCADE"), index=True
    )
    principal: Mapped[str] = mapped_column(String(PRINCIPAL_LENGTH))  # source principal
    principal_type: Mapped[PrincipalKind] = mapped_column(_enum(PrincipalKind, "principal_kind"))
    dest_principal: Mapped[str | None] = mapped_column(String(PRINCIPAL_LENGTH))
    source_role: Mapped[str] = mapped_column(String(ROLE_LENGTH))
    dest_role: Mapped[str | None] = mapped_column(String(ROLE_LENGTH))
    outcome: Mapped[PermissionOutcome] = mapped_column(
        _enum(PermissionOutcome, "permission_outcome")
    )
    reason: Mapped[str | None] = mapped_column(String(64))
    # Destination permission id returned by write_permissions; rollback removes it.
    applied_id: Mapped[str | None] = mapped_column(String(1024))
    notification_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
