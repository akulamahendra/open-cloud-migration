"""Dispatcher columns: per-job max_retries, item failure count, lease and backoff times.

Revision ID: 0003
Revises: 0002
Create Date: 2026-12-27 02:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0003"
down_revision: str | None = "0002"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_ITEM_COLUMNS = ("failure_count", "claimed_at", "next_attempt_at")
_INDEX = "ix_migration_items_status_claimed_at"


def upgrade() -> None:
    with op.batch_alter_table("migration_jobs") as batch:
        batch.add_column(
            sa.Column("max_retries", sa.Integer(), server_default=sa.text("3"), nullable=False)
        )
    with op.batch_alter_table("migration_items") as batch:
        batch.add_column(
            sa.Column("failure_count", sa.Integer(), server_default=sa.text("0"), nullable=False)
        )
        batch.add_column(sa.Column("claimed_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("next_attempt_at", sa.DateTime(timezone=True), nullable=True))
        batch.create_index(_INDEX, ["status", "claimed_at"])


def downgrade() -> None:
    with op.batch_alter_table("migration_items") as batch:
        batch.drop_index(_INDEX)
        for column in reversed(_ITEM_COLUMNS):
            batch.drop_column(column)
    with op.batch_alter_table("migration_jobs") as batch:
        batch.drop_column("max_retries")
