"""Delta passes, Batch rollback, schedules, and concurrency events (Req 7-10).

Revision ID: 0008
Revises: 0007
Create Date: 2026-12-29 12:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0008"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_JOB_COLUMNS = ("delta_high_water_at", "pass_cursor", "pass_started_at")


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=32)


def _created_at(name: str = "created_at") -> sa.Column[object]:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


def _tenant_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["tenant_id"], ["tenants.id"], name=f"fk_{table}_tenant_id_tenants", ondelete="RESTRICT"
    )


def _job_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["job_id"],
        ["migration_jobs.id"],
        name=f"fk_{table}_job_id_migration_jobs",
        ondelete="CASCADE",
    )


def upgrade() -> None:
    with op.batch_alter_table("migration_jobs") as batch:
        batch.add_column(
            sa.Column("delta_high_water_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch.add_column(sa.Column("pass_cursor", sa.Text(), nullable=True))
        batch.add_column(sa.Column("pass_started_at", sa.DateTime(timezone=True), nullable=True))
    with op.batch_alter_table("write_records") as batch:
        batch.add_column(sa.Column("reversed_at", sa.DateTime(timezone=True), nullable=True))

    op.create_table(
        "schedules",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("kind", _enum("schedule_kind", "at", "cron", "window"), nullable=False),
        sa.Column("action", _enum("schedule_action", "run", "delta"), nullable=False),
        sa.Column("expr", sa.String(200), nullable=False),
        sa.Column("tz", sa.String(64), nullable=False),
        sa.Column("window_start", sa.String(5), nullable=True),
        sa.Column("window_end", sa.String(5), nullable=True),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("next_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("window_ends_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_outcome", sa.String(64), nullable=True),
        sa.Column("created_by", sa.String(320), nullable=False),
        _created_at(),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        _tenant_fk("schedules"),
        _job_fk("schedules"),
        sa.PrimaryKeyConstraint("id", name="pk_schedules"),
    )
    op.create_index("ix_schedules_tenant_id", "schedules", ["tenant_id"])
    op.create_index("ix_schedules_job_id", "schedules", ["job_id"])
    op.create_index("ix_schedules_enabled_next_run_at", "schedules", ["enabled", "next_run_at"])

    op.create_table(
        "concurrency_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("connector_account", sa.String(64), nullable=False),
        sa.Column("old", sa.Integer(), nullable=False),
        sa.Column("new", sa.Integer(), nullable=False),
        sa.Column("trigger", sa.String(32), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        _tenant_fk("concurrency_events"),
        _job_fk("concurrency_events"),
        sa.PrimaryKeyConstraint("id", name="pk_concurrency_events"),
    )
    op.create_index("ix_concurrency_events_tenant_id", "concurrency_events", ["tenant_id"])
    op.create_index("ix_concurrency_events_job_id_ts", "concurrency_events", ["job_id", "ts"])

    op.create_table(
        "rollback_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=False),
        sa.Column(
            "status",
            _enum("rollback_status", "requested", "running", "completed", "failed"),
            nullable=False,
        ),
        sa.Column("requested_by", sa.String(320), nullable=False),
        _created_at("requested_at"),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("reversible", sa.Integer(), nullable=False),
        sa.Column("irreversible", sa.Integer(), nullable=False),
        sa.Column("reversed", sa.Integer(), nullable=False),
        sa.Column("failed", sa.Integer(), nullable=False),
        sa.Column("items_json", _JSON, nullable=False),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        _tenant_fk("rollback_runs"),
        _job_fk("rollback_runs"),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["batches.id"],
            name="fk_rollback_runs_batch_id_batches",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_rollback_runs"),
    )
    op.create_index("ix_rollback_runs_tenant_id", "rollback_runs", ["tenant_id"])
    op.create_index("ix_rollback_runs_batch_id", "rollback_runs", ["batch_id"])


def downgrade() -> None:
    op.drop_table("rollback_runs")
    op.drop_table("concurrency_events")
    op.drop_table("schedules")
    with op.batch_alter_table("write_records") as batch:
        batch.drop_column("reversed_at")
    with op.batch_alter_table("migration_jobs") as batch:
        for column in reversed(_JOB_COLUMNS):
            batch.drop_column(column)
