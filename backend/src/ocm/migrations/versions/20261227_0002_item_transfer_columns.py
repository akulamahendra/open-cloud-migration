"""Migration_Item columns for transfer_item: parent mapping, source metadata, dest id.

Revision ID: 0002
Revises: 0001
Create Date: 2026-12-27 00:30:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

JSON_TYPE = sa.JSON().with_variant(postgresql.JSONB(astext_type=sa.Text()), "postgresql")

_COLUMNS = ("source_parent_id", "source_meta_json", "dest_id")


def upgrade() -> None:
    with op.batch_alter_table("migration_items") as batch:
        batch.add_column(sa.Column("source_parent_id", sa.String(1024), nullable=True))
        batch.add_column(sa.Column("source_meta_json", JSON_TYPE, nullable=True))
        batch.add_column(sa.Column("dest_id", sa.String(1024), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("migration_items") as batch:
        for column in reversed(_COLUMNS):
            batch.drop_column(column)
