"""Scaffolding smoke tests: API, Celery app, Alembic environment, and Hypothesis profile."""

from __future__ import annotations

from pathlib import Path

from alembic.config import Config
from alembic.script import ScriptDirectory
from fastapi.testclient import TestClient
from hypothesis import settings

from ocm import __version__
from ocm.celery_app import celery_app
from ocm.db import Base
from ocm.main import create_app

from .conftest import MIN_EXAMPLES

BACKEND_ROOT = Path(__file__).resolve().parent.parent


def test_healthz_is_ok() -> None:
    client = TestClient(create_app())
    response = client.get("/healthz")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


def test_openapi_reports_platform_version() -> None:
    # /openapi.json requires authentication (Req 26.1); the auth tests cover the HTTP route.
    assert create_app().openapi()["info"]["version"] == __version__


def test_celery_app_acks_late_on_json() -> None:
    assert celery_app.main == "ocm"
    assert celery_app.conf.task_acks_late is True
    assert celery_app.conf.accept_content == ["json"]


def test_alembic_environment_resolves() -> None:
    script = ScriptDirectory.from_config(Config(str(BACKEND_ROOT / "alembic.ini")))
    assert Path(script.dir) == BACKEND_ROOT / "src" / "ocm" / "migrations"
    assert Base.metadata.naming_convention["pk"] == "pk_%(table_name)s"


def test_active_hypothesis_profile_meets_minimum_examples() -> None:
    assert settings().max_examples >= MIN_EXAMPLES
