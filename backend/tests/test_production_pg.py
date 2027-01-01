"""Use a fresh local PostgreSQL cluster. Never touch an operator database."""

import uuid
from pathlib import Path

import pytest
import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from sqlalchemy.orm import Session

from ocm.config import get_settings
from ocm.db.isolation import bind_scope
from ocm.db.models import Tenant
from ocm.engine.capture import checkpoint, replay
from ocm.engine.relational import snapshot


def test_pg_scoping_and_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    pg = pytest.importorskip("pgserver")
    cluster = pg.get_server(tmp_path / "cluster")
    engine = sa.create_engine(cluster.get_uri().replace("postgresql:", "postgresql+psycopg:"))
    try:
        monkeypatch.setenv("OCM_DATABASE_URL", engine.url.render_as_string(hide_password=False))
        monkeypatch.setenv("OCM_MSP_ENABLED", "true")
        get_settings.cache_clear()
        command.upgrade(Config("alembic.ini"), "head")
        a, b = uuid.uuid4(), uuid.uuid4()
        with Session(engine) as session:
            session.add_all([Tenant(id=x, name=str(x), slug=x.hex) for x in (a, b)])
            session.commit()
        with engine.begin() as conn:
            sql = Path("../deploy/compose/tenant-isolation.sql").read_text()
            conn.execute(sa.text(sql.replace("BEGIN;", "").replace("COMMIT;", "")))
        with Session(engine) as session:
            bind_scope(session, a)
            assert session.scalars(sa.select(Tenant.id)).all() == [a]
            session.commit()
            assert session.scalars(sa.select(Tenant.id)).all() == [a]
            with pytest.raises(sa.exc.DBAPIError):
                session.execute(
                    sa.insert(Tenant).values(id=uuid.uuid4(), name="denied", slug="denied")
                )
            session.rollback()
        with engine.begin() as conn:
            conn.exec_driver_sql("CREATE TABLE pg_items (id bigint PRIMARY KEY, description text)")
            conn.exec_driver_sql(
                "INSERT INTO pg_items SELECT i, md5(i::text) FROM generate_series(1,25000) i"
            )
            sql = Path("../deploy/compose/postgres-capture.sql").read_text()
            conn.execute(sa.text(sql.replace("BEGIN;", "").replace("COMMIT;", "")))
            conn.exec_driver_sql(
                "CREATE TRIGGER ocm_capture AFTER INSERT OR UPDATE OR DELETE "
                "ON pg_items FOR EACH ROW EXECUTE FUNCTION public.ocm_capture('id')"
            )
            mark = checkpoint(conn, ["pg_items"])
            with sa.create_engine("sqlite://").begin() as dest:
                assert snapshot(conn, dest, ["pg_items"]) == {"pg_items": 25000}
                conn.exec_driver_sql("UPDATE pg_items SET description='after' WHERE id=1")
                conn.exec_driver_sql("DELETE FROM pg_items WHERE id=2")
                conn.exec_driver_sql("INSERT INTO pg_items VALUES (30000,'new')")
                mark, n = replay(conn, dest, ["pg_items"], mark, True)
                assert n == 3
                assert (
                    dest.exec_driver_sql("SELECT description FROM pg_items WHERE id=1").scalar()
                    == "after"
                )
                assert replay(conn, dest, ["pg_items"], mark, True)[1] == 0
            conn.exec_driver_sql(
                "CREATE TABLE pg_orders (id serial PRIMARY KEY, code varchar NOT NULL UNIQUE, "
                "total numeric CHECK (total >= 0), price numeric(8,2), ratio real, "
                "at timestamptz DEFAULT now(), meta jsonb, tags text[])"
            )
            conn.exec_driver_sql("CREATE INDEX ix_pg_orders_at ON pg_orders (at)")
            conn.exec_driver_sql(
                "INSERT INTO pg_orders (code, total, price, ratio, meta, tags) VALUES "
                "('a', 1.50, 2.25, 0.5, '{\"k\": 1}', '{x,y}'), ('b', 0, NULL, NULL, NULL, NULL)"
            )
            from ocm.engine.schema_model import assess_schema

            with sa.create_engine("sqlite://").begin() as dest:
                report = assess_schema(conn, dest, ["pg_orders"])
                features = {(e["path"], e["feature"]) for e in report["unsupported"]}
                assert ("pg_orders.id", "identity") in features
                assert ("pg_orders.at", "server_default") in features
                assert any(f == "check_constraint" for _, f in features)
                assert snapshot(conn, dest, ["pg_orders"], allow_fallbacks=True) == {"pg_orders": 2}
                assert [i["name"] for i in sa.inspect(dest).get_indexes("pg_orders")] == [
                    "ix_pg_orders_at"
                ]
    finally:
        get_settings.cache_clear()
        engine.dispose()
        import atexit

        cluster.cleanup()
        atexit.unregister(cluster._cleanup)
