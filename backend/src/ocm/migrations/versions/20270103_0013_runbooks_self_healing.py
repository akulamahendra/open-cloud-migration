"""Runbooks, GitOps repositories, Remediation_Allowlists and remediations (Req 22, 23).

Also adds the foreign key and index from ``migration_plans.runbook_id`` to ``runbooks``
that revision 0012 left out (on SQLite through a batch rebuild).

Revision ID: 0013
Revises: 0012
Create Date: 2027-01-03 09:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=32)


def _tenant(table: str) -> list[Any]:
    return [
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["tenant_id"],
            ["tenants.id"],
            name=f"fk_{table}_tenant_id_tenants",
            ondelete="RESTRICT",
        ),
    ]


def _now(name: str) -> sa.Column[Any]:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def upgrade() -> None:
    op.create_table(
        "runbooks",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("yaml_text", sa.Text(), nullable=False),
        sa.Column("schema_version", sa.String(32), nullable=False),
        sa.Column("builtin", sa.Boolean(), nullable=False),
        sa.Column("source", _enum("runbook_source", "api", "gitops"), nullable=False),
        sa.Column("git_commit", sa.String(64), nullable=True),
        sa.Column("created_by", sa.String(320), nullable=False),
        _now("created_at"),
        *_tenant("runbooks"),
        sa.PrimaryKeyConstraint("id", name="pk_runbooks"),
        sa.UniqueConstraint(
            "tenant_id", "name", "version", name="uq_runbooks_tenant_id_name_version"
        ),
    )
    op.create_index("ix_runbooks_tenant_id", "runbooks", ["tenant_id"])

    op.create_table(
        "gitops_repositories",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("url", sa.String(1000), nullable=False),
        sa.Column("branch", sa.String(200), nullable=False),
        sa.Column("path", sa.String(500), nullable=False),
        sa.Column("interval_minutes", sa.Integer(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("credential_id", sa.Uuid(), nullable=True),
        sa.Column("last_commit", sa.String(64), nullable=True),
        sa.Column("last_polled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.String(500), nullable=True),
        sa.Column("updated_by", sa.String(320), nullable=False),
        _now("updated_at"),
        *_tenant("gitops_repositories"),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["credentials.id"],
            name="fk_gitops_repositories_credential_id_credentials",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_gitops_repositories"),
        sa.UniqueConstraint("tenant_id", name="uq_gitops_repositories_tenant_id"),
    )
    op.create_index("ix_gitops_repositories_tenant_id", "gitops_repositories", ["tenant_id"])
    op.create_index(
        "ix_gitops_repositories_credential_id", "gitops_repositories", ["credential_id"]
    )

    op.create_table(
        "remediation_allowlists",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("entries_json", _JSON, nullable=False),
        sa.Column("created_by", sa.String(320), nullable=False),
        _now("created_at"),
        *_tenant("remediation_allowlists"),
        sa.PrimaryKeyConstraint("id", name="pk_remediation_allowlists"),
        sa.UniqueConstraint(
            "tenant_id", "version", name="uq_remediation_allowlists_tenant_id_version"
        ),
    )
    op.create_index("ix_remediation_allowlists_tenant_id", "remediation_allowlists", ["tenant_id"])

    op.create_table(
        "remediations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("item_id", sa.Uuid(), nullable=False),
        sa.Column("error_code", sa.String(64), nullable=True),
        sa.Column("error_class", sa.String(64), nullable=False),
        sa.Column("classified_by", sa.String(16), nullable=False),
        sa.Column("action", sa.String(64), nullable=False),
        sa.Column("allowlist_version", sa.Integer(), nullable=False),
        sa.Column(
            "status",
            _enum("remediation_status", "executed", "held", "failed", "succeeded", "rejected"),
            nullable=False,
        ),
        sa.Column("attempts", sa.Integer(), nullable=False),
        _now("created_at"),
        _now("updated_at"),
        sa.Column("decided_by", sa.String(320), nullable=True),
        *_tenant("remediations"),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["migration_jobs.id"],
            name="fk_remediations_job_id_migration_jobs",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["migration_items.id"],
            name="fk_remediations_item_id_migration_items",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_remediations"),
    )
    op.create_index("ix_remediations_tenant_id", "remediations", ["tenant_id"])
    op.create_index("ix_remediations_job_id", "remediations", ["job_id"])
    op.create_index("ix_remediations_item_id", "remediations", ["item_id"])

    with op.batch_alter_table("migration_plans") as batch:
        batch.create_foreign_key(
            "fk_migration_plans_runbook_id_runbooks",
            "runbooks",
            ["runbook_id"],
            ["id"],
            ondelete="SET NULL",
        )
        batch.create_index("ix_migration_plans_runbook_id", ["runbook_id"])


def downgrade() -> None:
    with op.batch_alter_table("migration_plans") as batch:
        batch.drop_index("ix_migration_plans_runbook_id")
        batch.drop_constraint("fk_migration_plans_runbook_id_runbooks", type_="foreignkey")
    op.drop_table("remediations")
    op.drop_table("remediation_allowlists")
    op.drop_table("gitops_repositories")
    op.drop_table("runbooks")
