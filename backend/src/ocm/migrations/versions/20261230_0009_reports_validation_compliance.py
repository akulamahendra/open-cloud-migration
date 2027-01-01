"""Reports, validation, cost estimates, residency, and append-only Audit_Log (Req 11-14, 25).

On PostgreSQL this revision also enforces the Audit_Log append-only rule in the database
(Req 12.5): a trigger raises on UPDATE, DELETE, and TRUNCATE of ``audit_log``, and the
UPDATE, DELETE, and TRUNCATE privileges are revoked from PUBLIC, from the migrating role
(the app role in the default deployment), and from ``ocm_app`` when that role exists, so
the app role keeps SELECT and INSERT only. ``pg_restore --clean`` still works: it drops and
recreates the table, which neither the trigger nor the grant blocks.

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-30 12:00:00+00:00
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_JSON = sa.JSON().with_variant(postgresql.JSONB(), "postgresql")
_TEXT_ARRAY = sa.JSON().with_variant(postgresql.ARRAY(sa.Text()), "postgresql")
_JOB_STATUSES = ("pending", "enumerating", "running", "paused", "completed", "failed", "cancelled")
_NEW_JOB_STATUS = "blocked_residency"
_JOB_STATUS_CK = "ck_migration_jobs_job_status"
_REPORT_STATUSES = ("requested", "running", "completed", "failed")
_JOB_COLUMNS = ("region", "started_at", "finished_at")

# Frozen copy of the database-level append-only enforcement (Req 12.5).
APPEND_ONLY_FUNCTION = "ocm_audit_log_append_only"
_AUDIT_UPGRADE = """
CREATE OR REPLACE FUNCTION ocm_audit_log_append_only() RETURNS trigger
LANGUAGE plpgsql AS $$
BEGIN
    RAISE EXCEPTION 'audit_log is append-only: % rejected', TG_OP
        USING ERRCODE = 'insufficient_privilege';
END
$$;
CREATE TRIGGER audit_log_append_only
    BEFORE UPDATE OR DELETE ON audit_log
    FOR EACH ROW EXECUTE FUNCTION ocm_audit_log_append_only();
CREATE TRIGGER audit_log_no_truncate
    BEFORE TRUNCATE ON audit_log
    FOR EACH STATEMENT EXECUTE FUNCTION ocm_audit_log_append_only();
REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM PUBLIC;
REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM CURRENT_USER;
GRANT SELECT, INSERT ON audit_log TO CURRENT_USER;
DO $$
BEGIN
    IF EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'ocm_app') THEN
        REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM ocm_app;
        GRANT SELECT, INSERT ON audit_log TO ocm_app;
        GRANT USAGE ON SEQUENCE audit_log_id_seq TO ocm_app;
    END IF;
END
$$;
"""
_AUDIT_DOWNGRADE = """
DROP TRIGGER IF EXISTS audit_log_no_truncate ON audit_log;
DROP TRIGGER IF EXISTS audit_log_append_only ON audit_log;
DROP FUNCTION IF EXISTS ocm_audit_log_append_only();
GRANT UPDATE, DELETE, TRUNCATE ON audit_log TO CURRENT_USER;
"""


def _enum(name: str, *values: str) -> sa.Enum:
    return sa.Enum(*values, name=name, native_enum=False, create_constraint=True, length=32)


def _created_at(name: str = "created_at") -> sa.Column[object]:
    return sa.Column(name, sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False)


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


def _job_fk(table: str) -> sa.ForeignKeyConstraint:
    return sa.ForeignKeyConstraint(
        ["job_id"],
        ["migration_jobs.id"],
        name=f"fk_{table}_job_id_migration_jobs",
        ondelete="CASCADE",
    )


def _dialect() -> str:
    return op.get_context().dialect.name


def _set_job_statuses(statuses: Sequence[str]) -> None:
    if _dialect() == "postgresql":
        allowed = ", ".join(f"'{s}'" for s in statuses)
        op.drop_constraint(op.f(_JOB_STATUS_CK), "migration_jobs", type_="check")
        op.create_check_constraint(
            op.f(_JOB_STATUS_CK), "migration_jobs", sa.text(f"status IN ({allowed})")
        )
        return
    current = _JOB_STATUSES if _NEW_JOB_STATUS in statuses else (*_JOB_STATUSES, _NEW_JOB_STATUS)
    with op.batch_alter_table("migration_jobs") as batch:
        batch.alter_column(
            "status",
            existing_type=_enum("job_status", *current),
            type_=_enum("job_status", *statuses),
            existing_nullable=False,
        )


def upgrade() -> None:
    _set_job_statuses((*_JOB_STATUSES, _NEW_JOB_STATUS))
    with op.batch_alter_table("migration_jobs") as batch:
        batch.add_column(sa.Column("region", sa.String(64), nullable=True))
        batch.add_column(sa.Column("started_at", sa.DateTime(timezone=True), nullable=True))
        batch.add_column(sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True))
    with op.batch_alter_table("migration_items") as batch:
        batch.add_column(
            sa.Column(
                "validation_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False
            )
        )

    op.create_table(
        "reports",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column(
            "kind",
            _enum(
                "report_kind",
                "assessment",
                "job",
                "item",
                "validation",
                "permission",
                "rollback",
                "usage",
            ),
            nullable=False,
        ),
        sa.Column("status", _enum("report_status", *_REPORT_STATUSES), nullable=False),
        sa.Column("data_json", _JSON, nullable=True),
        sa.Column("file_uri", sa.Text(), nullable=True),
        sa.Column("digest", sa.String(64), nullable=True),
        sa.Column("requested_by", sa.String(320), nullable=False),
        sa.Column("error", sa.String(64), nullable=True),
        _created_at(),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        *_tenant("reports"),
        _job_fk("reports"),
        sa.PrimaryKeyConstraint("id", name="pk_reports"),
    )
    op.create_index("ix_reports_tenant_id", "reports", ["tenant_id"])
    op.create_index("ix_reports_job_id_kind", "reports", ["job_id", "kind"])

    op.create_table(
        "validation_runs",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("batch_id", sa.Uuid(), nullable=True),
        sa.Column("status", _enum("validation_status", *_REPORT_STATUSES), nullable=False),
        sa.Column("requested_by", sa.String(320), nullable=False),
        sa.Column("matched", sa.Integer(), nullable=False),
        sa.Column("mismatched", sa.Integer(), nullable=False),
        sa.Column("missing", sa.Integer(), nullable=False),
        sa.Column("requeued", sa.Integer(), nullable=False),
        sa.Column("summary_json", _JSON, nullable=False),
        sa.Column("error", sa.String(64), nullable=True),
        _created_at(),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        *_tenant("validation_runs"),
        _job_fk("validation_runs"),
        sa.ForeignKeyConstraint(
            ["batch_id"],
            ["batches.id"],
            name="fk_validation_runs_batch_id_batches",
            ondelete="SET NULL",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_validation_runs"),
    )
    op.create_index("ix_validation_runs_tenant_id", "validation_runs", ["tenant_id"])
    op.create_index("ix_validation_runs_job_id", "validation_runs", ["job_id"])
    op.create_index("ix_validation_runs_batch_id", "validation_runs", ["batch_id"])

    op.create_table(
        "validation_results",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("run_id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("item_id", sa.Uuid(), nullable=False),
        sa.Column(
            "outcome",
            _enum("validation_outcome", "matched", "mismatched", "missing"),
            nullable=False,
        ),
        sa.Column("reason", sa.String(200), nullable=True),
        sa.Column("details_json", _JSON, nullable=True),
        sa.Column("requeued", sa.Boolean(), nullable=False),
        _created_at(),
        *_tenant("validation_results"),
        _job_fk("validation_results"),
        sa.ForeignKeyConstraint(
            ["run_id"],
            ["validation_runs.id"],
            name="fk_validation_results_run_id_validation_runs",
            ondelete="CASCADE",
        ),
        sa.ForeignKeyConstraint(
            ["item_id"],
            ["migration_items.id"],
            name="fk_validation_results_item_id_migration_items",
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name="pk_validation_results"),
    )
    op.create_index("ix_validation_results_tenant_id", "validation_results", ["tenant_id"])
    op.create_index("ix_validation_results_job_id", "validation_results", ["job_id"])
    op.create_index("ix_validation_results_item_id", "validation_results", ["item_id"])
    op.create_index(
        "ix_validation_results_run_id_outcome", "validation_results", ["run_id", "outcome"]
    )

    op.create_table(
        "cost_estimates",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("job_id", sa.Uuid(), nullable=False),
        sa.Column("plan_id", sa.Uuid(), nullable=True),
        sa.Column("inputs_json", _JSON, nullable=False),
        sa.Column("duration_s", sa.Float(), nullable=False),
        sa.Column("compute_hours", sa.Float(), nullable=False),
        sa.Column("egress_bytes", sa.BigInteger(), nullable=False),
        sa.Column("currency", sa.String(3), nullable=True),
        sa.Column("compute_price", sa.Float(), nullable=True),
        sa.Column("egress_price", sa.Float(), nullable=True),
        sa.Column("cost", sa.Float(), nullable=True),
        sa.Column("actual_duration_s", sa.Float(), nullable=True),
        sa.Column("actual_compute_hours", sa.Float(), nullable=True),
        sa.Column("actual_egress_bytes", sa.BigInteger(), nullable=True),
        sa.Column("actual_cost", sa.Float(), nullable=True),
        sa.Column("actual_recorded_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_by", sa.String(320), nullable=False),
        _created_at(),
        *_tenant("cost_estimates"),
        _job_fk("cost_estimates"),
        sa.PrimaryKeyConstraint("id", name="pk_cost_estimates"),
    )
    op.create_index("ix_cost_estimates_tenant_id", "cost_estimates", ["tenant_id"])
    op.create_index("ix_cost_estimates_job_id", "cost_estimates", ["job_id"])
    op.create_index("ix_cost_estimates_plan_id", "cost_estimates", ["plan_id"])

    op.create_table(
        "residency_policies",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("allowed_regions", _TEXT_ARRAY, nullable=False),
        sa.Column("updated_by", sa.String(320), nullable=False),
        _created_at("updated_at"),
        *_tenant("residency_policies"),
        sa.PrimaryKeyConstraint("id", name="pk_residency_policies"),
        sa.UniqueConstraint("tenant_id", name="uq_residency_policies_tenant_id"),
    )
    op.create_index("ix_residency_policies_tenant_id", "residency_policies", ["tenant_id"])

    if _dialect() == "postgresql":
        op.execute(_AUDIT_UPGRADE)


def downgrade() -> None:
    if _dialect() == "postgresql":
        op.execute(_AUDIT_DOWNGRADE)
    op.drop_table("residency_policies")
    op.drop_table("cost_estimates")
    op.drop_table("validation_results")
    op.drop_table("validation_runs")
    op.drop_table("reports")
    with op.batch_alter_table("migration_items") as batch:
        batch.drop_column("validation_attempts")
    with op.batch_alter_table("migration_jobs") as batch:
        for column in reversed(_JOB_COLUMNS):
            batch.drop_column(column)
    # Jobs blocked by residency go back to pending, the closest pre-0009 state.
    op.execute(
        sa.text("UPDATE migration_jobs SET status = 'pending' WHERE status = :blocked").bindparams(
            blocked=_NEW_JOB_STATUS
        )
    )
    _set_job_statuses(_JOB_STATUSES)
