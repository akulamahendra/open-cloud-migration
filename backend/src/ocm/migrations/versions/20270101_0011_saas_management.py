"""SaaS applications, licenses and offboarding plans (Req 17).

Revision ID: 0011
Revises: 0010
Create Date: 2027-01-01 09:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_PROVIDERS = ("google", "microsoft")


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


def _connector(table: str) -> list[Any]:
    return [
        sa.Column("connector_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["connector_id"],
            ["connector_instances.id"],
            name=f"fk_{table}_connector_id_connector_instances",
            ondelete="CASCADE",
        ),
    ]


def _now(name: str) -> sa.Column[Any]:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def upgrade() -> None:
    op.create_table(
        "saas_apps",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("provider", _enum("saas_provider", *_PROVIDERS), nullable=False),
        sa.Column("app_id", sa.String(255), nullable=False),
        sa.Column("name", sa.String(500), nullable=False),
        sa.Column("source", _enum("saas_app_source", "oauth_grant", "sso"), nullable=False),
        sa.Column("users", sa.Integer(), nullable=False),
        sa.Column("scopes_json", _JSON, nullable=False),
        _now("synced_at"),
        *_connector("saas_apps"),
        *_tenant("saas_apps"),
        sa.PrimaryKeyConstraint("id", name="pk_saas_apps"),
        sa.UniqueConstraint(
            "connector_id", "app_id", "source", name="uq_saas_apps_connector_id_app_id_source"
        ),
    )
    op.create_index("ix_saas_apps_tenant_id", "saas_apps", ["tenant_id"])
    op.create_index("ix_saas_apps_connector_id", "saas_apps", ["connector_id"])

    op.create_table(
        "saas_licenses",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("provider", _enum("saas_provider", *_PROVIDERS), nullable=False),
        sa.Column("sku", sa.String(255), nullable=False),
        sa.Column("sku_name", sa.String(255), nullable=True),
        sa.Column("product_id", sa.String(255), nullable=True),
        sa.Column("user", sa.String(320), nullable=False),
        sa.Column("last_sign_in", sa.DateTime(timezone=True), nullable=True),
        sa.Column("inactive", sa.Boolean(), nullable=False),
        sa.Column("unit_price", sa.Numeric(12, 2), nullable=True),
        _now("synced_at"),
        *_connector("saas_licenses"),
        *_tenant("saas_licenses"),
        sa.PrimaryKeyConstraint("id", name="pk_saas_licenses"),
        sa.UniqueConstraint(
            "connector_id", "sku", "user", name="uq_saas_licenses_connector_id_sku_user"
        ),
    )
    op.create_index("ix_saas_licenses_tenant_id", "saas_licenses", ["tenant_id"])
    op.create_index("ix_saas_licenses_connector_id", "saas_licenses", ["connector_id"])

    op.create_table(
        "offboarding_plans",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("provider", _enum("saas_provider", *_PROVIDERS), nullable=False),
        sa.Column("user", sa.String(320), nullable=False),
        sa.Column(
            "status",
            _enum("offboarding_status", "planned", "running", "completed", "failed"),
            nullable=False,
        ),
        sa.Column("steps_json", _JSON, nullable=False),
        sa.Column("transfer_job_id", sa.Uuid(), nullable=True),
        sa.Column("created_by", sa.String(320), nullable=False),
        _now("created_at"),
        sa.Column("confirmed_by", sa.String(320), nullable=True),
        sa.Column("confirmed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        *_connector("offboarding_plans"),
        *_tenant("offboarding_plans"),
        sa.ForeignKeyConstraint(
            ["transfer_job_id"],
            ["migration_jobs.id"],
            name="fk_offboarding_plans_transfer_job_id_migration_jobs",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_offboarding_plans"),
    )
    op.create_index("ix_offboarding_plans_tenant_id", "offboarding_plans", ["tenant_id"])
    op.create_index("ix_offboarding_plans_connector_id", "offboarding_plans", ["connector_id"])
    op.create_index(
        "ix_offboarding_plans_transfer_job_id", "offboarding_plans", ["transfer_job_id"]
    )


def downgrade() -> None:
    op.drop_table("offboarding_plans")
    op.drop_table("saas_licenses")
    op.drop_table("saas_apps")
