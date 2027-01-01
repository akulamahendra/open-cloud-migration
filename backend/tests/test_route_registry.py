"""Route registry enforcement (task 2.5, Req 26.1, 26.3).

Enumerates every route of the real app: each must declare ``public()`` or ``requires(...)``,
and only health checks and login entry points may be public.
"""

from __future__ import annotations

import re

import pytest
from fastapi import APIRouter, FastAPI
from starlette.routing import Route

from ocm.auth.rbac import Permission
from ocm.auth.registry import (
    AUTH_ENTRY_PATHS,
    HEALTH_PATHS,
    SETUP_PATHS,
    RouteDeclarationError,
    assert_all_routes_declared,
    public,
    requires,
    route_access_table,
    undeclared_routes,
)
from ocm.main import create_app


def test_every_app_route_declares_access() -> None:
    table = route_access_table(create_app())
    assert table, "the app has no routes"
    for access in table:
        assert access.declared, f"{sorted(access.methods)} {access.path} lacks a declaration"
    assert undeclared_routes(table) == []


def test_health_routes_are_public_and_others_need_a_permission() -> None:
    by_path = {access.path: access for access in route_access_table(create_app())}
    assert by_path["/healthz"].public
    for path, access in by_path.items():
        if access.public:
            assert path in HEALTH_PATHS | AUTH_ENTRY_PATHS | SETUP_PATHS
        else:
            assert access.permissions, path
    assert by_path["/openapi.json"].permissions == {Permission.DOCS_READ}
    assert by_path["/auth/me"].permissions == {Permission.SELF_READ}


def test_undeclared_route_fails_the_check() -> None:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/jobs")
    def jobs() -> None: ...

    with pytest.raises(RouteDeclarationError, match="GET /jobs: declares neither"):
        assert_all_routes_declared(app)


def test_plain_starlette_route_fails_the_check() -> None:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.router.routes.append(Route("/raw", endpoint=lambda request: None))
    with pytest.raises(RouteDeclarationError, match="/raw"):
        assert_all_routes_declared(app)


def test_default_docs_routes_fail_the_check() -> None:
    with pytest.raises(RouteDeclarationError, match=re.escape("/openapi.json")):
        assert_all_routes_declared(FastAPI())


def test_public_and_permission_together_fail_the_check() -> None:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/healthz", dependencies=[public(), requires(Permission.JOBS_READ)])
    def both() -> None: ...

    with pytest.raises(RouteDeclarationError, match="both"):
        assert_all_routes_declared(app)


def test_public_outside_allowlist_fails_the_check() -> None:
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

    @app.get("/jobs", dependencies=[public()])
    def jobs() -> None: ...

    with pytest.raises(RouteDeclarationError, match="public\\(\\) is limited"):
        assert_all_routes_declared(app)


def test_router_level_declaration_applies_to_included_routes() -> None:
    router = APIRouter(prefix="/jobs", dependencies=[requires(Permission.JOBS_READ)])

    @router.get("")
    def jobs() -> None: ...

    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.include_router(router)
    assert_all_routes_declared(app)
    (access,) = route_access_table(app)
    assert access.permissions == {Permission.JOBS_READ}
