"""Schema tests for the Phase 1 models and the initial Alembic migration (task 2.1).

PostgreSQL is the production database. These tests run the migration on SQLite (portable
variants of the same types) and render the PostgreSQL DDL offline, so they need no server.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from io import StringIO
from pathlib import Path

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from sqlalchemy import Engine, create_engine, event, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError
from sqlalchemy.orm import Session

from ocm.config import get_settings
from ocm.db import (
    DEFAULT_TENANT_ID,
    DEFAULT_TENANT_SLUG,
    Base,
    ConnectorInstance,
    JobKind,
    JobStatus,
    MigrationItem,
    MigrationJob,
    Tenant,
)
from ocm.db.automation import (
    Remediation,
    RemediationStatus,
    Runbook,
)
from ocm.db.messaging import ChatMessageIndex, MailMessageIndex
from ocm.db.plans import MigrationPlan, PlanApproval, PlanOrigin
from ocm.db.saas import License, OffboardingPlan, SaaSApp, SaaSAppSource, SaaSProvider

BACKEND_ROOT = Path(__file__).resolve().parent.parent

TENANT_OWNED_TABLES = {
    "users",
    "api_tokens",
    "connector_instances",
    "credentials",
    "migration_jobs",
    "batches",
    "migration_items",
    "write_records",
    "audit_log",
    "directory_entries",
    "user_mappings",
    "permission_results",
    "schedules",
    "concurrency_events",
    "rollback_runs",
    "reports",
    "validation_runs",
    "validation_results",
    "cost_estimates",
    "residency_policies",
    "mail_message_index",
    "chat_message_index",
    "saas_apps",
    "saas_licenses",
    "offboarding_plans",
    "migration_plans",
    "plan_approvals",
    "metadata_allowlists",
    "llm_providers",
    "runbooks",
    "gitops_repositories",
    "remediation_allowlists",
    "remediations",
}
# Platform-wide tables with no tenant_id (plugins are loaded by every worker).
PLATFORM_TABLES = {"plugins"}


def _alembic_config(url: str, monkeypatch: pytest.MonkeyPatch) -> Config:
    monkeypatch.setenv("OCM_DATABASE_URL", url)
    get_settings.cache_clear()
    return Config(str(BACKEND_ROOT / "alembic.ini"))


@pytest.fixture
def migrated_engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Engine]:
    url = f"sqlite:///{(tmp_path / 'ocm.db').as_posix()}"
    command.upgrade(_alembic_config(url, monkeypatch), "head")
    engine = create_engine(url)
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    yield engine
    engine.dispose()
    get_settings.cache_clear()


def _create_job(session: Session) -> MigrationJob:
    conns = [
        ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=name, type="fake")
        for name in ("src", "dst")
    ]
    session.add_all(conns)
    session.flush()
    job = MigrationJob(
        tenant_id=DEFAULT_TENANT_ID,
        kind=JobKind.STORAGE,
        source_conn=conns[0].id,
        dest_conn=conns[1].id,
    )
    session.add(job)
    session.flush()
    return job


def test_migration_matches_models(migrated_engine: Engine) -> None:
    with migrated_engine.connect() as conn:
        diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
    assert diff == []


def test_item_transfer_columns_migration_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite:///{(tmp_path / 'round_trip.db').as_posix()}"
    cfg = _alembic_config(url, monkeypatch)
    added = {"source_parent_id", "source_meta_json", "dest_id"}

    def columns() -> set[str]:
        engine = create_engine(url)
        try:
            with engine.connect() as conn:
                rows = conn.exec_driver_sql("PRAGMA table_info(migration_items)").all()
        finally:
            engine.dispose()
        return {row[1] for row in rows}

    command.upgrade(cfg, "head")
    assert added <= columns()
    command.downgrade(cfg, "0001")
    assert not added & columns()
    command.upgrade(cfg, "head")
    assert added <= columns()
    get_settings.cache_clear()


def test_delta_rollback_schedule_migration_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite:///{(tmp_path / 'round_trip_0008.db').as_posix()}"
    cfg = _alembic_config(url, monkeypatch)
    new_tables = {"schedules", "concurrency_events", "rollback_runs"}
    job_columns = {"delta_high_water_at", "pass_cursor", "pass_started_at"}

    def state() -> tuple[set[str], set[str], set[str]]:
        engine = create_engine(url)
        try:
            with engine.connect() as conn:
                tables = {
                    r[0]
                    for r in conn.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                jobs = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(migration_jobs)")}
                writes = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(write_records)")}
        finally:
            engine.dispose()
        return tables, jobs, writes

    command.upgrade(cfg, "head")
    tables, jobs, writes = state()
    assert new_tables <= tables and job_columns <= jobs and "reversed_at" in writes
    command.downgrade(cfg, "0007")
    tables, jobs, writes = state()
    assert not new_tables & tables and not job_columns & jobs and "reversed_at" not in writes
    assert "permission_results" in tables
    command.upgrade(cfg, "head")
    assert new_tables <= state()[0]
    get_settings.cache_clear()


def test_migration_seeds_default_tenant(migrated_engine: Engine) -> None:
    with Session(migrated_engine) as session:
        tenants = session.scalars(select(Tenant)).all()
    assert [(t.id, t.slug) for t in tenants] == [(DEFAULT_TENANT_ID, DEFAULT_TENANT_SLUG)]


def test_tenant_owned_tables_have_indexed_non_null_tenant_fk() -> None:
    tables = {t.name: t for t in Base.metadata.sorted_tables}
    assert set(tables) == TENANT_OWNED_TABLES | PLATFORM_TABLES | {"tenants"}
    for name in PLATFORM_TABLES:
        assert "tenant_id" not in tables[name].c, name
    for name in TENANT_OWNED_TABLES:
        column = tables[name].c.tenant_id
        assert not column.nullable, name
        assert column.index, name
        assert {fk.target_fullname for fk in column.foreign_keys} == {"tenants.id"}, name


def test_migration_item_unique_on_job_and_source_id(migrated_engine: Engine) -> None:
    with Session(migrated_engine) as session:
        job = _create_job(session)
        row = {
            "tenant_id": DEFAULT_TENANT_ID,
            "job_id": job.id,
            "source_id": "file-1",
            "source_path": "/a",
            "type": "file",
        }
        session.add(MigrationItem(**row))
        session.flush()
        session.add(MigrationItem(**row))
        with pytest.raises(IntegrityError):
            session.flush()


def test_tenant_fk_rejects_unknown_tenant(migrated_engine: Engine) -> None:
    with Session(migrated_engine) as session:
        session.add(ConnectorInstance(tenant_id=uuid.uuid4(), name="x", type="fake"))
        with pytest.raises(IntegrityError):
            session.flush()


def test_saas_migration_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"sqlite:///{(tmp_path / 'round_trip_0011.db').as_posix()}"
    cfg = _alembic_config(url, monkeypatch)
    new_tables = {"saas_apps", "saas_licenses", "offboarding_plans"}

    def tables() -> set[str]:
        engine = create_engine(url)
        try:
            with engine.connect() as conn:
                return {
                    r[0]
                    for r in conn.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
        finally:
            engine.dispose()

    command.upgrade(cfg, "head")
    assert new_tables <= tables()
    engine = create_engine(url)
    try:
        with Session(engine) as session:
            job = _create_job(session)
            conn_id = job.source_conn
            session.add_all(
                [
                    SaaSApp(
                        tenant_id=DEFAULT_TENANT_ID,
                        connector_id=conn_id,
                        provider=SaaSProvider.MICROSOFT,
                        app_id="a1",
                        name="App",
                        source=SaaSAppSource.SSO,
                    ),
                    License(
                        tenant_id=DEFAULT_TENANT_ID,
                        connector_id=conn_id,
                        provider=SaaSProvider.MICROSOFT,
                        sku="E3",
                        user="u@example.com",
                    ),
                    OffboardingPlan(
                        tenant_id=DEFAULT_TENANT_ID,
                        connector_id=conn_id,
                        provider=SaaSProvider.MICROSOFT,
                        user="u@example.com",
                        transfer_job_id=job.id,
                        created_by="admin@example.com",
                    ),
                ]
            )
            session.commit()
            session.add(
                License(
                    tenant_id=DEFAULT_TENANT_ID,
                    connector_id=conn_id,
                    provider=SaaSProvider.MICROSOFT,
                    sku="E3",
                    user="u@example.com",
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
            session.rollback()
            with pytest.raises(IntegrityError):
                session.execute(text("UPDATE saas_licenses SET provider = 'dropbox'"))
    finally:
        engine.dispose()
    command.downgrade(cfg, "0010")
    remaining = tables()
    assert not new_tables & remaining and "mail_message_index" in remaining
    command.upgrade(cfg, "head")
    assert new_tables <= tables()
    get_settings.cache_clear()


def test_plans_ai_migration_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"sqlite:///{(tmp_path / 'round_trip_0012.db').as_posix()}"
    cfg = _alembic_config(url, monkeypatch)
    new_tables = {"migration_plans", "plan_approvals", "metadata_allowlists", "llm_providers"}

    def state() -> tuple[set[str], set[str]]:
        engine = create_engine(url)
        try:
            with engine.connect() as conn:
                tables = {
                    r[0]
                    for r in conn.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                fks = {
                    f"{table}->{r[2]}"
                    for table in ("migration_jobs", "cost_estimates")
                    for r in conn.exec_driver_sql(f"PRAGMA foreign_key_list({table})")
                }
        finally:
            engine.dispose()
        return tables, fks

    plan_fks = {"migration_jobs->migration_plans", "cost_estimates->migration_plans"}
    command.upgrade(cfg, "head")
    tables, fks = state()
    assert new_tables <= tables and plan_fks <= fks
    engine = create_engine(url)
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    try:
        with Session(engine) as session:
            plan = MigrationPlan(
                tenant_id=DEFAULT_TENANT_ID,
                lineage_id=uuid.uuid4(),
                name="p",
                origin=PlanOrigin.MANUAL,
                plan_hash="0" * 64,
                created_by="admin@example.com",
            )
            session.add(plan)
            session.flush()
            session.add(
                PlanApproval(
                    tenant_id=DEFAULT_TENANT_ID,
                    plan_id=plan.id,
                    plan_version=1,
                    plan_hash="0" * 64,
                    approved_by="admin@example.com",
                )
            )
            job = _create_job(session)
            job.plan_id = plan.id
            session.commit()
            job_id = job.id
            # The rebuilt migration_jobs table keeps its CHECK constraints.
            with pytest.raises(IntegrityError):
                session.execute(text("UPDATE migration_jobs SET kind = 'bogus'"))
            session.rollback()
            with pytest.raises(IntegrityError):
                session.execute(
                    text("UPDATE migration_jobs SET plan_id = :p"), {"p": uuid.uuid4().hex}
                )
            session.rollback()
            session.delete(plan)
            session.commit()
            refreshed = session.get(MigrationJob, job_id)
            assert refreshed is not None and refreshed.plan_id is None
            assert session.scalars(select(PlanApproval)).all() == []
    finally:
        engine.dispose()
    command.downgrade(cfg, "0011")
    tables, fks = state()
    assert not new_tables & tables and not plan_fks & fks and "saas_apps" in tables
    command.upgrade(cfg, "head")
    assert new_tables <= state()[0]
    get_settings.cache_clear()


def test_offline_postgresql_ddl(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = _alembic_config("postgresql+psycopg://ocm@localhost/ocm", monkeypatch)
    buffer = StringIO()
    cfg.output_buffer = buffer
    command.upgrade(cfg, "head", sql=True)
    get_settings.cache_clear()
    ddl = buffer.getvalue()
    assert "CREATE TABLE migration_items" in ddl
    assert "CONSTRAINT uq_migration_items_job_id_source_id UNIQUE (job_id, source_id)" in ddl
    assert "details_json JSONB NOT NULL" in ddl
    assert "applied_permission_ids TEXT[] NOT NULL" in ddl
    assert "id BIGSERIAL NOT NULL" in ddl
    assert f"'{DEFAULT_TENANT_ID}'" in ddl


def test_phase6_migration_round_trip(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    url = f"sqlite:///{(tmp_path / 'round_trip_0009.db').as_posix()}"
    cfg = _alembic_config(url, monkeypatch)
    new_tables = {
        "reports",
        "validation_runs",
        "validation_results",
        "cost_estimates",
        "residency_policies",
    }

    def state() -> tuple[set[str], set[str], set[str]]:
        engine = create_engine(url)
        try:
            with engine.connect() as conn:
                tables = {
                    r[0]
                    for r in conn.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                jobs = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(migration_jobs)")}
                items = {r[1] for r in conn.exec_driver_sql("PRAGMA table_info(migration_items)")}
        finally:
            engine.dispose()
        return tables, jobs, items

    def insert_blocked_job() -> None:
        engine = create_engine(url)
        try:
            with Session(engine) as session:
                job = _create_job(session)
                job.status = JobStatus.BLOCKED_RESIDENCY
                session.commit()
        finally:
            engine.dispose()

    command.upgrade(cfg, "head")
    tables, jobs, items = state()
    assert new_tables <= tables
    assert {"region", "started_at", "finished_at"} <= jobs and "validation_attempts" in items
    insert_blocked_job()  # the widened CHECK accepts the new status
    command.downgrade(cfg, "0008")
    tables, jobs, items = state()
    assert not new_tables & tables and "region" not in jobs
    assert "validation_attempts" not in items and "rollback_runs" in tables
    engine = create_engine(url)
    try:
        with engine.connect() as conn:
            statuses = {r[0] for r in conn.exec_driver_sql("SELECT status FROM migration_jobs")}
            assert statuses == {"pending"}
            with pytest.raises(IntegrityError):
                conn.exec_driver_sql("UPDATE migration_jobs SET status = 'blocked_residency'")
    finally:
        engine.dispose()
    command.upgrade(cfg, "head")
    assert new_tables <= state()[0]
    get_settings.cache_clear()


def test_mail_chat_index_migration_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite:///{(tmp_path / 'round_trip_0010.db').as_posix()}"
    cfg = _alembic_config(url, monkeypatch)
    new_tables = {"mail_message_index", "chat_message_index"}

    def tables() -> set[str]:
        engine = create_engine(url)
        try:
            with engine.connect() as conn:
                return {
                    r[0]
                    for r in conn.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
        finally:
            engine.dispose()

    command.upgrade(cfg, "head")
    assert new_tables <= tables()
    engine = create_engine(url)
    try:
        with Session(engine) as session:
            job = _create_job(session)
            session.add_all(
                [
                    MailMessageIndex(
                        tenant_id=DEFAULT_TENANT_ID, job_id=job.id, mailbox="m", message_key="k"
                    ),
                    ChatMessageIndex(
                        tenant_id=DEFAULT_TENANT_ID,
                        job_id=job.id,
                        source_id="s",
                        dest_id="d",
                        dest_path="/p",
                    ),
                ]
            )
            session.commit()
            session.add(
                MailMessageIndex(
                    tenant_id=DEFAULT_TENANT_ID, job_id=job.id, mailbox="m", message_key="k"
                )
            )
            with pytest.raises(IntegrityError):
                session.commit()
    finally:
        engine.dispose()
    command.downgrade(cfg, "0009")
    remaining = tables()
    assert not new_tables & remaining and "residency_policies" in remaining
    command.upgrade(cfg, "head")
    assert new_tables <= tables()
    get_settings.cache_clear()


def test_offline_postgresql_ddl_makes_audit_log_append_only(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = _alembic_config("postgresql+psycopg://ocm@localhost/ocm", monkeypatch)
    buffer = StringIO()
    cfg.output_buffer = buffer
    command.upgrade(cfg, "head", sql=True)
    command.downgrade(cfg, "head:0008", sql=True)
    get_settings.cache_clear()
    ddl = buffer.getvalue()
    assert "BEFORE UPDATE OR DELETE ON audit_log" in ddl
    assert "BEFORE TRUNCATE ON audit_log" in ddl
    assert "REVOKE UPDATE, DELETE, TRUNCATE ON audit_log FROM PUBLIC" in ddl
    assert "GRANT SELECT, INSERT ON audit_log TO CURRENT_USER" in ddl
    assert "'blocked_residency'" in ddl
    assert "DROP TRIGGER IF EXISTS audit_log_append_only ON audit_log" in ddl


# ----- PostgreSQL (optional) --------------------------------------------------------------
# Set OCM_TEST_POSTGRES_URL to a throwaway database, e.g.
# postgresql+psycopg://ocm:ocm@localhost:5432/ocm_test. The test migrates it to head and
# back, so never point it at a database with data.

POSTGRES_URL = os.environ.get("OCM_TEST_POSTGRES_URL")


@pytest.fixture
def postgres_url(monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    if not POSTGRES_URL:
        pytest.skip("OCM_TEST_POSTGRES_URL is not set")
    engine = create_engine(POSTGRES_URL)
    try:
        with engine.connect():
            pass
    except OperationalError:
        pytest.skip("PostgreSQL at OCM_TEST_POSTGRES_URL is not reachable")
    finally:
        engine.dispose()
    yield POSTGRES_URL
    get_settings.cache_clear()


def test_postgres_rejects_audit_update_delete_and_truncate(
    postgres_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from ocm.audit import AuditLog

    cfg = _alembic_config(postgres_url, monkeypatch)
    command.upgrade(cfg, "head")
    engine = create_engine(postgres_url)
    try:
        with Session(engine) as session:
            AuditLog(session).record("test.append_only", "pytest", probe=True)
            session.commit()
        for statement in (
            "UPDATE audit_log SET actor = 'tampered'",
            "DELETE FROM audit_log",
            "TRUNCATE audit_log",
        ):
            with engine.connect() as conn, pytest.raises(DBAPIError) as caught:
                conn.execute(text(statement))
            assert "append-only" in str(caught.value) or "permission denied" in str(caught.value)
        with engine.connect() as conn:
            count = conn.execute(text("SELECT count(*) FROM audit_log")).scalar_one()
            assert count >= 1
    finally:
        engine.dispose()
    command.downgrade(cfg, "0008")
    command.upgrade(cfg, "head")


def test_runbooks_self_healing_migration_round_trip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    url = f"sqlite:///{(tmp_path / 'round_trip_0013.db').as_posix()}"
    cfg = _alembic_config(url, monkeypatch)
    new_tables = {"runbooks", "gitops_repositories", "remediation_allowlists", "remediations"}

    def state() -> tuple[set[str], set[str]]:
        engine = create_engine(url)
        try:
            with engine.connect() as conn:
                tables = {
                    r[0]
                    for r in conn.exec_driver_sql(
                        "SELECT name FROM sqlite_master WHERE type='table'"
                    )
                }
                fks = {
                    f"migration_plans->{r[2]}"
                    for r in conn.exec_driver_sql("PRAGMA foreign_key_list(migration_plans)")
                }
        finally:
            engine.dispose()
        return tables, fks

    command.upgrade(cfg, "head")
    tables, fks = state()
    assert new_tables <= tables and "migration_plans->runbooks" in fks
    engine = create_engine(url)
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    try:
        with Session(engine) as session:
            runbook = Runbook(
                tenant_id=DEFAULT_TENANT_ID,
                name="box-to-sharepoint",
                version=1,
                yaml_text="apiVersion: ocm/v1\n",
                schema_version="ocm/v1",
                created_by="admin@example.com",
            )
            session.add(runbook)
            session.flush()
            plan = MigrationPlan(
                tenant_id=DEFAULT_TENANT_ID,
                lineage_id=uuid.uuid4(),
                name="p",
                origin=PlanOrigin.RUNBOOK,
                plan_hash="0" * 64,
                created_by="admin@example.com",
                runbook_id=runbook.id,
            )
            session.add(plan)
            job = _create_job(session)
            item = MigrationItem(
                tenant_id=DEFAULT_TENANT_ID,
                job_id=job.id,
                source_id="s",
                source_path="/s",
                type="file",
            )
            session.add(item)
            session.flush()
            session.add(
                Remediation(
                    tenant_id=DEFAULT_TENANT_ID,
                    job_id=job.id,
                    item_id=item.id,
                    error_class="throttled",
                    classified_by="rules",
                    action="requeue_with_backoff",
                    allowlist_version=0,
                    status=RemediationStatus.EXECUTED,
                    attempts=1,
                )
            )
            session.commit()
            plan_id = plan.id
            with pytest.raises(IntegrityError):
                session.execute(text("UPDATE remediations SET status = 'bogus'"))
            session.rollback()
            session.delete(runbook)
            session.commit()
            refreshed = session.get(MigrationPlan, plan_id)
            assert refreshed is not None and refreshed.runbook_id is None
            session.delete(item)
            session.commit()
            assert session.scalars(select(Remediation)).all() == []
    finally:
        engine.dispose()
    command.downgrade(cfg, "0012")
    tables, fks = state()
    assert not new_tables & tables and "migration_plans->runbooks" not in fks
    assert "migration_plans" in tables
    command.upgrade(cfg, "head")
    assert new_tables <= state()[0]
    get_settings.cache_clear()
