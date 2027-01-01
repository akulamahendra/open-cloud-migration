"""Directory entries and user mappings (Req 5.1, 5.2, 5.5).

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-28 09:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")
IDENTITY = 320
KEY = 1024


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=32)


def _timestamp(name: str) -> sa.Column[Any]:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def _tenant_id(table: str) -> tuple[sa.Column[Any], sa.ForeignKeyConstraint]:
    return (
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name=f"fk_{table}_tenant_id_tenants", ondelete="RESTRICT"
        ),
    )


def upgrade() -> None:
    op.create_table(
        "directory_entries",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("connector_id", sa.Uuid(), nullable=False),
        sa.Column("kind", _enum("directory_kind", "user", "group"), nullable=False),
        sa.Column("principal_id", sa.String(1024), nullable=False),
        sa.Column("email", sa.String(IDENTITY), nullable=True),
        sa.Column("email_key", sa.String(KEY), nullable=True),
        sa.Column("display_name", sa.String(500), nullable=True),
        sa.Column("active", sa.Boolean(), nullable=False),
        sa.Column("extra_json", JSON_TYPE, nullable=False),
        _timestamp("imported_at"),
        *_tenant_id("directory_entries"),
        sa.ForeignKeyConstraint(
            ["connector_id"],
            ["connector_instances.id"],
            name="fk_directory_entries_connector_id_connector_instances",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_directory_entries"),
        sa.UniqueConstraint(
            "connector_id",
            "kind",
            "principal_id",
            name="uq_directory_entries_connector_id_kind_principal_id",
        ),
    )
    op.create_index("ix_directory_entries_tenant_id", "directory_entries", ["tenant_id"])
    op.create_index(
        "ix_directory_entries_connector_id_email_key",
        "directory_entries",
        ["connector_id", "email_key"],
    )

    op.create_table(
        "user_mappings",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("source_identity", sa.String(IDENTITY), nullable=False),
        sa.Column("source_key", sa.String(KEY), nullable=False),
        sa.Column("dest_identity", sa.String(IDENTITY), nullable=False),
        sa.Column("method", _enum("mapping_method", "auto_email", "csv", "manual"), nullable=False),
        sa.Column("confirmed", sa.Boolean(), nullable=False),
        sa.Column("valid", sa.Boolean(), nullable=True),
        sa.Column("invalid_reason", sa.String(200), nullable=True),
        _timestamp("created_at"),
        _timestamp("updated_at"),
        *_tenant_id("user_mappings"),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["migration_jobs.id"],
            name="fk_user_mappings_job_id_migration_jobs",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_user_mappings"),
        sa.UniqueConstraint("job_id", "source_key", name="uq_user_mappings_job_id_source_key"),
    )
    op.create_index("ix_user_mappings_tenant_id", "user_mappings", ["tenant_id"])
    op.create_index("ix_user_mappings_job_id", "user_mappings", ["job_id"])


def downgrade() -> None:
    op.drop_table("user_mappings")
    op.drop_table("directory_entries")
