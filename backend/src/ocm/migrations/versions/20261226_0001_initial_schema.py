"""Initial schema: tenants, identity, connectors, jobs, items, write records, audit log.

Seeds the implicit default Tenant used when MSP_Mode is disabled (Req 30.7).

Revision ID: 0001
Revises:
Create Date: 2026-12-26 18:05:15+00:00
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

# Frozen copies of ocm.db.models constants: migrations must not import application code.
DEFAULT_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000001")
ROLES = ("Admin", "Operator", "Viewer", "MSPAdmin")

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
TEXT_ARRAY = sa.JSON().with_variant(postgresql.ARRAY(sa.Text()), "postgresql")


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=32)


def _created_at(name: str = "created_at") -> sa.Column[Any]:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def _tenant_id(table: str) -> tuple[sa.Column[Any], sa.ForeignKeyConstraint]:
    return (
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=f"fk_{table}_tenant_id_tenants", ondelete="RESTRICT"
        ),
    )


def _index_tenant_id(table: str) -> None:
    op.create_index(f"ix_{table}_tenant_id", table, ["tenant_id"])


def upgrade() -> None:
    tenants = op.create_table(
        "tenants",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("slug", sa.String(63), nullable=False),
        sa.Column("branding_logo", sa.Text(), nullable=True),
        sa.Column("branding_name", sa.String(200), nullable=True),
        sa.Column("worker_quota", sa.Integer(), nullable=True),
        sa.Column("residency_policy_id", sa.Uuid(), nullable=True),
        sa.Column("dek_wrapped", sa.LargeBinary(), nullable=True),
        _created_at(),
        sa.PrimaryKeyConstraint("id", name="pk_tenants"),
        sa.UniqueConstraint("slug", name="uq_tenants_slug"),
    )

    op.create_table(
        "audit_log",
        sa.Column(
            "id",
            sa.BigInteger().with_variant(sa.Integer(), "sqlite"),
            autoincrement=True,
            nullable=False,
        ),
        _created_at("ts"),
        sa.Column("actor", sa.String(320), nullable=False),
        sa.Column("action", sa.String(128), nullable=False),
        sa.Column("details_json", JSON_TYPE, nullable=False),
        sa.Column("prev_hash", sa.String(64), nullable=True),
        sa.Column("entry_hash", sa.String(64), nullable=False),
        *_tenant_id("audit_log"),
        sa.PrimaryKeyConstraint("id", name="pk_audit_log"),
        sa.UniqueConstraint("entry_hash", name="uq_audit_log_entry_hash"),
    )
    _index_tenant_id("audit_log")
    op.create_index("ix_audit_log_tenant_id_ts", "audit_log", ["tenant_id", "ts"])

    op.create_table(
        "credentials",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("ciphertext", sa.LargeBinary(), nullable=False),
        sa.Column("nonce", sa.LargeBinary(), nullable=False),
        sa.Column("aad", sa.LargeBinary(), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        _created_at(),
        *_tenant_id("credentials"),
        sa.PrimaryKeyConstraint("id", name="pk_credentials"),
    )
    _index_tenant_id("credentials")

    op.create_table(
        "users",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("email", sa.String(320), nullable=False),
        sa.Column("password_hash", sa.Text(), nullable=True),
        sa.Column("oidc_sub", sa.String(255), nullable=True),
        sa.Column("role", _enum("user_role", *ROLES), nullable=False),
        _created_at(),
        *_tenant_id("users"),
        sa.PrimaryKeyConstraint("id", name="pk_users"),
        sa.UniqueConstraint("tenant_id", "email", name="uq_users_tenant_id_email"),
        sa.UniqueConstraint("tenant_id", "oidc_sub", name="uq_users_tenant_id_oidc_sub"),
    )
    _index_tenant_id("users")

    op.create_table(
        "api_tokens",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("user_id", sa.Uuid(), nullable=False),
        sa.Column("role", _enum("api_token_role", *ROLES), nullable=False),
        sa.Column("hash", sa.String(128), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=True),
        _created_at(),
        *_tenant_id("api_tokens"),
        sa.ForeignKeyConstraint(
            ["user_id"], ["users.id"], name="fk_api_tokens_user_id_users", ondelete="CASCADE"
        ),
        sa.PrimaryKeyConstraint("id", name="pk_api_tokens"),
        sa.UniqueConstraint("hash", name="uq_api_tokens_hash"),
    )
    _index_tenant_id("api_tokens")
    op.create_index("ix_api_tokens_user_id", "api_tokens", ["user_id"])

    op.create_table(
        "connector_instances",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column("type", sa.String(100), nullable=False),
        sa.Column("plugin_version", sa.String(64), nullable=True),
        sa.Column("config_json", JSON_TYPE, nullable=False),
        sa.Column("credential_id", sa.Uuid(), nullable=True),
        _created_at(),
        *_tenant_id("connector_instances"),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["credentials.id"],
            name="fk_connector_instances_credential_id_credentials",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_connector_instances"),
        sa.UniqueConstraint("tenant_id", "name", name="uq_connector_instances_tenant_id_name"),
    )
    _index_tenant_id("connector_instances")
    op.create_index(
        "ix_connector_instances_credential_id", "connector_instances", ["credential_id"]
    )

    op.create_table(
        "migration_jobs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=True),
        sa.Column("kind", _enum("job_kind", "storage", "mail", "chat", "database"), nullable=False),
        sa.Column("source_conn", sa.Uuid(), nullable=False),
        sa.Column("dest_conn", sa.Uuid(), nullable=False),
        sa.Column("scope_json", JSON_TYPE, nullable=False),
        sa.Column("options_json", JSON_TYPE, nullable=False),
        sa.Column(
            "status",
            _enum(
                "job_status",
                "pending",
                "enumerating",
                "running",
                "paused",
                "completed",
                "failed",
                "cancelled",
            ),
            nullable=False,
        ),
        sa.Column("concurrency_min", sa.Integer(), nullable=False),
        sa.Column("concurrency_max", sa.Integer(), nullable=False),
        sa.Column("adaptive", sa.Boolean(), nullable=False),
        sa.Column("self_healing", sa.Boolean(), nullable=False),
        sa.Column("delta_cursor", sa.Text(), nullable=True),
        sa.Column("last_pass_at", sa.DateTime(timezone=True), nullable=True),
        _created_at(),
        *_tenant_id("migration_jobs"),
        sa.ForeignKeyConstraint(
            ["source_conn"],
            ["connector_instances.id"],
            name="fk_migration_jobs_source_conn_connector_instances",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["dest_conn"],
            ["connector_instances.id"],
            name="fk_migration_jobs_dest_conn_connector_instances",
            ondelete="RESTRICT",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_migration_jobs"),
    )
    _index_tenant_id("migration_jobs")
    op.create_index("ix_migration_jobs_plan_id", "migration_jobs", ["plan_id"])
    op.create_index("ix_migration_jobs_source_conn", "migration_jobs", ["source_conn"])
    op.create_index("ix_migration_jobs_dest_conn", "migration_jobs", ["dest_conn"])

    op.create_table(
        "batches",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column(
            "status",
            _enum("batch_status", "pending", "running", "completed", "failed", "rolled_back"),
            nullable=False,
        ),
        sa.Column("validated_at", sa.DateTime(timezone=True), nullable=True),
        _created_at(),
        *_tenant_id("batches"),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["migration_jobs.id"],
            name="fk_batches_job_id_migration_jobs",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_batches"),
    )
    _index_tenant_id("batches")
    op.create_index("ix_batches_job_id", "batches", ["job_id"])

    op.create_table(
        "migration_items",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=True),
        sa.Column("source_id", sa.String(1024), nullable=False),
        sa.Column("source_path", sa.Text(), nullable=False),
        sa.Column("dest_path", sa.Text(), nullable=True),
        sa.Column("original_name", sa.Text(), nullable=True),
        sa.Column("type", sa.String(64), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=True),
        sa.Column("source_hash", sa.String(256), nullable=True),
        sa.Column("dest_hash", sa.String(256), nullable=True),
        sa.Column(
            "status",
            _enum("item_status", "pending", "in_progress", "done", "failed", "skipped", "held"),
            nullable=False,
        ),
        sa.Column("attempt", sa.Integer(), nullable=False),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("owner_source_user", sa.String(320), nullable=True),
        _created_at(),
        *_tenant_id("migration_items"),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["migration_jobs.id"],
            name="fk_migration_items_job_id_migration_jobs",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["batches.id"],
            name="fk_migration_items_batch_id_batches",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_migration_items"),
        sa.UniqueConstraint("job_id", "source_id", name="uq_migration_items_job_id_source_id"),
    )
    _index_tenant_id("migration_items")
    op.create_index("ix_migration_items_batch_id", "migration_items", ["batch_id"])
    op.create_index("ix_migration_items_job_id_status", "migration_items", ["job_id", "status"])

    op.create_table(
        "write_records",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("item_id", sa.Uuid(), nullable=False),
        sa.Column("dest_id", sa.String(1024), nullable=False),
        sa.Column(
            "action", _enum("write_action", "created", "overwritten", "deleted"), nullable=False
        ),
        sa.Column("prior_version_id", sa.String(1024), nullable=True),
        sa.Column("applied_permission_ids", TEXT_ARRAY, nullable=False),
        sa.Column("notification_sent", sa.Boolean(), nullable=False),
        _created_at(),
        *_tenant_id("write_records"),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["migration_items.id"],
            name="fk_write_records_item_id_migration_items",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_write_records"),
    )
    _index_tenant_id("write_records")
    op.create_index("ix_write_records_item_id", "write_records", ["item_id"])

    op.bulk_insert(
        tenants,
        [{"id": DEFAULT_TENANT_ID, "name": "Default", "slug": "default"}],
    )


def downgrade() -> None:
    for table in (
        "write_records",
        "migration_items",
        "batches",
        "migration_jobs",
        "connector_instances",
        "api_tokens",
        "users",
        "credentials",
        "audit_log",
        "tenants",
    ):
        op.drop_table(table)
