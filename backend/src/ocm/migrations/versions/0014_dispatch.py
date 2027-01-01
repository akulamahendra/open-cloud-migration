"""Durable task delivery intent on the migration job."""

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade() -> None:
    op.add_column("migration_jobs", sa.Column("pending_dispatch", sa.String(80)))
    op.create_index("ix_migration_jobs_pending_dispatch", "migration_jobs", ["pending_dispatch"])


def downgrade() -> None:
    op.drop_index("ix_migration_jobs_pending_dispatch", table_name="migration_jobs")
    op.drop_column("migration_jobs", "pending_dispatch")
