"""Plugins table: Connector plugins installed by the PluginInstaller (Req 4.2-4.6).

Platform-wide (no tenant_id): plugins are installed into the shared plugins volume and
loaded by every worker.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-27 04:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    op.create_table(
        "plugins",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.String(100), nullable=False),
        sa.Column("version", sa.String(64), nullable=False),
        sa.Column("author", sa.String(200), nullable=False),
        sa.Column("license", sa.String(200), nullable=False),
        sa.Column("interface_version", sa.String(32), nullable=False),
        sa.Column("platform_compat", sa.String(200), nullable=False),
        sa.Column("kind", sa.String(16), nullable=False),
        sa.Column("connector_type", sa.String(100), nullable=False),
        sa.Column("entry_point", sa.String(200), nullable=False),
        sa.Column("capabilities", JSON_TYPE, nullable=False),
        sa.Column("operations", JSON_TYPE, nullable=False),
        sa.Column("signature_method", sa.String(16), nullable=False),
        sa.Column("signature_status", sa.String(16), nullable=False),
        sa.Column("package_filename", sa.String(255), nullable=False),
        sa.Column("package_sha256", sa.String(64), nullable=False),
        sa.Column("install_path", sa.String(300), nullable=False),
        sa.Column("installed_by", sa.String(320), nullable=False),
        sa.Column(
            "installed_at",
            sa.DateTime(timezone=True),
            server_default=sa.func.now(),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_plugins"),
        sa.UniqueConstraint("name", name="uq_plugins_name"),
        sa.UniqueConstraint("connector_type", name="uq_plugins_connector_type"),
    )


def downgrade() -> None:
    op.drop_table("plugins")
