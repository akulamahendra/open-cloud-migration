"""/readyz (database, schema revision, Redis) and /metrics (Prometheus) (Req 27.5, 27.10)."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
import redis
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from ocm import __version__, migrate
from ocm.auth.registry import route_access_table
from ocm.config import get_settings
from ocm.db.session import get_session
from ocm.health import ReadinessProbe, get_readiness_probe
from ocm.main import create_app


def _engine(path: Path) -> Engine:
    return create_engine(
        f"sqlite:///{path.as_posix()}",
        poolclass=NullPool,
        connect_args={"check_same_thread": False},
    )


def _app(engine: Engine, redis_ping: Callable[[], object] = lambda: True) -> FastAPI:
    app = create_app()

    def session_override() -> Iterator[Session]:
        with Session(engine) as session:
            yield session

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_readiness_probe] = lambda: ReadinessProbe(redis_ping)
    return app


@pytest.fixture
def migrated(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Engine:
    path = tmp_path / "ocm.db"
    monkeypatch.setenv("OCM_DATABASE_URL", f"sqlite:///{path.as_posix()}")
    get_settings.cache_clear()
    engine = _engine(path)
    migrate.upgrade_head(engine)
    return engine


def _metric_value(body: str, sample: str) -> float | None:
    for line in body.splitlines():
        if line.startswith(sample + " "):
            return float(line.rsplit(" ", 1)[1])
    return None


def test_readyz_ok_when_database_at_head_and_redis_answers(migrated: Engine) -> None:
    client = TestClient(_app(migrated))
    response = client.get("/readyz")
    assert response.status_code == 200
    assert response.json() == {
        "status": "ready",
        "checks": {"database": "ok", "migrations": "ok", "redis": "ok"},
    }


def test_readyz_not_ready_until_migrations_applied(tmp_path: Path) -> None:
    response = TestClient(_app(_engine(tmp_path / "fresh.db"))).get("/readyz")
    assert response.status_code == 503
    assert response.json()["checks"] == {
        "database": "ok",
        "migrations": "pending",
        "redis": "ok",
    }


def test_readyz_not_ready_when_database_unreachable(tmp_path: Path) -> None:
    response = TestClient(_app(_engine(tmp_path / "missing-dir" / "x.db"))).get("/readyz")
    assert response.status_code == 503
    assert response.json()["checks"]["database"] == "unavailable"


def test_readyz_not_ready_when_redis_unreachable(migrated: Engine) -> None:
    def ping() -> object:
        raise redis.ConnectionError("connection refused")

    response = TestClient(_app(migrated, ping)).get("/readyz")
    assert response.status_code == 503
    assert response.json()["checks"] == {
        "database": "ok",
        "migrations": "ok",
        "redis": "unavailable",
    }
    assert "refused" not in response.text  # driver messages never reach the public route


def test_readyz_against_a_real_closed_redis_port(migrated: Engine) -> None:
    # Port 1 is reserved and closed; the real client must fail fast and be reported.
    client = redis.Redis(host="127.0.0.1", port=1, socket_connect_timeout=0.5)
    response = TestClient(_app(migrated, client.ping)).get("/readyz")
    assert response.status_code == 503
    assert response.json()["checks"]["redis"] == "unavailable"


def test_metrics_is_prometheus_text_with_build_info_and_http_counts(migrated: Engine) -> None:
    client = TestClient(_app(migrated))
    client.get("/healthz")
    client.get("/no/such/route")
    client.get("/readyz")

    response = client.get("/metrics")

    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/plain")
    body = response.text
    assert f'ocm_build_info{{version="{__version__}"}} 1.0' in body
    ok = 'ocm_http_requests_total{method="GET",route="/healthz",status="200"}'
    assert _metric_value(body, ok) == 1.0
    missing = 'ocm_http_requests_total{method="GET",route="unmatched",status="404"}'
    assert _metric_value(body, missing) == 1.0
    assert _metric_value(body, "ocm_ready") == 1.0
    assert "# TYPE ocm_http_request_duration_seconds histogram" in body


def test_ready_gauge_drops_when_readiness_fails(tmp_path: Path) -> None:
    client = TestClient(_app(_engine(tmp_path / "fresh.db")))
    client.get("/readyz")
    assert _metric_value(client.get("/metrics").text, "ocm_ready") == 0.0


def test_each_app_has_its_own_registry() -> None:
    first, second = create_app(), create_app()
    assert first.state.metrics.registry is not second.state.metrics.registry


def test_health_routes_are_public() -> None:
    by_path = {access.path: access for access in route_access_table(create_app())}
    for path in ("/healthz", "/readyz", "/metrics"):
        assert by_path[path].public, path
