"""FastAPI application factory."""

from __future__ import annotations

from typing import Any

from fastapi import FastAPI

from ocm import __version__
from ocm.api import router as api_router
from ocm.auth.rbac import Permission
from ocm.auth.registry import assert_all_routes_declared, public, requires
from ocm.auth.routes import router as auth_router
from ocm.health import install_readiness
from ocm.http_errors import install_error_handling
from ocm.logs import configure_logging
from ocm.metrics import install_metrics
from ocm.security_headers import SecurityHeadersMiddleware
from ocm.telemetry import instrument_api


def create_app() -> FastAPI:
    configure_logging()
    # FastAPI's built-in docs routes cannot carry an access declaration, so the OpenAPI
    # document is served by a declared route below (authenticated, Req 26.1).
    app = FastAPI(
        title="Open Cloud Migration",
        version=__version__,
        openapi_url=None,
        docs_url=None,
        redoc_url=None,
    )
    install_error_handling(app)
    app.add_middleware(SecurityHeadersMiddleware)
    metrics = install_metrics(app)

    # Liveness only; /readyz checks the database, schema revision, and Redis (Req 27.10).
    @app.get("/healthz", tags=["health"], dependencies=[public()])
    def healthz() -> dict[str, str]:
        return {"status": "ok"}

    install_readiness(app, on_result=metrics.set_ready)

    @app.get(
        "/openapi.json",
        include_in_schema=False,
        dependencies=[requires(Permission.DOCS_READ)],
    )
    def openapi() -> dict[str, Any]:
        return app.openapi()

    app.include_router(auth_router)
    app.include_router(api_router)

    assert_all_routes_declared(app)
    instrument_api(app)
    return app


app = create_app()
