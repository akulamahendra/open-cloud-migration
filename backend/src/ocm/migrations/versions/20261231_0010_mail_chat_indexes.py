"""Mailbox Message-ID index and chat message index (Req 15.6, 16.2).

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-31 09:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

KEY = 1024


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


def _job(table: str) -> list[Any]:
    return [
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.ForeignKeyConstraint(
            ["job_id"],
            ["migration_jobs.id"],
            name=f"fk_{table}_job_id_migration_jobs",
            ondelete="CASCADE",
        ),
    ]


def _created_at() -> sa.Column[Any]:
    return sa.Column(
        "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
    )


def upgrade() -> None:
    op.create_table(
        "mail_message_index",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("mailbox", sa.String(320), nullable=False),
        sa.Column("message_key", sa.String(KEY), nullable=False),
        sa.Column("dest_id", sa.String(KEY), nullable=True),
        _created_at(),
        *_job("mail_message_index"),
        *_tenant("mail_message_index"),
        sa.PrimaryKeyConstraint("id", name="pk_mail_message_index"),
        sa.UniqueConstraint(
            "job_id", "mailbox", "message_key", name="uq_mail_message_index_job_id_mailbox_key"
        ),
    )
    op.create_index("ix_mail_message_index_tenant_id", "mail_message_index", ["tenant_id"])
    op.create_index("ix_mail_message_index_job_id", "mail_message_index", ["job_id"])

    op.create_table(
        "chat_message_index",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("source_id", sa.String(KEY), nullable=False),
        sa.Column("dest_id", sa.String(KEY), nullable=False),
        sa.Column("dest_path", sa.String(2048), nullable=False),
        _created_at(),
        *_job("chat_message_index"),
        *_tenant("chat_message_index"),
        sa.PrimaryKeyConstraint("id", name="pk_chat_message_index"),
        sa.UniqueConstraint("job_id", "source_id", name="uq_chat_message_index_job_id_source_id"),
    )
    op.create_index("ix_chat_message_index_tenant_id", "chat_message_index", ["tenant_id"])
    op.create_index("ix_chat_message_index_job_id", "chat_message_index", ["job_id"])


def downgrade() -> None:
    op.drop_table("chat_message_index")
    op.drop_table("mail_message_index")
