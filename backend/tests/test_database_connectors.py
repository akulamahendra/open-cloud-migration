# SQLAlchemy's dialect constructors are untyped.
# mypy: disable-error-code="no-untyped-call"
"""Database_Connectors integration tests (task 37.4, Req 29.1, 29.2, 29.4-29.7).

Relational engines run against SQLite, which needs no server; DDL for PostgreSQL, MySQL and
SQL Server is compiled against each dialect so every engine pair of the TypeMapper is
covered. MongoDB runs on mongomock. Live servers are in test_production_pg.py and
test_live_mongo.py (skipped unless provisioned).
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import mongomock
import pytest
import sqlalchemy as sa
from sqlalchemy.dialects import mssql, mysql, postgresql, sqlite
from sqlalchemy.orm import Session

from ocm.auth.rbac import Role
from ocm.db.base import Base
from ocm.db.models import ConnectorInstance, JobKind, JobStatus, MigrationJob, Tenant
from ocm.engine import database
from ocm.engine.capture import checkpoint, replay
from ocm.engine.mongo import apply_event, assess_collections, copy_collections
from ocm.engine.relational import TypeMapper, UnmappableTypeError, checksum, snapshot
from ocm.engine.schema_model import assess_schema, introspect
from tests.api_harness import API, build_env, create_connector

PORTABLE = [
    sa.Integer(),
    sa.BigInteger(),
    sa.SmallInteger(),
    sa.Boolean(),
    sa.String(40),
    sa.Text(),
    sa.Date(),
    sa.DateTime(),
    sa.Time(),
    sa.Numeric(12, 2),
    sa.Float(),
    sa.LargeBinary(),
    sa.Uuid(),
]
MSSQL: sa.Dialect = mssql.dialect()
DIALECTS = [postgresql.dialect(), mysql.dialect(), MSSQL, sqlite.dialect()]


def _engine() -> sa.Engine:
    return sa.create_engine("sqlite://")


def _seed(conn: sa.Connection) -> None:
    conn.exec_driver_sql("CREATE TABLE customers (id INTEGER PRIMARY KEY, email TEXT UNIQUE)")
    conn.exec_driver_sql(
        "CREATE TABLE orders (id INTEGER PRIMARY KEY, customer_id INTEGER NOT NULL "
        "REFERENCES customers(id), total NUMERIC(10,2), meta JSON)"
    )
    conn.exec_driver_sql("CREATE INDEX ix_orders_customer ON orders (customer_id)")
    conn.exec_driver_sql("CREATE VIEW big_orders AS SELECT * FROM orders WHERE total > 100")
    conn.exec_driver_sql("INSERT INTO customers VALUES (1,'a@example.com'),(2,'b@example.com')")
    conn.exec_driver_sql(
        "INSERT INTO orders VALUES (1,1,10.50,'{\"b\":1,\"a\":[1,2]}'),(2,2,200,NULL),(3,1,5,'[]')"
    )


# ----- SchemaModel and TypeMapper (29.1, 29.2) -------------------------------------------


def test_introspect_reads_tables_columns_indexes_constraints_views() -> None:
    with _engine().begin() as conn:
        _seed(conn)
        model = introspect(conn, count_rows=True)
    assert model.engine == "sqlite"
    assert [t.name for t in model.tables] == ["customers", "orders"]
    orders = model.tables[1]
    assert orders.rows == 3
    assert [c.name for c in orders.columns] == ["id", "customer_id", "total", "meta"]
    assert orders.columns[0].primary_key and not orders.columns[1].nullable
    assert [i.name for i in orders.indexes] == ["ix_orders_customer"]
    kinds = {c.kind for c in orders.constraints}
    assert {"primary_key", "foreign_key"} <= kinds
    fk = next(c for c in orders.constraints if c.kind == "foreign_key")
    assert fk.columns == ["customer_id"] and fk.references == ["customers.id"]
    assert model.views == ["big_orders"]
    assert model.sequences == []
    dumped = json.dumps(model.to_json())
    assert "a@example.com" not in dumped  # metadata only, never row values


@pytest.mark.parametrize("dialect", DIALECTS, ids=lambda d: d.name)
@pytest.mark.parametrize("kind", PORTABLE, ids=lambda k: type(k).__name__)
def test_type_mapping_compiles_for_every_destination_engine(
    dialect: sa.Dialect, kind: sa.types.TypeEngine[Any]
) -> None:
    table = sa.Table(
        "t",
        sa.MetaData(),
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("v", TypeMapper.map_type(kind)),
    )
    assert "CREATE TABLE" in str(sa.schema.CreateTable(table).compile(dialect=dialect))


@pytest.mark.parametrize(
    "kind",
    [postgresql.JSONB(), postgresql.ARRAY(sa.Integer), sa.JSON(), sa.Enum("red", "green")],
    ids=lambda k: type(k).__name__,
)
def test_fallbacks_need_opt_in_and_compile_everywhere(kind: sa.types.TypeEngine[Any]) -> None:
    with pytest.raises(UnmappableTypeError):
        TypeMapper.resolve(kind)
    plan = TypeMapper.resolve(kind, allow_fallbacks=True)
    assert plan.fallback and plan.convert is not None
    for dialect in DIALECTS:
        sa.schema.CreateTable(sa.Table("t", sa.MetaData(), sa.Column("v", plan.type))).compile(
            dialect=dialect
        )


def test_type_without_fallback_is_rejected() -> None:
    with pytest.raises(UnmappableTypeError):
        TypeMapper.resolve(sa.Interval(), allow_fallbacks=True)


# ----- Assessment_Report (29.4, 29.7) ----------------------------------------------------


def test_assessment_lists_fallbacks_views_scope_and_conflicts() -> None:
    with _engine().begin() as src, _engine().begin() as dst:
        _seed(src)
        dst.exec_driver_sql("CREATE TABLE customers (id INTEGER PRIMARY KEY)")
        report = assess_schema(src, dst, ["orders", "customers", "missing"])
    unsupported = {(e["path"], e["feature"]): e for e in report["unsupported"]}
    meta = unsupported[("orders.meta", "type:JSON")]
    assert meta["fallback"].startswith("UnicodeText") and meta["reason"] == (
        "fallback_requires_opt_in"
    )
    assert unsupported[("big_orders", "view")]["reason"] == "not_copied"
    assert report["total_items"] == 5
    assert report["counts_by_type"] == {"table": 2, "view": 1}
    risks = {(r["kind"], r["path"]): r for r in report["risks"]}
    conflict = risks[("destination_object_exists", "customers")]
    assert conflict["planned_action"] == "database_overwrite" and not conflict["approved"]
    assert ("unknown_source_table", "missing") in risks
    json.dumps(report)  # stored as Report.data_json

    with _engine().begin() as src, _engine().begin() as dst:
        _seed(src)
        only_orders = assess_schema(src, dst, ["orders"])
    assert any(e["feature"] == "foreign_key_outside_scope" for e in only_orders["unsupported"])


# ----- copy, checksums, fallbacks, overwrite (29.2, 29.5, 29.7) --------------------------


def test_snapshot_copies_schema_and_rows_with_accepted_fallback() -> None:
    with _engine().begin() as src, _engine().begin() as dst:
        _seed(src)
        with pytest.raises(UnmappableTypeError):
            snapshot(src, dst, ["customers", "orders"])
        counts = snapshot(src, dst, ["orders", "customers"], size=2, allow_fallbacks=True)
        assert counts == {"customers": 2, "orders": 3}
        target = sa.inspect(dst)
        assert [i["name"] for i in target.get_indexes("orders")] == ["ix_orders_customer"]
        assert target.get_foreign_keys("orders")[0]["referred_table"] == "customers"
        meta = dst.exec_driver_sql("SELECT meta FROM orders ORDER BY id").scalars().all()
        assert meta == ['{"a":[1,2],"b":1}', None, "[]"]
        rows = dst.exec_driver_sql("SELECT id, email FROM customers").all()
        source_rows = src.exec_driver_sql("SELECT id, email FROM customers").all()
        assert checksum(rows) == checksum(source_rows)


def test_destination_with_matching_names_needs_approved_overwrite() -> None:
    with _engine().begin() as src, _engine().begin() as dst:
        _seed(src)
        dst.exec_driver_sql("CREATE TABLE customers (id INTEGER PRIMARY KEY, old TEXT)")
        dst.exec_driver_sql("INSERT INTO customers VALUES (9, 'stale')")
        with pytest.raises(ValueError, match="already exists"):
            snapshot(src, dst, ["customers"])
        assert dst.exec_driver_sql("SELECT count(*) FROM customers").scalar() == 1
        assert snapshot(src, dst, ["customers"], overwrite={"customers"}) == {"customers": 2}
        assert dst.exec_driver_sql("SELECT id FROM customers ORDER BY id").scalars().all() == [
            1,
            2,
        ]
        assert "old" not in {c["name"] for c in sa.inspect(dst).get_columns("customers")}


# ----- CDC delta passes (29.6) -----------------------------------------------------------


def test_journal_delta_pass_replays_changes_until_cutover() -> None:
    with _engine().begin() as src, _engine().begin() as dst:
        src.exec_driver_sql("CREATE TABLE items (id INTEGER PRIMARY KEY, name TEXT)")
        src.exec_driver_sql(
            "CREATE TABLE ocm_changes (event_id INTEGER PRIMARY KEY, table_name TEXT, "
            "key_json TEXT)"
        )
        src.exec_driver_sql("INSERT INTO items VALUES (1,'a'),(2,'b')")
        mark = checkpoint(src, ["items"])
        assert snapshot(src, dst, ["items"]) == {"items": 2}

        def change(event: int, sql: str, key: int) -> None:
            src.exec_driver_sql(sql)
            src.execute(
                sa.text("INSERT INTO ocm_changes VALUES (:e, 'items', :k)"),
                {"e": event, "k": json.dumps({"id": key})},
            )

        change(1, "UPDATE items SET name='a2' WHERE id=1", 1)
        change(2, "DELETE FROM items WHERE id=2", 2)
        change(3, "INSERT INTO items VALUES (3,'c')", 3)
        with pytest.raises(ValueError, match="mirror"):
            replay(src, dst, ["items"], mark, False)
        mark, applied = replay(src, dst, ["items"], mark, True)
        assert applied == 3
        assert dst.exec_driver_sql("SELECT * FROM items ORDER BY id").all() == [
            (1, "a2"),
            (3, "c"),
        ]
        assert replay(src, dst, ["items"], mark, True)[1] == 0


# ----- MongoDB (29.1, 29.5-29.7) ---------------------------------------------------------


def test_mongo_copy_assess_overwrite_and_change_events() -> None:
    client: Any = mongomock.MongoClient()
    src, dst = client["src"], client["dst"]
    src.docs.insert_many([{"_id": n, "n": n} for n in range(50)])
    src.docs.create_index("n", name="n_1")
    dst.docs.insert_one({"_id": "stale"})
    report = assess_collections(src, dst, ["docs", "nope"])
    assert report["documents"] == 50
    assert {(r["kind"], r["path"]) for r in report["risks"]} == {
        ("destination_object_exists", "docs"),
        ("unknown_source_table", "nope"),
    }
    with pytest.raises(ValueError, match="empty destination"):
        copy_collections(src, dst, ["docs"])
    assert copy_collections(src, dst, ["docs"], frozenset({"docs"})) == 50
    assert dst.docs.count_documents({}) == 50 and dst.docs.find_one({"_id": "stale"}) is None
    assert "n_1" in dst.docs.index_information()
    event = {
        "operationType": "update",
        "ns": {"coll": "docs"},
        "documentKey": {"_id": 1},
        "fullDocument": {"_id": 1, "n": 99},
    }
    assert apply_event(dst, event, ["docs"], mirror_deletes=False) == 1
    assert dst.docs.find_one({"_id": 1}) == {"_id": 1, "n": 99}
    delete = {"operationType": "delete", "ns": {"coll": "docs"}, "documentKey": {"_id": 2}}
    with pytest.raises(ValueError, match="mirror"):
        apply_event(dst, delete, ["docs"], mirror_deletes=False)
    assert apply_event(dst, delete, ["docs"], mirror_deletes=True) == 1
    assert dst.docs.count_documents({}) == 49


# ----- cross-engine value and type normalization -----------------------------------------


def test_checksum_is_engine_independent() -> None:
    from datetime import UTC, datetime, time, timedelta
    from decimal import Decimal

    pg = [(True, time(1, 2, 3, 4), Decimal("1.50"), datetime(2026, 1, 1, tzinfo=UTC))]
    my = [
        (
            1,
            timedelta(hours=1, minutes=2, seconds=3, microseconds=4),
            Decimal("1.5000000000"),
            datetime(2026, 1, 1, tzinfo=UTC),
        )
    ]
    assert checksum(pg) == checksum(my)
    assert checksum([(Decimal("1.5"),)]) != checksum([(Decimal("1.6"),)])


def test_unbounded_types_are_bounded_for_mysql_and_sqlserver() -> None:
    aware = TypeMapper.map_type(postgresql.TIMESTAMP(timezone=True))
    with sa.create_engine("sqlite://").connect() as conn:
        # snapshot() swaps a tz-aware column for a naive one on MySQL; it must keep fsp=6.
        naive = TypeMapper.map_type(sa.DateTime())
        assert "DATETIME(6)" in str(naive.compile(dialect=mysql.dialect()))
        assert isinstance(aware, sa.DateTime) and aware.timezone and conn is not None
    cols = [
        sa.Column("id", sa.Integer, primary_key=True),
        sa.Column("s", TypeMapper.map_type(postgresql.VARCHAR())),
        sa.Column("n", TypeMapper.map_type(postgresql.NUMERIC())),
        sa.Column("f", TypeMapper.map_type(postgresql.REAL())),
        sa.Column("t", TypeMapper.map_type(postgresql.TIMESTAMP(timezone=True))),
    ]
    table = sa.Table("t", sa.MetaData(), *cols)
    my = str(sa.schema.CreateTable(table).compile(dialect=mysql.dialect()))
    assert (
        "TEXT" in my and "NUMERIC(38, 10)" in my and "DOUBLE" in my and "DATETIME(fsp=6)" not in my
    )
    assert "DATETIME(6)" in my
    ms = str(sa.schema.CreateTable(table).compile(dialect=MSSQL))
    assert "NUMERIC(38, 10)" in ms and "DATETIMEOFFSET" in ms


def test_identity_and_default_columns_copy_values_and_are_reported() -> None:
    with _engine().begin() as src, _engine().begin() as dst:
        src.exec_driver_sql(
            "CREATE TABLE t (id INTEGER PRIMARY KEY, status TEXT DEFAULT 'new', n INTEGER)"
        )
        src.exec_driver_sql("INSERT INTO t VALUES (1, 'old', 5), (2, 'new', NULL)")
        report = assess_schema(src, dst, ["t"])
        assert {(e["path"], e["feature"]) for e in report["unsupported"]} == {
            ("t.status", "server_default")
        }
        assert snapshot(src, dst, ["t"]) == {"t": 2}
        assert dst.exec_driver_sql("SELECT status FROM t ORDER BY id").scalars().all() == [
            "old",
            "new",
        ]


# ----- worker, assessment task and API (29.4, 29.7) --------------------------------------


def _database_job(session: Session, options: dict[str, Any]) -> MigrationJob:
    tenant = Tenant(id=uuid.uuid4(), name="A", slug=uuid.uuid4().hex)
    connectors = [
        ConnectorInstance(id=uuid.uuid4(), tenant_id=tenant.id, name=n, type="postgresql")
        for n in ("a", "b")
    ]
    job = MigrationJob(
        tenant_id=tenant.id,
        kind=JobKind.DATABASE,
        status=JobStatus.ENUMERATING,
        scope_json={"tables": ["customers"]},
        options_json=options,
        source_conn=connectors[0].id,
        dest_conn=connectors[1].id,
    )
    session.add_all([tenant, *connectors, job])
    session.commit()
    return job


def test_worker_applies_plan_approved_overwrite_and_assessment(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = sa.create_engine("sqlite://")
    Base.metadata.create_all(engine)
    src, dst = _engine(), sa.create_engine("sqlite+pysqlite://")
    with src.begin() as c:
        _seed(c)
    with dst.begin() as c:
        c.exec_driver_sql("CREATE TABLE customers (id INTEGER PRIMARY KEY)")
    monkeypatch.setattr(
        database, "_endpoint", lambda session, job, cid, role: src if role == "source" else dst
    )
    monkeypatch.setattr(sa.Engine, "dispose", lambda self: None)
    with Session(engine) as session:
        refused = _database_job(session, {})
        report = database.assess_database(session, refused)
        assert report["risks"][0]["kind"] == "destination_object_exists"
        with pytest.raises(RuntimeError):
            database.run_snapshot(session, refused.id)
        approved = _database_job(session, {"overwrite_existing_objects": ["customers"]})
        assert database.run_snapshot(session, approved.id) == {"tables": 1, "rows": 2}


def test_jobs_api_rejects_overwrite_option_without_plan(tmp_path: Path) -> None:
    with build_env(tmp_path) as env:
        headers = env.headers(Role.ADMIN)
        src = create_connector(env, headers, "pg-a", type="postgresql")
        dst = create_connector(env, headers, "pg-b", type="postgresql")
        body = {
            "kind": "database",
            "source_conn": src["id"],
            "dest_conn": dst["id"],
            "scope": {"tables": ["customers"]},
            "options": {"overwrite_existing_objects": ["customers"]},
        }
        assert env.client.post(f"{API}/jobs", json=body, headers=headers).status_code == 422
        body["options"] = {"accept_type_fallbacks": True}
        assert env.client.post(f"{API}/jobs", json=body, headers=headers).status_code == 201
