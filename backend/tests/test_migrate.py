"""Migration runner: upgrade head under the advisory lock, idempotence, and the CLI (Req 27.5)."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, inspect
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

from ocm import migrate
from ocm.config import get_settings


def _sqlite_url(tmp_path: Path, name: str = "ocm.db") -> str:
    return f"sqlite:///{(tmp_path / name).as_posix()}"


@pytest.fixture
def engine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Engine:
    # migrations/env.py reads settings at import; point them at the same database.
    url = _sqlite_url(tmp_path)
    monkeypatch.setenv("OCM_DATABASE_URL", url)
    get_settings.cache_clear()
    return create_engine(url, poolclass=NullPool)


def test_upgrade_head_migrates_a_fresh_database(engine: Engine) -> None:
    assert not migrate.schema_status(engine).up_to_date

    result = migrate.upgrade_head(engine)

    assert result.before == frozenset()
    assert result.after == migrate.head_revisions()
    assert result.applied
    assert result.locked is False  # SQLite has no advisory locks
    assert migrate.schema_status(engine).up_to_date
    assert "migration_jobs" in inspect(engine).get_table_names()


def test_upgrade_head_is_a_noop_at_head(engine: Engine) -> None:
    migrate.upgrade_head(engine)
    again = migrate.upgrade_head(engine)
    assert not again.applied
    assert again.before == again.after == migrate.head_revisions()


def test_advisory_lock_is_used_only_on_postgresql() -> None:
    pg = create_engine("postgresql+psycopg://ocm@localhost/ocm")  # no connection is made
    assert migrate._uses_advisory_lock(pg)
    assert not migrate._uses_advisory_lock(create_engine("sqlite://"))
    assert 0 < migrate.ADVISORY_LOCK_KEY < 2**63  # fits PostgreSQL bigint


def test_alembic_config_does_not_need_alembic_ini() -> None:
    cfg = migrate.alembic_config()
    assert cfg.config_file_name is None
    assert Path(cfg.get_main_option("script_location") or "") == migrate.MIGRATIONS_DIR
    assert migrate.head_revisions()


def test_cli_check_then_migrate(engine: Engine) -> None:
    url = str(engine.url)
    assert migrate.main(["--check", "--wait", "0"], database_url=url) == 1
    assert migrate.main(["--wait", "0"], database_url=url) == 0
    assert migrate.main(["--check", "--wait", "0"], database_url=url) == 0
    assert migrate.main(["--wait", "0"], database_url=url) == 0  # second run is a no-op


def test_cli_fails_when_database_is_unreachable(tmp_path: Path) -> None:
    url = _sqlite_url(tmp_path / "missing-dir")
    assert migrate.main(["--wait", "0"], database_url=url) == 1


def test_wait_for_database_retries_until_timeout(tmp_path: Path) -> None:
    unreachable = create_engine(_sqlite_url(tmp_path / "missing-dir"), poolclass=NullPool)
    now = [0.0]
    sleeps: list[float] = []

    def sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    with pytest.raises(OperationalError):
        migrate.wait_for_database(
            unreachable, timeout=5.0, interval=2.0, clock=lambda: now[0], sleep=sleep
        )
    assert sleeps == [2.0, 2.0, 2.0]


def test_wait_for_database_returns_once_reachable(engine: Engine) -> None:
    migrate.wait_for_database(engine, timeout=0.0, sleep=lambda _: pytest.fail("slept"))
