"""Schema migration runner: Alembic ``upgrade head`` under a PostgreSQL advisory lock (Req 27.5).

Run as ``python -m ocm.migrate`` before the API starts serving: docker compose runs it in
the ``api`` command ahead of uvicorn, and the Helm chart runs it as an init container of
the API pod. Several API replicas may start together, so the upgrade holds a session-level
advisory lock; the replicas that wait find the schema already at head and do nothing.
SQLite (tests, local development) has no advisory locks and is migrated without one.

``/readyz`` calls :func:`schema_status` and reports not ready until the database is at the
head revision, so a replica never reports ready on an old schema.
"""

from __future__ import annotations

import argparse
import sys
import time
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Final

import structlog
from alembic import command
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import Connection, Engine, create_engine, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.pool import NullPool

import ocm.migrations
from ocm.config import get_settings
from ocm.logs import configure_logging

__all__ = [
    "ADVISORY_LOCK_KEY",
    "MigrationResult",
    "SchemaStatus",
    "alembic_config",
    "connection_schema_status",
    "head_revisions",
    "main",
    "schema_status",
    "upgrade_head",
    "wait_for_database",
]

# Fixed 64-bit key for pg_advisory_lock ("ocm_mig" in ASCII). Every runner uses the same key.
ADVISORY_LOCK_KEY: Final = 0x6F636D5F6D6967
MIGRATIONS_DIR: Final = Path(ocm.migrations.__file__).resolve().parent

log = structlog.get_logger(__name__)


def alembic_config() -> Config:
    """Alembic config that does not depend on ``alembic.ini`` (absent in the image)."""
    cfg = Config()
    cfg.set_main_option("script_location", str(MIGRATIONS_DIR))
    return cfg


@cache
def head_revisions() -> frozenset[str]:
    return frozenset(ScriptDirectory.from_config(alembic_config()).get_heads())


@dataclass(frozen=True, slots=True)
class SchemaStatus:
    current: frozenset[str]
    heads: frozenset[str]

    @property
    def up_to_date(self) -> bool:
        return self.current == self.heads


@dataclass(frozen=True, slots=True)
class MigrationResult:
    before: frozenset[str]
    after: frozenset[str]
    locked: bool  # True when the PostgreSQL advisory lock was held

    @property
    def applied(self) -> bool:
        return self.before != self.after


def _current(connection: Connection) -> frozenset[str]:
    heads = frozenset(MigrationContext.configure(connection).get_current_heads())
    connection.commit()  # end the read transaction so Alembic manages its own
    return heads


def connection_schema_status(connection: Connection) -> SchemaStatus:
    """Schema status read on a connection the caller owns (no commit)."""
    current = frozenset(MigrationContext.configure(connection).get_current_heads())
    return SchemaStatus(current=current, heads=head_revisions())


def schema_status(engine: Engine) -> SchemaStatus:
    with engine.connect() as connection:
        return connection_schema_status(connection)


def _uses_advisory_lock(engine: Engine) -> bool:
    return engine.dialect.name == "postgresql"


def upgrade_head(engine: Engine, *, lock_key: int = ADVISORY_LOCK_KEY) -> MigrationResult:
    """Upgrade the schema to head, holding the advisory lock on PostgreSQL.

    The lock is session-level, so it survives the commits Alembic makes and is released
    in ``finally`` (or by PostgreSQL when the connection drops).
    """
    locked = _uses_advisory_lock(engine)
    with engine.connect() as connection:
        if locked:
            log.info("migration_lock_wait", lock_key=lock_key)
            connection.execute(text("SELECT pg_advisory_lock(:key)"), {"key": lock_key})
            connection.commit()
        try:
            before = _current(connection)
            cfg = alembic_config()
            cfg.attributes["connection"] = connection  # read by migrations/env.py
            command.upgrade(cfg, "head")
            connection.commit()
            after = _current(connection)
        finally:
            if locked:
                _unlock(connection, lock_key)
    return MigrationResult(before=before, after=after, locked=locked)


def _unlock(connection: Connection, lock_key: int) -> None:
    try:
        if connection.in_transaction():
            connection.rollback()
        connection.execute(text("SELECT pg_advisory_unlock(:key)"), {"key": lock_key})
        connection.commit()
    except OperationalError:
        # The connection is gone; PostgreSQL released the session lock with it.
        log.warning("migration_unlock_failed", lock_key=lock_key)


def wait_for_database(
    engine: Engine,
    timeout: float,
    *,
    interval: float = 2.0,
    clock: Callable[[], float] = time.monotonic,
    sleep: Callable[[float], None] = time.sleep,
) -> None:
    """Retry connecting until the database answers or ``timeout`` seconds pass.

    Under Helm the API init container can start before PostgreSQL accepts connections.
    Raises the last OperationalError on timeout.
    """
    deadline = clock() + timeout
    while True:
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))
            return
        except OperationalError:
            if clock() >= deadline:
                raise
            log.info("migration_database_wait")
            sleep(interval)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ocm.migrate",
        description="Apply pending schema migrations (alembic upgrade head) under a lock.",
    )
    parser.add_argument(
        "--wait",
        type=float,
        default=120.0,
        metavar="SECONDS",
        help="how long to wait for the database to accept connections (default 120)",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="do not migrate; exit 0 if the schema is at head, else 1",
    )
    return parser


def main(argv: Sequence[str] | None = None, *, database_url: str | None = None) -> int:
    """CLI entry point. Returns 0 on success, 1 on failure."""
    args = _build_parser().parse_args(argv)
    configure_logging()
    engine = create_engine(database_url or get_settings().database_url, poolclass=NullPool)
    try:
        wait_for_database(engine, args.wait)
        if args.check:
            status = schema_status(engine)
            log.info(
                "migration_check",
                up_to_date=status.up_to_date,
                current=sorted(status.current),
                heads=sorted(status.heads),
            )
            return 0 if status.up_to_date else 1
        result = upgrade_head(engine)
    except OperationalError as exc:
        # The driver message can name the host but never the password; keep it short.
        log.error("migration_failed", reason=type(exc.orig).__name__ if exc.orig else "error")
        return 1
    finally:
        engine.dispose()
    log.info(
        "migration_complete" if result.applied else "migration_noop",
        before=sorted(result.before),
        after=sorted(result.after),
        advisory_lock=result.locked,
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
