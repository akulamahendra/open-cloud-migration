"""Phase 1 ORM models (design: Data Models).

Every tenant-owned table carries ``tenant_id`` (NOT NULL, indexed, FK to ``tenants``).
Single-tenant installs (MSP_Mode disabled, Req 30.7) use one implicit default Tenant,
``DEFAULT_TENANT_ID``, which the initial migration inserts.

Enumerated columns are stored as VARCHAR with a CHECK constraint (``native_enum=False``)
so later phases can add values without ``ALTER TYPE``.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import (
    BigInteger,
    Boolean,
    DateTime,
    Enum,
    ForeignKey,
    Index,
    Integer,
    LargeBinary,
    String,
    Text,
    UniqueConstraint,
    func,
    text,
)
from sqlalchemy.orm import Mapped, mapped_column

from ocm.db.base import Base
from ocm.db.types import JSONType, TextArray

DEFAULT_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
DEFAULT_TENANT_SLUG = "default"
DEFAULT_TENANT_NAME = "Default"
# Retries after the first failed attempt before an item is marked failed (Req 2.12).
DEFAULT_MAX_RETRIES = 3


def _enum(enum_cls: type[enum.Enum], name: str) -> Enum:
    return Enum(
        enum_cls,
        name=name,
        native_enum=False,
        create_constraint=True,
        length=32,
        validate_strings=True,
        values_callable=lambda members: [m.value for m in members],
    )


class Role(enum.StrEnum):
    ADMIN = "Admin"
    OPERATOR = "Operator"
    VIEWER = "Viewer"
    MSP_ADMIN = "MSPAdmin"


class JobKind(enum.StrEnum):
    STORAGE = "storage"
    MAIL = "mail"
    CHAT = "chat"
    DATABASE = "database"


class JobStatus(enum.StrEnum):
    PENDING = "pending"
    ENUMERATING = "enumerating"
    RUNNING = "running"
    PAUSED = "paused"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"
    # No worker in a region permitted by the Tenant's Residency_Policy (Req 14.1).
    BLOCKED_RESIDENCY = "blocked_residency"


class BatchStatus(enum.StrEnum):
    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"


class ItemStatus(enum.StrEnum):
    PENDING = "pending"
    IN_PROGRESS = "in_progress"
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"
    HELD = "held"


class WriteAction(enum.StrEnum):
    CREATED = "created"
    OVERWRITTEN = "overwritten"
    DELETED = "deleted"


def _uuid_pk() -> Mapped[uuid.UUID]:
    return mapped_column(primary_key=True, default=uuid.uuid4)


def _created_at() -> Mapped[datetime]:
    return mapped_column(DateTime(timezone=True), server_default=func.now())


class TenantScoped:
    """Mixin for tenant-owned tables."""

    tenant_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("tenants.id", ondelete="RESTRICT"), index=True
    )


class Tenant(Base):
    __tablename__ = "tenants"

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(200))
    slug: Mapped[str] = mapped_column(String(63), unique=True)
    branding_logo: Mapped[str | None] = mapped_column(Text)
    branding_name: Mapped[str | None] = mapped_column(String(200))
    worker_quota: Mapped[int | None] = mapped_column(Integer)
    # Id of the Tenant's residency_policies row (unique per Tenant). No FK: the policy row
    # already references the Tenant, and a cycle would complicate Tenant creation.
    residency_policy_id: Mapped[uuid.UUID | None]
    # Tenant DEK wrapped by the KEK (Credential_Store, task 2.2).
    dek_wrapped: Mapped[bytes | None] = mapped_column(LargeBinary)
    created_at: Mapped[datetime] = _created_at()


class User(TenantScoped, Base):
    __tablename__ = "users"
    __table_args__ = (
        UniqueConstraint("tenant_id", "email", name="uq_users_tenant_id_email"),
        UniqueConstraint("tenant_id", "oidc_sub", name="uq_users_tenant_id_oidc_sub"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    email: Mapped[str] = mapped_column(String(320))
    password_hash: Mapped[str | None] = mapped_column(Text)
    oidc_sub: Mapped[str | None] = mapped_column(String(255))
    role: Mapped[Role] = mapped_column(_enum(Role, "user_role"))
    created_at: Mapped[datetime] = _created_at()
    # Sign-out and password changes set it; session tokens issued earlier are rejected.
    sessions_valid_after: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))


class ApiToken(TenantScoped, Base):
    __tablename__ = "api_tokens"

    id: Mapped[uuid.UUID] = _uuid_pk()
    user_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("users.id", ondelete="CASCADE"), index=True
    )
    role: Mapped[Role] = mapped_column(_enum(Role, "api_token_role"))
    hash: Mapped[str] = mapped_column(String(128), unique=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class Credential(TenantScoped, Base):
    __tablename__ = "credentials"

    id: Mapped[uuid.UUID] = _uuid_pk()
    ciphertext: Mapped[bytes] = mapped_column(LargeBinary)
    nonce: Mapped[bytes] = mapped_column(LargeBinary)
    aad: Mapped[bytes] = mapped_column(LargeBinary)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class ConnectorInstance(TenantScoped, Base):
    __tablename__ = "connector_instances"
    # Runbooks reference connectors by name (connectorRef), so names are unique per Tenant.
    __table_args__ = (
        UniqueConstraint("tenant_id", "name", name="uq_connector_instances_tenant_id_name"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    name: Mapped[str] = mapped_column(String(200))
    type: Mapped[str] = mapped_column(String(100))
    plugin_version: Mapped[str | None] = mapped_column(String(64))
    config_json: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    credential_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("credentials.id", ondelete="SET NULL"), index=True
    )
    created_at: Mapped[datetime] = _created_at()


class MigrationJob(TenantScoped, Base):
    __tablename__ = "migration_jobs"

    id: Mapped[uuid.UUID] = _uuid_pk()
    plan_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("migration_plans.id", ondelete="SET NULL"), index=True
    )
    kind: Mapped[JobKind] = mapped_column(_enum(JobKind, "job_kind"))
    source_conn: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("connector_instances.id", ondelete="RESTRICT"), index=True
    )
    dest_conn: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("connector_instances.id", ondelete="RESTRICT"), index=True
    )
    scope_json: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    options_json: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    status: Mapped[JobStatus] = mapped_column(
        _enum(JobStatus, "job_status"), default=JobStatus.PENDING
    )
    concurrency_min: Mapped[int] = mapped_column(Integer, default=1)
    concurrency_max: Mapped[int] = mapped_column(Integer, default=8)
    adaptive: Mapped[bool] = mapped_column(Boolean, default=False)
    self_healing: Mapped[bool] = mapped_column(Boolean, default=False)
    # Retries per item after its first failed attempt (Req 2.12).
    max_retries: Mapped[int] = mapped_column(
        Integer, default=DEFAULT_MAX_RETRIES, server_default=text(str(DEFAULT_MAX_RETRIES))
    )
    # Delta passes (Req 7.1, 7.2). ``delta_cursor`` (change feed) and ``delta_high_water_at``
    # (modified-timestamp fallback) belong to the last successful pass; ``pass_cursor`` and
    # ``pass_started_at`` belong to the pass in progress and are promoted only when it
    # completes without failed items.
    pending_dispatch: Mapped[str | None] = mapped_column(String(80), index=True)
    delta_cursor: Mapped[str | None] = mapped_column(Text)
    delta_high_water_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    pass_cursor: Mapped[str | None] = mapped_column(Text)
    pass_started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_pass_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Region queue the job was routed to by the JobRouter (Req 14.1); NULL: default queue.
    region: Mapped[str | None] = mapped_column(String(64))
    # First run and terminal transition, for actual duration next to the estimate (Req 25.4).
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class Batch(TenantScoped, Base):
    __tablename__ = "batches"

    id: Mapped[uuid.UUID] = _uuid_pk()
    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("migration_jobs.id", ondelete="CASCADE"), index=True
    )
    name: Mapped[str] = mapped_column(String(200))
    status: Mapped[BatchStatus] = mapped_column(
        _enum(BatchStatus, "batch_status"), default=BatchStatus.PENDING
    )
    validated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class MigrationItem(TenantScoped, Base):
    __tablename__ = "migration_items"
    __table_args__ = (
        # Makes enumeration idempotent: ON CONFLICT (job_id, source_id) DO NOTHING (Req 2.2).
        UniqueConstraint("job_id", "source_id", name="uq_migration_items_job_id_source_id"),
        # Dispatcher claims pending items per job.
        Index("ix_migration_items_job_id_status", "job_id", "status"),
        # Lease reset finds stale in_progress items across jobs (Req 2.13).
        Index("ix_migration_items_status_claimed_at", "status", "claimed_at"),
    )

    id: Mapped[uuid.UUID] = _uuid_pk()
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("migration_jobs.id", ondelete="CASCADE"))
    batch_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("batches.id", ondelete="SET NULL"), index=True
    )
    source_id: Mapped[str] = mapped_column(String(1024))
    # Source id of the parent node; transfer_item maps it to the parent item's dest_id.
    source_parent_id: Mapped[str | None] = mapped_column(String(1024))
    source_path: Mapped[str] = mapped_column(Text)
    # ItemMeta fields without their own column (name, mime_type, hash_algorithm, timestamps,
    # version_count, extra), so transfer_item can rebuild the ItemMeta. Never Content.
    source_meta_json: Mapped[dict[str, Any] | None] = mapped_column(JSONType)
    dest_id: Mapped[str | None] = mapped_column(String(1024))
    dest_path: Mapped[str | None] = mapped_column(Text)
    original_name: Mapped[str | None] = mapped_column(Text)
    type: Mapped[str] = mapped_column(String(64))
    size: Mapped[int | None] = mapped_column(BigInteger)
    source_hash: Mapped[str | None] = mapped_column(String(256))
    dest_hash: Mapped[str | None] = mapped_column(String(256))
    status: Mapped[ItemStatus] = mapped_column(
        _enum(ItemStatus, "item_status"), default=ItemStatus.PENDING
    )
    # Incremented by every dispatcher claim; transfers and status updates are fenced on it.
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    # Failed attempts that count against migration_jobs.max_retries (Req 2.12).
    failure_count: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    # Times the Validation_Service re-queued the item (Req 13.4).
    validation_attempts: Mapped[int] = mapped_column(Integer, default=0, server_default=text("0"))
    # Lease start of the current claim; stale in_progress items are reset (Req 2.13).
    claimed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Retry backoff: a pending item is not claimed before this time.
    next_attempt_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    # FeatureFallback actions applied to the item, for the item report (Req 3.3): a list
    # of {"feature", "action", "reason", "detail"?}. NULL until a transfer plans the item.
    fallbacks_json: Mapped[list[dict[str, Any]] | None] = mapped_column(JSONType)
    owner_source_user: Mapped[str | None] = mapped_column(String(320))
    created_at: Mapped[datetime] = _created_at()


class WriteRecord(TenantScoped, Base):
    __tablename__ = "write_records"

    id: Mapped[uuid.UUID] = _uuid_pk()
    item_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("migration_items.id", ondelete="CASCADE"), index=True
    )
    dest_id: Mapped[str] = mapped_column(String(1024))
    action: Mapped[WriteAction] = mapped_column(_enum(WriteAction, "write_action"))
    prior_version_id: Mapped[str | None] = mapped_column(String(1024))
    applied_permission_ids: Mapped[list[str]] = mapped_column(TextArray, default=list)
    notification_sent: Mapped[bool] = mapped_column(Boolean, default=False)
    # Set when a Batch rollback reversed this write (Req 8.2, 8.3).
    reversed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = _created_at()


class AuditEntry(TenantScoped, Base):
    """Append-only, hash-chained audit entry (writer in task 2.4, DB enforcement in Phase 6)."""

    __tablename__ = "audit_log"
    __table_args__ = (Index("ix_audit_log_tenant_id_ts", "tenant_id", "ts"),)

    # BIGSERIAL on PostgreSQL; SQLite only autoincrements INTEGER primary keys.
    id: Mapped[int] = mapped_column(
        BigInteger().with_variant(Integer(), "sqlite"), primary_key=True, autoincrement=True
    )
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    actor: Mapped[str] = mapped_column(String(320))
    action: Mapped[str] = mapped_column(String(128))
    details_json: Mapped[dict[str, Any]] = mapped_column(JSONType, default=dict)
    # SHA-256 hex digests; prev_hash is NULL only for the first entry of a chain.
    prev_hash: Mapped[str | None] = mapped_column(String(64))
    entry_hash: Mapped[str] = mapped_column(String(64), unique=True)
