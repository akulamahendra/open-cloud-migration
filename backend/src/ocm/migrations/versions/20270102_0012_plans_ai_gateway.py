"""Migration_Plans, Plan_Approvals, Metadata_Allowlists and LLM_Provider settings (Req 18-21).

Also adds the foreign keys from ``migration_jobs.plan_id`` and ``cost_estimates.plan_id``
to ``migration_plans`` that earlier revisions left out (on SQLite through a batch rebuild).

Revision ID: 0012
Revises: 0011
Create Date: 2027-01-02 09:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0012"
down_revision: str | None = "0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_PLAN_FK_TABLES = ("migration_jobs", "cost_estimates")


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
        "migration_plans",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("lineage_id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("name", sa.String(200), nullable=False),
        sa.Column(
            "origin",
            _enum("plan_origin", "wizard", "ai", "runbook", "gitops", "chat", "manual"),
            nullable=False,
        ),
        sa.Column("source_ref", sa.String(500), nullable=True),
        sa.Column("actions_json", _JSON, nullable=False),
        sa.Column("plan_hash", sa.String(64), nullable=False),
        sa.Column(
            "status",
            _enum("plan_status", "draft", "pending_approval", "approved", "applied", "superseded"),
            nullable=False,
        ),
        sa.Column("runbook_id", sa.Uuid(), nullable=True),
        sa.Column("git_commit", sa.String(64), nullable=True),
        sa.Column("estimate_json", _JSON, nullable=True),
        sa.Column("summary_json", _JSON, nullable=False),
        sa.Column("created_by", sa.String(320), nullable=False),
        _now("created_at"),
        sa.Column("applied_by", sa.String(320), nullable=True),
        sa.Column("applied_at", sa.DateTime(timezone=True), nullable=True),
        *_tenant("migration_plans"),
        sa.PrimaryKeyConstraint("id", name="pk_migration_plans"),
        sa.UniqueConstraint("lineage_id", "version", name="uq_migration_plans_lineage_id_version"),
    )
    op.create_index("ix_migration_plans_tenant_id", "migration_plans", ["tenant_id"])
    op.create_index("ix_migration_plans_lineage_id", "migration_plans", ["lineage_id"])

    op.create_table(
        "plan_approvals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=False),
        sa.Column("plan_version", sa.Integer(), nullable=False),
        sa.Column("plan_hash", sa.String(64), nullable=False),
        sa.Column("approved_by", sa.String(320), nullable=False),
        _now("approved_at"),
        *_tenant("plan_approvals"),
        sa.ForeignKeyConstraint(
            ["plan_id"],
            ["migration_plans.id"],
            name="fk_plan_approvals_plan_id_migration_plans",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_plan_approvals"),
    )
    op.create_index("ix_plan_approvals_tenant_id", "plan_approvals", ["tenant_id"])
    op.create_index("ix_plan_approvals_plan_id", "plan_approvals", ["plan_id"])

    op.create_table(
        "metadata_allowlists",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("fields_json", _JSON, nullable=False),
        sa.Column("max_len", sa.Integer(), nullable=False),
        sa.Column("created_by", sa.String(320), nullable=False),
        _now("created_at"),
        *_tenant("metadata_allowlists"),
        sa.PrimaryKeyConstraint("id", name="pk_metadata_allowlists"),
        sa.UniqueConstraint(
            "tenant_id", "version", name="uq_metadata_allowlists_tenant_id_version"
        ),
    )
    op.create_index("ix_metadata_allowlists_tenant_id", "metadata_allowlists", ["tenant_id"])

    op.create_table(
        "llm_providers",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column(
            "provider", _enum("llm_provider", "ollama", "openai", "anthropic"), nullable=False
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("model", sa.String(200), nullable=True),
        sa.Column("base_url", sa.String(500), nullable=True),
        sa.Column("region", sa.String(64), nullable=True),
        sa.Column("credential_id", sa.Uuid(), nullable=True),
        sa.Column("confirmed_fields_json", _JSON, nullable=False),
        sa.Column("updated_by", sa.String(320), nullable=False),
        _now("updated_at"),
        *_tenant("llm_providers"),
        sa.ForeignKeyConstraint(
            ["credential_id"],
            ["credentials.id"],
            name="fk_llm_providers_credential_id_credentials",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_llm_providers"),
        sa.UniqueConstraint("tenant_id", "provider", name="uq_llm_providers_tenant_id_provider"),
    )
    op.create_index("ix_llm_providers_tenant_id", "llm_providers", ["tenant_id"])
    op.create_index("ix_llm_providers_credential_id", "llm_providers", ["credential_id"])

    for table in _PLAN_FK_TABLES:
        with op.batch_alter_table(table) as batch:
            batch.create_foreign_key(
                f"fk_{table}_plan_id_migration_plans",
                "migration_plans",
                ["plan_id"],
                ["id"],
                ondelete="SET NULL",
            )


def downgrade() -> None:
    for table in _PLAN_FK_TABLES:
        with op.batch_alter_table(table) as batch:
            batch.drop_constraint(f"fk_{table}_plan_id_migration_plans", type_="foreignkey")
    op.drop_table("llm_providers")
    op.drop_table("metadata_allowlists")
    op.drop_table("plan_approvals")
    op.drop_table("migration_plans")
