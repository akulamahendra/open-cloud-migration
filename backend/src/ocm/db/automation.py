"""Phase 10 models: Runbooks, GitOps repositories and self-healing (Req 22.3-22.8, 23).

- :class:`Runbook`: one stored version of a Runbook (YAML, ``apiVersion: ocm/v1``). Every
  import of a name adds a row with a higher ``version``; the highest is the Platform state
  that ``diff`` compares a new Runbook with (22.6).
- :class:`GitOpsRepository`: a Git repository and branch the GitOpsPoller watches for
  committed Runbook changes (22.7). The read-only deploy key, if any, is sealed in
  ``credentials``.
- :class:`RemediationAllowlist`: one version of a Tenant's Remediation_Allowlist; every
  edit adds a row with a higher ``version`` (23.7). The highest version is active.
- :class:`Remediation`: one remediation of a failed Migration_Item: the error class, the
  action, the allowlist version it was decided under, its status and the attempt count.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from ocm.db.base import Base
from ocm.db.models import TenantScoped, _enum
from ocm.db.types import JSONType

__all__ = [
    "GitOpsRepository",
    "Remediation",
    "RemediationAllowlist",
    "RemediationStatus",
    "Runbook",
    "RunbookSource",
]


class RunbookSource(enum.StrEnum):
    API = "api"
    GITOPS = "gitops"


class RemediationStatus(enum.StrEnum):
    EXECUTED = "executed"  # the action ran and the item was re-queued
    HELD = "held"  # not allowlisted: waits for an Administrator's confirmation
    FAILED = "failed"  # the item failed again after the action (or the action failed)
    SUCCEEDED = "succeeded"  # the item finished after the action
    REJECTED = "rejected"  # an Administrator declined a held remediation


class Runbook(TenantScoped, Base):
    __tablename__ = "runbooks"
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", "version", name="uq_runbooks_tenant_id_name_version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100))
    version: Mapped[int] = mapped_column(Integer)
    yaml_text: Mapped[str] = mapped_column(Text)
    schema_version: Mapped[str] = mapped_column(String(32))
    # Copied from a built-in Runbook of runbooks/builtin/ (Req 22.4).
    builtin: Mapped[bool] = mapped_column(Boolean, default=False)
    source: Mapped[RunbookSource] = mapped_column(
        _enum(RunbookSource, "runbook_source"), default=RunbookSource.API
    )
    git_commit: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class GitOpsRepository(TenantScoped, Base):
    __tablename__ = "gitops_repositories"
    __table_args__ = (UniqueConstraint("tenant_id", name="uq_gitops_repositories_tenant_id"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    url: Mapped[str] = mapped_column(String(1000))
    branch: Mapped[str] = mapped_column(String(200), default="main")
    # Directory of the repository holding Runbook files ("" is the root).
    path: Mapped[str] = mapped_column(String(500), default="")
    interval_minutes: Mapped[int] = mapped_column(Integer, default=5)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    credential_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("credentials.id", ondelete="SET NULL"), index=True
    )
    last_commit: Mapped[str | None] = mapped_column(String(64))
    last_polled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str | None] = mapped_column(String(500))
    updated_by: Mapped[str] = mapped_column(String(320))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )


class RemediationAllowlist(TenantScoped, Base):
    __tablename__ = "remediation_allowlists"
    __table_args__ = (
        UniqueConstraint(
            "tenant_id", "version", name="uq_remediation_allowlists_tenant_id_version"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    version: Mapped[int] = mapped_column(Integer)
    # [{"error_class", "action", "effects": [...]}]
    entries_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class Remediation(TenantScoped, Base):
    __tablename__ = "remediations"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("migration_jobs.id", ondelete="CASCADE"), index=True
    )
    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("migration_items.id", ondelete="CASCADE"), index=True
    )
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_class: Mapped[str] = mapped_column(String(64))
    # "rules" or "ai": who assigned the error class.
    classified_by: Mapped[str] = mapped_column(String(16))
    action: Mapped[str] = mapped_column(String(64))
    allowlist_version: Mapped[int] = mapped_column(Integer)
    status: Mapped[RemediationStatus] = mapped_column(
        _enum(RemediationStatus, "remediation_status")
    )
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
    decided_by: Mapped[str | None] = mapped_column(String(320))
