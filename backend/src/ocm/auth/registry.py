"""Route registry: every route declares ``public`` or a required permission (Req 26.1, 26.3).

Declare access with a dependency, on the route or its router::

    @router.get("/healthz", dependencies=[public()])
    @router.get("/jobs", dependencies=[requires(Permission.JOBS_READ)])
    def list_jobs(principal: Annotated[Principal, requires(Permission.JOBS_READ)]): ...

:func:`assert_all_routes_declared` runs when the app is built, so an undeclared route stops
startup. A route must not be both public and permission-checked, and only paths listed in
:data:`PUBLIC_PATHS` (health checks, the login entry points, and the first-run setup routes)
may be public.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from functools import cache
from typing import Annotated, Any, Final

from fastapi import Depends, FastAPI
from fastapi.dependencies.models import Dependant

from ocm.auth.dependencies import get_principal
from ocm.auth.rbac import Permission
from ocm.auth.service import Principal
from ocm.errors import AppError

__all__ = [
    "AUTH_ENTRY_PATHS",
    "HEALTH_PATHS",
    "PUBLIC_PATHS",
    "SETUP_PATHS",
    "PermissionRequirement",
    "RouteAccess",
    "RouteDeclarationError",
    "assert_all_routes_declared",
    "public",
    "requires",
    "route_access_table",
    "undeclared_routes",
]

HEALTH_PATHS: Final = frozenset({"/healthz", "/readyz", "/metrics"})
AUTH_ENTRY_PATHS: Final = frozenset({"/auth/login", "/auth/oidc/start", "/auth/oidc/callback"})
# First-run setup wizard (Req 27.6). Creating the Administrator is refused once any user exists.
SETUP_PATHS: Final = frozenset({"/api/v1/setup/status", "/api/v1/setup/admin"})
PUBLIC_PATHS: Final = HEALTH_PATHS | AUTH_ENTRY_PATHS | SETUP_PATHS


class RouteDeclarationError(RuntimeError):
    """The app has routes without a valid access declaration."""


class _Public:
    """Marker dependency for routes that need no authentication."""

    def __call__(self) -> None:
        return None

    def __repr__(self) -> str:
        return "public()"


_PUBLIC: Final = _Public()


class PermissionRequirement:
    """Dependency that authenticates the caller and checks one permission."""

    def __init__(self, permission: Permission) -> None:
        self.permission = permission

    def __call__(self, principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
        if not principal.can(self.permission):
            raise AppError(
                "FORBIDDEN",
                "errors.forbidden",
                status_code=403,
                details={"permission": self.permission.value},
            )
        return principal

    def __repr__(self) -> str:
        return f"requires({self.permission.value})"


@cache
def _requirement(permission: Permission) -> PermissionRequirement:
    # One instance per permission so FastAPI's dependency cache deduplicates repeated checks.
    return PermissionRequirement(permission)


def public() -> Any:
    return Depends(_PUBLIC)


def requires(permission: Permission) -> Any:
    return Depends(_requirement(permission))


@dataclass(frozen=True, slots=True)
class RouteAccess:
    path: str
    methods: frozenset[str]
    public: bool
    permissions: frozenset[Permission]

    @property
    def declared(self) -> bool:
        return self.public != bool(self.permissions)


def _calls(dependant: Dependant) -> Iterator[Any]:
    for sub in dependant.dependencies:
        yield sub.call
        yield from _calls(sub)


def _access_of(route: Any) -> RouteAccess:
    path = str(getattr(route, "path", repr(route)))
    methods = frozenset(getattr(route, "methods", None) or ())
    dependant = getattr(route, "dependant", None)
    if not isinstance(dependant, Dependant):
        # Plain Starlette routes and mounts cannot carry a declaration.
        return RouteAccess(path, methods, public=False, permissions=frozenset())
    calls = list(_calls(dependant))
    return RouteAccess(
        path,
        methods,
        public=any(call is _PUBLIC for call in calls),
        permissions=frozenset(c.permission for c in calls if isinstance(c, PermissionRequirement)),
    )


def _effective_routes(app: FastAPI) -> Iterator[Any]:
    # FastAPI >= 0.16x includes routers lazily; iter_route_contexts expands included routers
    # into routes carrying the effective path and the router-level dependencies.
    try:
        from fastapi.routing import iter_route_contexts
    except ImportError:  # older FastAPI copies included routes into app.routes
        yield from app.routes
        return
    yield from iter_route_contexts(app.routes)


def route_access_table(app: FastAPI) -> list[RouteAccess]:
    return [_access_of(route) for route in _effective_routes(app)]


def undeclared_routes(routes: Iterable[RouteAccess]) -> list[str]:
    """Describes each route that is undeclared, doubly declared, or wrongly public."""
    problems: list[str] = []
    for access in routes:
        label = f"{','.join(sorted(access.methods)) or 'ANY'} {access.path}"
        if access.public and access.permissions:
            problems.append(f"{label}: declares both public() and requires()")
        elif not access.declared:
            problems.append(f"{label}: declares neither public() nor requires()")
        elif access.public and access.path not in PUBLIC_PATHS:
            problems.append(f"{label}: public() is limited to {sorted(PUBLIC_PATHS)}")
    return problems


def assert_all_routes_declared(app: FastAPI) -> None:
    problems = undeclared_routes(route_access_table(app))
    if problems:
        raise RouteDeclarationError(
            "routes without valid access declaration: " + "; ".join(problems)
        )
