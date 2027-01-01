"""Session revocation: users.sessions_valid_after (sign-out, password change).

Revision ID: 0015
Revises: 0014
"""

import sqlalchemy as sa
from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"


def upgrade() -> None:
    op.add_column("users", sa.Column("sessions_valid_after", sa.DateTime(timezone=True)))


def downgrade() -> None:
    op.drop_column("users", "sessions_valid_after")
