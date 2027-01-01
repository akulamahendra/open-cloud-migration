import uuid

import pytest
import sqlalchemy as sa
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy.orm import Session

from ocm.db.base import Base
from ocm.db.models import ConnectorInstance, JobKind, JobStatus, MigrationJob, Tenant
from ocm.engine import database
from ocm.engine.relational import TypeMapper, checksum, snapshot


@given(st.lists(st.tuples(st.integers(), st.text()), min_size=1, max_size=50))
def test_checksums(rows: list[tuple[int, str]]) -> None:
    assert checksum(rows) == checksum(reversed(rows))
    assert checksum(rows) != checksum([*rows, rows[0]])
    assert checksum(rows) != checksum([*rows[:-1], (rows[-1][0] + 1, rows[-1][1])])


@given(st.sampled_from([sa.Integer(), sa.Text(), sa.Date(), sa.Numeric(), sa.JSON()]))
def test_portable_types(kind: sa.types.TypeEngine[object]) -> None:
    if isinstance(kind, sa.JSON):
        with pytest.raises(ValueError):
            TypeMapper.map_type(kind)
    else:
        assert isinstance(TypeMapper.map_type(kind), type(kind))


def test_snapshot_and_collision() -> None:
    with sa.create_engine("sqlite://").begin() as src, sa.create_engine("sqlite://").begin() as dst:
        src.exec_driver_sql("create table events (a integer, b integer, v text, primary key(a,b))")
        src.exec_driver_sql("insert into events values (1,1,'x'),(1,2,'y'),(2,1,NULL),(2,3,'z')")
        assert snapshot(src, dst, ["events"], size=2) == {"events": 4}
        with pytest.raises(ValueError, match="already exists"):
            snapshot(src, dst, ["events"])
        assert dst.exec_driver_sql("select v from events order by a,b").scalars().all() == [
            "x",
            "y",
            None,
            "z",
        ]


def test_worker(monkeypatch: pytest.MonkeyPatch) -> None:
    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(engine)
    src = sa.create_engine("sqlite://")
    dst = sa.create_engine("sqlite+pysqlite://")
    with src.begin() as c:
        c.exec_driver_sql("create table users (id integer primary key, name text)")
        c.exec_driver_sql("insert into users values (1, 'sample')")
    monkeypatch.setattr(
        database, "_endpoint", lambda session, job, cid, role: src if role == "source" else dst
    )
    with Session(engine) as session:
        tenant = Tenant(id=uuid.uuid4(), name="A", slug="a")
        connectors = [
            ConnectorInstance(id=uuid.uuid4(), tenant_id=tenant.id, name=n, type="postgresql")
            for n in ("a", "b")
        ]
        job = MigrationJob(
            tenant_id=tenant.id,
            kind=JobKind.DATABASE,
            status=JobStatus.ENUMERATING,
            scope_json={"tables": ["users"]},
            source_conn=connectors[0].id,
            dest_conn=connectors[1].id,
        )
        session.add_all([tenant, *connectors, job])
        session.commit()
        assert database.run_snapshot(session, job.id) == {"tables": 1, "rows": 1}
        assert job.status == JobStatus.COMPLETED
        assert database.run_snapshot(session, job.id) == {}
