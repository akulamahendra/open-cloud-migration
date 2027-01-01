"""Readiness probe ``/readyz`` (Req 27.5, 27.10).

``/healthz`` (in ``ocm.main``) only says the process is alive. ``/readyz`` returns 200 when
the API can serve traffic: PostgreSQL answers, its schema is at the Alembic head revision
(``python -m ocm.migrate`` has finished), and Redis answers PING. Otherwise it returns 503
with the failing checks. Check results carry fixed words, never driver messages, so
hostnames and credentials do not leak through this public route.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Final, Literal

import redis
import structlog
from fastapi import Depends, FastAPI
from fastapi.responses import JSONResponse
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session

from ocm.auth.registry import public
from ocm.config import get_settings
from ocm.db.session import get_session
from ocm.migrate import connection_schema_status

__all__ = [
    "CheckResult",
    "ReadinessProbe",
    "get_readiness_probe",
    "install_readiness",
]

CheckResult = Literal["ok", "unavailable", "pending", "skipped"]
_PROBE_TIMEOUT_SECONDS: Final = 2.0

log = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class Readiness:
    checks: dict[str, CheckResult]

    @property
    def ready(self) -> bool:
        return all(result in ("ok", "skipped") for result in self.checks.values())


class ReadinessProbe:
    """Runs the readiness checks. ``redis_ping`` returns truthy when Redis answers."""

    def __init__(self, redis_ping: Callable[[], object]) -> None:
        self._redis_ping = redis_ping

    def check(self, session: Session) -> Readiness:
        """``session`` is the request's database session (``ocm.db.session.get_session``)."""
        database: CheckResult
        migrations: CheckResult
        try:
            status = connection_schema_status(session.connection())
        except SQLAlchemyError as exc:
            log.warning("readiness_database_failed", error=type(exc).__name__)
            database, migrations = "unavailable", "skipped"
        else:
            database = "ok"
            migrations = "ok" if status.up_to_date else "pending"

        redis_result: CheckResult
        try:
            redis_result = "ok" if self._redis_ping() else "unavailable"
        except (redis.RedisError, OSError) as exc:
            log.warning("readiness_redis_failed", error=type(exc).__name__)
            redis_result = "unavailable"

        # "skipped" migrations still make the probe fail through the database check.
        return Readiness({"database": database, "migrations": migrations, "redis": redis_result})


@lru_cache
def _redis_client() -> redis.Redis:
    return redis.Redis.from_url(
        get_settings().redis_url,
        socket_connect_timeout=_PROBE_TIMEOUT_SECONDS,
        socket_timeout=_PROBE_TIMEOUT_SECONDS,
    )


@lru_cache
def get_readiness_probe() -> ReadinessProbe:
    """Dependency; tests override it to choose the Redis check."""
    return ReadinessProbe(lambda: _redis_client().ping())


def install_readiness(app: FastAPI, *, on_result: Callable[[bool], None] | None = None) -> None:
    """Add ``GET /readyz``. ``on_result`` receives each outcome (used for the metrics gauge)."""

    @app.get("/readyz", tags=["health"], dependencies=[public()])
    def readyz(
        probe: Annotated[ReadinessProbe, Depends(get_readiness_probe)],
        session: Annotated[Session, Depends(get_session)],
    ) -> JSONResponse:
        result = probe.check(session)
        if on_result is not None:
            on_result(result.ready)
        return JSONResponse(
            {"status": "ready" if result.ready else "not_ready", "checks": result.checks},
            status_code=200 if result.ready else 503,
        )
