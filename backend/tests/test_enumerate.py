"""Unit tests for enumeration into migration_items (task 4.1, Req 2.2, 2.13).

Runs on SQLite (``INSERT ... ON CONFLICT DO NOTHING``) with the in-memory fake connectors.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, func, select
from sqlalchemy.dialects import postgresql
from sqlalchemy.orm import Session

from ocm.celery_app import celery_app
from ocm.config import get_settings
from ocm.connectors.fakes import FakeStorage, SimulatedCrash
from ocm.connectors.interface import Scope
from ocm.db import (
    DEFAULT_TENANT_ID,
    DEFAULT_TENANT_NAME,
    DEFAULT_TENANT_SLUG,
    Base,
    ConnectorInstance,
    JobKind,
    JobStatus,
    MigrationItem,
    MigrationJob,
    Tenant,
)
from ocm.db.session import get_engine
from ocm.engine import tasks
from ocm.engine.enumerate import (
    EnumerationResult,
    ItemSource,
    JobNotEnumerableError,
    enumerate_into,
    insert_items,
    scope_from_json,
)


@pytest.fixture
def db_url(tmp_path: Path) -> str:
    return f"sqlite:///{(tmp_path / 'ocm.db').as_posix()}"


@pytest.fixture
def engine(db_url: str) -> Iterator[Engine]:
    engine = create_engine(db_url)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            Tenant(id=DEFAULT_TENANT_ID, name=DEFAULT_TENANT_NAME, slug=DEFAULT_TENANT_SLUG)
        )
        session.commit()
    yield engine
    engine.dispose()


def _create_job(engine: Engine, scope_json: dict[str, object] | None = None) -> uuid.UUID:
    with Session(engine) as session:
        conns = [
            ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=name, type="fake")
            for name in (f"src-{uuid.uuid4()}", f"dst-{uuid.uuid4()}")
        ]
        session.add_all(conns)
        session.flush()
        job = MigrationJob(
            tenant_id=DEFAULT_TENANT_ID,
            kind=JobKind.STORAGE,
            source_conn=conns[0].id,
            dest_conn=conns[1].id,
            scope_json=scope_json or {},
        )
        session.add(job)
        session.commit()
        return job.id


def _tree() -> FakeStorage:
    fake = FakeStorage()
    docs = fake.add_container("Docs", owner="ann@example.com")
    fake.add_item("a.txt", b"hello", docs.source_id, owner="ann@example.com")
    sub = fake.add_container("Sub", docs.source_id)
    fake.add_item("b.bin", b"\x00" * 10, sub.source_id)
    fake.add_item("top.txt", b"top")
    return fake


def _enumerate(
    engine: Engine,
    job_id: uuid.UUID,
    source: ItemSource,
    *,
    batch_size: int = 500,
    commit: bool = False,
) -> EnumerationResult:
    with Session(engine) as session:
        job = session.get(MigrationJob, job_id)
        assert job is not None
        result = asyncio.run(
            enumerate_into(session, job, source, batch_size=batch_size, commit=commit)
        )
        session.commit()
        return result


def _items(engine: Engine, job_id: uuid.UUID) -> list[MigrationItem]:
    with Session(engine) as session:
        return list(
            session.scalars(select(MigrationItem).where(MigrationItem.job_id == job_id)).all()
        )


def _job_status(engine: Engine, job_id: uuid.UUID) -> JobStatus:
    with Session(engine) as session:
        job = session.get(MigrationJob, job_id)
        assert job is not None
        return job.status


def test_creates_one_item_per_file_and_folder(engine: Engine) -> None:
    fake = _tree()
    job_id = _create_job(engine)

    result = _enumerate(engine, job_id, fake)

    snapshot = fake.snapshot()
    assert result == EnumerationResult(seen=len(snapshot), inserted=len(snapshot))
    items = {i.source_path: i for i in _items(engine, job_id)}
    assert set(items) == set(snapshot)
    for path, meta in snapshot.items():
        item = items[path]
        assert item.source_id == meta.source_id
        assert item.type == meta.type.value
        assert item.size == meta.size
        assert item.source_hash == meta.hash
        assert item.owner_source_user == meta.owner
        assert item.tenant_id == DEFAULT_TENANT_ID
        assert item.status == "pending"
        assert item.attempt == 0
    assert _job_status(engine, job_id) is JobStatus.RUNNING


def test_re_enumeration_is_idempotent_and_adds_only_new_nodes(engine: Engine) -> None:
    fake = _tree()
    job_id = _create_job(engine)
    first = _enumerate(engine, job_id, fake, batch_size=2)

    again = _enumerate(engine, job_id, fake, batch_size=2)
    assert again == EnumerationResult(seen=first.seen, inserted=0)

    fake.add_item("new.txt", b"new")
    third = _enumerate(engine, job_id, fake)
    assert third == EnumerationResult(seen=first.seen + 1, inserted=1)
    items = _items(engine, job_id)
    assert len(items) == first.seen + 1
    assert len({i.source_id for i in items}) == len(items)


def test_items_are_scoped_per_job(engine: Engine) -> None:
    fake = _tree()
    job_a, job_b = _create_job(engine), _create_job(engine)
    _enumerate(engine, job_a, fake)
    result = _enumerate(engine, job_b, fake)
    assert result.inserted == result.seen
    assert len(_items(engine, job_b)) == result.seen


def test_crash_mid_stream_keeps_committed_batches_and_resume_completes(engine: Engine) -> None:
    fake = _tree()
    total = len(fake.snapshot())
    job_id = _create_job(engine)
    fake.faults.crash("enumerate", after=3)

    with Session(engine) as session:
        job = session.get(MigrationJob, job_id)
        assert job is not None
        with pytest.raises(SimulatedCrash):
            asyncio.run(enumerate_into(session, job, fake, batch_size=2, commit=True))

    assert len(_items(engine, job_id)) == 2  # one full batch committed before the crash
    assert _job_status(engine, job_id) is JobStatus.ENUMERATING

    result = _enumerate(engine, job_id, fake, batch_size=2, commit=True)
    assert result == EnumerationResult(seen=total, inserted=total - 2)
    assert len(_items(engine, job_id)) == total
    assert _job_status(engine, job_id) is JobStatus.RUNNING


def test_scope_root_ids_limit_enumeration(engine: Engine) -> None:
    fake = _tree()
    docs = fake.find("/Docs")
    assert docs is not None
    job_id = _create_job(engine, {"root_ids": [docs.source_id]})

    _enumerate(engine, job_id, fake)

    assert {i.source_path for i in _items(engine, job_id)} == {
        p for p in fake.snapshot() if p.startswith("/Docs")
    }


@pytest.mark.parametrize(
    "status", [JobStatus.PAUSED, JobStatus.CANCELLED, JobStatus.COMPLETED, JobStatus.FAILED]
)
def test_paused_or_terminal_job_is_not_enumerated(engine: Engine, status: JobStatus) -> None:
    job_id = _create_job(engine)
    with Session(engine) as session:
        job = session.get(MigrationJob, job_id)
        assert job is not None
        job.status = status
        session.commit()
        with pytest.raises(JobNotEnumerableError):
            asyncio.run(enumerate_into(session, job, _tree()))
    assert _items(engine, job_id) == []
    assert _job_status(engine, job_id) is status


def test_insert_items_ignores_duplicates_and_empty(engine: Engine) -> None:
    job_id = _create_job(engine)
    row = {
        "tenant_id": DEFAULT_TENANT_ID,
        "job_id": job_id,
        "source_id": "x",
        "source_path": "/x",
        "type": "file",
    }
    with Session(engine) as session:
        assert insert_items(session, []) == 0
        assert insert_items(session, [row]) == 1
        assert insert_items(session, [row, {**row, "source_id": "y"}]) == 1
        session.commit()
        count = session.scalar(select(func.count()).select_from(MigrationItem))
    assert count == 2


def test_postgresql_statement_uses_on_conflict_do_nothing() -> None:
    stmt = postgresql.insert(MigrationItem).on_conflict_do_nothing(
        index_elements=["job_id", "source_id"]
    )
    sql = str(stmt.compile(dialect=postgresql.dialect()))  # type: ignore[no-untyped-call]
    assert "ON CONFLICT (job_id, source_id) DO NOTHING" in sql


def test_scope_from_json() -> None:
    assert scope_from_json(None) == Scope()
    assert scope_from_json(
        {"root_ids": ["a", "b"], "modified_since": "2026-01-02T03:04:05+00:00"}
    ) == (Scope(root_ids=("a", "b"), modified_since=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)))
    with pytest.raises(ValueError, match="root_ids"):
        scope_from_json({"root_ids": "a"})


def test_batch_size_must_be_positive(engine: Engine) -> None:
    job_id = _create_job(engine)
    with pytest.raises(ValueError, match="batch_size"):
        _enumerate(engine, job_id, _tree(), batch_size=0)


def test_run_enumerate_job_resolves_the_source_connector(engine: Engine) -> None:
    fake = _tree()
    job_id = _create_job(engine)
    resolved: list[uuid.UUID] = []

    async def resolver(session: Session, instance: ConnectorInstance) -> ItemSource:
        resolved.append(instance.id)
        return fake

    result = asyncio.run(tasks.run_enumerate_job(job_id, lambda: Session(engine), resolver))

    with Session(engine) as session:
        job = session.get(MigrationJob, job_id)
        assert job is not None
        assert resolved == [job.source_conn]
    assert result.inserted == len(fake.snapshot())


def test_run_enumerate_job_unknown_job(engine: Engine) -> None:
    async def resolver(session: Session, instance: ConnectorInstance) -> ItemSource:
        raise AssertionError("not called")

    with pytest.raises(tasks.JobNotFoundError):
        asyncio.run(tasks.run_enumerate_job(uuid.uuid4(), lambda: Session(engine), resolver))


def test_enumerate_job_celery_task(
    engine: Engine, db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = _tree()
    job_id = _create_job(engine)

    async def resolver(session: Session, instance: ConnectorInstance) -> ItemSource:
        return fake

    monkeypatch.setenv("OCM_DATABASE_URL", db_url)
    get_settings.cache_clear()
    get_engine.cache_clear()
    tasks.set_connector_resolver(resolver)
    try:
        assert tasks.enumerate_job.name in celery_app.tasks
        out = tasks.enumerate_job(str(job_id))
        again = tasks.enumerate_job(str(job_id))
    finally:
        tasks.set_connector_resolver(None)
        get_engine().dispose()
        get_engine.cache_clear()
        get_settings.cache_clear()

    total = len(fake.snapshot())
    assert out == {"seen": total, "inserted": total}
    assert again == {"seen": total, "inserted": 0}
    assert len(_items(engine, job_id)) == total


def test_enumerate_job_without_resolver_fails() -> None:
    tasks.set_connector_resolver(None)
    with pytest.raises(tasks.ConnectorResolverNotConfiguredError):
        tasks.enumerate_job(str(uuid.uuid4()))
