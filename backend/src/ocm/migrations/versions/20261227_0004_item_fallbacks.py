"""Migration_Item fallbacks: FeatureFallback actions recorded for the item report (Req 3.3).

Revision ID: 0004
Revises: 0003
Create Date: 2026-12-27 13:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")


def upgrade() -> None:
    with op.batch_alter_table("migration_items") as batch:
        batch.add_column(sa.Column("fallbacks_json", JSON_TYPE, nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("migration_items") as batch:
        batch.drop_column("fallbacks_json")
