"""Property test for authentication and RBAC enforcement (task 2.6).

Feature: open-cloud-migration, Property 48: Authentication and RBAC enforcement.
For any registered route and any role, unauthenticated requests are rejected unless the route
is public (health checks and login entry points), and authenticated requests succeed only if
the role grants the route's permission.

**Validates: Requirements 26.1, 26.3, 26.6**

The app is the real one from ``create_app`` plus one probe route per :class:`Permission`, run
against SQLite. Every route in the registry's access table is a candidate, so routes added later
are covered automatically.
"""

from __future__ import annotations

import re
import secrets
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, create_engine, update
from sqlalchemy.orm import Session

from ocm.auth.dependencies import get_oidc_provider, get_token_signer
from ocm.auth.oidc import OidcIdentity
from ocm.auth.rbac import ROLE_PERMISSIONS, Permission, Role
from ocm.auth.registry import PUBLIC_PATHS, RouteAccess, requires, route_access_table
from ocm.auth.service import create_local_user, issue_api_token, principal_for_user
from ocm.auth.tokens import TokenSigner
from ocm.db import DEFAULT_TENANT_ID, Base, Tenant, User
from ocm.db.session import get_session
from ocm.main import create_app

PASSWORD = "correct horse battery staple"  # noqa: S105 - test fixture
PATH_PARAM = re.compile(r"\{[^}]+\}")
ROLES = list(Role)


class _NoOidc:
    def authorization_url(self, *, state: str, nonce: str, code_challenge: str) -> str:
        return f"https://idp.test/authorize?state={state}"

    def exchange_code(self, *, code: str, code_verifier: str, nonce: str) -> OidcIdentity:
        return OidcIdentity("nobody", None, email_verified=False)


@dataclass(frozen=True)
class Credential:
    """A bearer header plus the permissions it should grant (None means unauthenticated)."""

    label: str
    header: str | None
    permissions: frozenset[Permission] | None


@dataclass
class World:
    client: TestClient
    engine: Engine
    routes: list[tuple[RouteAccess, str]]
    sessions: dict[Role, str]
    api_tokens: dict[tuple[Role, Role], str]  # (current user role, token role) -> plaintext


@pytest.fixture(scope="module")
def world(tmp_path_factory: pytest.TempPathFactory) -> Iterator[World]:
    db: Path = tmp_path_factory.mktemp("p48") / "auth.db"
    engine = create_engine(f"sqlite:///{db.as_posix()}", connect_args={"check_same_thread": False})
    Base.metadata.create_all(engine)

    app: FastAPI = create_app_with_probes()
    signer = TokenSigner(secrets.token_bytes(32))

    def session_override() -> Iterator[Session]:
        with Session(engine, expire_on_commit=False) as session:
            try:
                yield session
                session.commit()
            except BaseException:
                session.rollback()
                raise

    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_token_signer] = lambda: signer
    app.dependency_overrides[get_oidc_provider] = lambda: _NoOidc()

    sessions: dict[Role, str] = {}
    api_tokens: dict[tuple[Role, Role], str] = {}
    with Session(engine) as session:
        session.add(Tenant(id=DEFAULT_TENANT_ID, name="Default", slug="default"))
        session.flush()
        for role in ROLES:
            user = create_local_user(
                session,
                email=f"s-{role.value}@example.com",
                password=PASSWORD,
                role=role,
                actor="test",
            )
            sessions[role] = signer.issue_session(user.id, user.tenant_id, "password")[0]
        # Tokens are issued while the owner holds the top role, then the owner is set to the
        # "current" role, so every (current role, token role) pair is covered, demotions included.
        for current in ROLES:
            owner = create_local_user(
                session,
                email=f"t-{current.value}@example.com",
                password=PASSWORD,
                role=Role.MSP_ADMIN,
                actor="test",
            )
            issuer = principal_for_user(owner, "password")
            for token_role in ROLES:
                issued = issue_api_token(session, issuer, role=token_role)
                api_tokens[(current, token_role)] = issued.plaintext
            owner.role = current
        session.commit()

    routes = [
        (access, method)
        for access in route_access_table(app)
        for method in sorted(access.methods - {"HEAD", "OPTIONS"})
    ]
    with TestClient(app) as client:
        yield World(client, engine, routes, sessions, api_tokens)
    engine.dispose()


def create_app_with_probes() -> FastAPI:
    application = create_app()
    for permission in Permission:
        path = f"/test/p48/{permission.name.lower()}"

        def probe() -> dict[str, bool]:
            return {"ok": True}

        application.get(path, dependencies=[requires(permission)])(probe)
    return application


def _bad_headers() -> st.SearchStrategy[str | None]:
    junk = st.text(
        alphabet=st.characters(min_codepoint=0x21, max_codepoint=0x7E), min_size=1, max_size=40
    )
    return st.one_of(
        st.none(),
        st.just("Bearer"),
        st.just("Bearer "),
        junk.map(lambda s: f"Bearer {s}"),
        junk.map(lambda s: f"Bearer ocm_pat_{s}"),
        junk.map(lambda s: f"Basic {s}"),
        junk.map(lambda s: f"Bearer {s}.{s}.{s}"),
    )


@st.composite
def credentials(draw: st.DrawFn, world: World) -> Credential:
    kind = draw(st.sampled_from(["none", "session", "api_token"]))
    if kind == "none":
        return Credential("unauthenticated", draw(_bad_headers()), None)
    if kind == "session":
        role = draw(st.sampled_from(ROLES))
        return Credential(
            f"session:{role.value}", f"Bearer {world.sessions[role]}", ROLE_PERMISSIONS[role]
        )
    current = draw(st.sampled_from(ROLES))
    token_role = draw(st.sampled_from(ROLES))
    return Credential(
        f"api_token:user={current.value},token={token_role.value}",
        f"Bearer {world.api_tokens[(current, token_role)]}",
        ROLE_PERMISSIONS[current] & ROLE_PERMISSIONS[token_role],
    )


def _code(response: object) -> str | None:
    try:
        body = response.json()  # type: ignore[attr-defined]
    except ValueError:
        return None
    return body.get("code") if isinstance(body, dict) else None


@settings(suppress_health_check=[HealthCheck.too_slow], deadline=None)
@given(data=st.data())
def test_property_48_authentication_and_rbac_enforcement(world: World, data: st.DataObject) -> None:
    access, method = data.draw(st.sampled_from(world.routes), label="route")
    credential = data.draw(credentials(world), label="credential")
    path = PATH_PARAM.sub(lambda _: str(uuid.uuid4()), access.path)
    headers = {} if credential.header is None else {"Authorization": credential.header}

    response = world.client.request(method, path, headers=headers)
    code = _code(response)
    if access.path == "/auth/logout":
        # Logout revokes the caller's sessions; undo it so later examples can reuse them.
        with Session(world.engine) as session:
            session.execute(update(User).values(sessions_valid_after=None))
            session.commit()

    if access.public:
        # Only health checks and login entry points may skip authentication (Req 26.1).
        assert access.path in PUBLIC_PATHS
        assert code not in ("UNAUTHENTICATED", "FORBIDDEN"), (credential.label, response.text)
        return

    if credential.permissions is None:
        assert response.status_code == 401, (credential.label, response.text)
        assert code == "UNAUTHENTICATED"
        assert response.headers.get("WWW-Authenticate") == "Bearer"
        return

    if access.permissions <= credential.permissions:
        assert response.status_code not in (401, 403), (credential.label, response.text)
    else:
        assert response.status_code == 403, (credential.label, response.text)
        assert code == "FORBIDDEN"


def test_every_route_is_covered(world: World) -> None:
    paths = {access.path for access, _ in world.routes}
    assert "/healthz" in paths and "/auth/me" in paths
    assert {f"/test/p48/{p.name.lower()}" for p in Permission} <= paths
