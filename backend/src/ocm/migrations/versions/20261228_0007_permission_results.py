"""Permission results per item (Req 6.1-6.4, 8.1).

Revision ID: 0007
Revises: 0006
Create Date: 2026-12-28 12:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0007"
down_revision: str | None = "0006"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=32)


def upgrade() -> None:
    op.create_table(
        "permission_results",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("item_id", sa.Uuid(), nullable=False),
        sa.Column("principal", sa.String(1024), nullable=False),
        sa.Column(
            "principal_type",
            _enum("principal_kind", "user", "group", "domain", "anyone"),
            nullable=False,
        ),
        sa.Column("dest_principal", sa.String(1024), nullable=True),
        sa.Column("source_role", sa.String(100), nullable=False),
        sa.Column("dest_role", sa.String(100), nullable=True),
        sa.Column(
            "outcome",
            _enum(
                "permission_outcome",
                "applied",
                "downgraded",
                "skipped_external",
                "skipped_unmapped",
                "failed",
            ),
            nullable=False,
        ),
        sa.Column("reason", sa.String(64), nullable=True),
        sa.Column("applied_id", sa.String(1024), nullable=True),
        sa.Column("notification_sent", sa.Boolean(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name="fk_permission_results_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["migration_jobs.id"],
            name="fk_permission_results_job_id_migration_jobs",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["migration_items.id"],
            name="fk_permission_results_item_id_migration_items",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_permission_results"),
    )
    op.create_index("ix_permission_results_tenant_id", "permission_results", ["tenant_id"])
    op.create_index("ix_permission_results_item_id", "permission_results", ["item_id"])
    op.create_index(
        "ix_permission_results_job_id_outcome", "permission_results", ["job_id", "outcome"]
    )


def downgrade() -> None:
    op.drop_table("permission_results")
