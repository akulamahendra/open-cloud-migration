"""Authentication, RBAC, and API tokens (task 2.5, Req 26.1, 26.2, 26.3, 26.6).

Runs the real app against SQLite. OIDC uses a fake provider for the login flow and an
in-process IdP (httpx.MockTransport plus a generated RSA key) for DiscoveryOidcProvider.
"""

from __future__ import annotations

import json
import secrets
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

from ocm.auth.dependencies import get_oidc_provider, get_token_signer
from ocm.auth.oidc import DiscoveryOidcProvider, OidcError, OidcIdentity, pkce_challenge
from ocm.auth.passwords import hash_password, verify_password
from ocm.auth.rbac import ROLE_PERMISSIONS, Permission, Role
from ocm.auth.registry import requires
from ocm.auth.service import create_local_user
from ocm.auth.tokens import TokenSigner
from ocm.config import get_settings
from ocm.db import DEFAULT_TENANT_ID, ApiToken, AuditEntry, Base, Tenant, User
from ocm.db.session import get_session
from ocm.main import create_app

PASSWORD = "correct horse battery staple"  # noqa: S105 - test fixture
CLIENT_SECRET = "s3cret"  # noqa: S105 - test fixture


@dataclass
class FakeOidcProvider:
    identity: OidcIdentity
    calls: list[dict[str, str]] = field(default_factory=list)

    def authorization_url(self, *, state: str, nonce: str, code_challenge: str) -> str:
        return f"https://idp.test/authorize?state={state}&nonce={nonce}&cc={code_challenge}"

    def exchange_code(self, *, code: str, code_verifier: str, nonce: str) -> OidcIdentity:
        self.calls.append({"code": code, "code_verifier": code_verifier, "nonce": nonce})
        return self.identity


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = create_engine(
        f"sqlite:///{(tmp_path / 'auth.db').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(eng)
    with Session(eng) as session:
        session.add(Tenant(id=DEFAULT_TENANT_ID, name="Default", slug="default"))
        session.commit()
    yield eng
    eng.dispose()


@pytest.fixture
def oidc() -> FakeOidcProvider:
    return FakeOidcProvider(OidcIdentity("sub-1", "sso@example.com", email_verified=True))


@pytest.fixture
def app(engine: Engine, oidc: FakeOidcProvider) -> FastAPI:
    application = create_app()

    @application.get("/test/audit", dependencies=[requires(Permission.AUDIT_READ)])
    def audit_probe() -> dict[str, bool]:
        return {"ok": True}

    @application.post("/test/jobs", dependencies=[requires(Permission.JOBS_WRITE)])
    def jobs_probe() -> dict[str, bool]:
        return {"ok": True}

    def session_override() -> Iterator[Session]:
        with Session(engine, expire_on_commit=False) as session:
            try:
                yield session
                session.commit()
            except BaseException:
                session.rollback()
                raise

    signer = TokenSigner(secrets.token_bytes(32))
    application.dependency_overrides[get_session] = session_override
    application.dependency_overrides[get_token_signer] = lambda: signer
    application.dependency_overrides[get_oidc_provider] = lambda: oidc
    return application


@pytest.fixture
def client(app: FastAPI) -> TestClient:
    return TestClient(app)


def _user(engine: Engine, email: str, role: Role) -> uuid.UUID:
    with Session(engine) as session:
        user = create_local_user(session, email=email, password=PASSWORD, role=role, actor="test")
        session.commit()
        return user.id


def _login(client: TestClient, email: str, password: str = PASSWORD) -> dict[str, str]:
    response = client.post("/auth/login", json={"email": email, "password": password})
    assert response.status_code == 200, response.text
    return {"Authorization": f"Bearer {response.json()['access_token']}"}


# Passwords -------------------------------------------------------------------------------


def test_password_hash_is_argon2id_and_verifies() -> None:
    stored = hash_password(PASSWORD)
    assert stored.startswith("$argon2id$")
    assert verify_password(stored, PASSWORD) == (True, False)
    assert verify_password(stored, PASSWORD + "x")[0] is False
    assert verify_password("not-a-hash", PASSWORD)[0] is False


def test_short_password_is_rejected() -> None:
    with pytest.raises(ValueError):
        hash_password("short")


# Local login and authentication ----------------------------------------------------------


def test_health_is_public(client: TestClient) -> None:
    assert client.get("/healthz").status_code == 200


@pytest.mark.parametrize(
    "headers",
    [
        {},
        {"Authorization": "Bearer garbage"},
        {"Authorization": "Basic abc"},
        {"Authorization": "Bearer ocm_pat_unknown"},
    ],
)
def test_protected_route_rejects_missing_or_bad_credentials(
    client: TestClient, headers: dict[str, str]
) -> None:
    response = client.get("/auth/me", headers=headers)
    assert response.status_code == 401
    assert response.json()["code"] == "UNAUTHENTICATED"
    assert response.headers["WWW-Authenticate"] == "Bearer"


def test_local_login_returns_session_for_me(client: TestClient, engine: Engine) -> None:
    user_id = _user(engine, "Op@Example.com", Role.OPERATOR)
    me = client.get("/auth/me", headers=_login(client, "op@example.com")).json()
    assert me["id"] == str(user_id)
    assert me["email"] == "op@example.com"
    assert me["role"] == "Operator"
    assert me["method"] == "password"
    assert set(me["permissions"]) == {p.value for p in ROLE_PERMISSIONS[Role.OPERATOR]}


@pytest.mark.parametrize(
    "email,password", [("op@example.com", "wrong password!"), ("nobody@example.com", PASSWORD)]
)
def test_bad_login_is_401_and_audited(
    client: TestClient, engine: Engine, email: str, password: str
) -> None:
    _user(engine, "op@example.com", Role.OPERATOR)
    response = client.post("/auth/login", json={"email": email, "password": password})
    assert response.status_code == 401
    assert response.json()["code"] == "INVALID_CREDENTIALS"
    with Session(engine) as session:
        actions = session.scalars(select(AuditEntry.action)).all()
    assert "auth.login_failed" in actions


def test_session_for_deleted_user_is_rejected(client: TestClient, engine: Engine) -> None:
    user_id = _user(engine, "gone@example.com", Role.VIEWER)
    headers = _login(client, "gone@example.com")
    with Session(engine) as session:
        session.delete(session.get(User, user_id))
        session.commit()
    assert client.get("/auth/me", headers=headers).status_code == 401


def test_openapi_requires_authentication(client: TestClient, engine: Engine) -> None:
    assert client.get("/openapi.json").status_code == 401
    _user(engine, "v@example.com", Role.VIEWER)
    response = client.get("/openapi.json", headers=_login(client, "v@example.com"))
    assert response.status_code == 200
    assert "/auth/login" in response.json()["paths"]


# RBAC ------------------------------------------------------------------------------------


def test_role_hierarchy() -> None:
    assert ROLE_PERMISSIONS[Role.VIEWER] < ROLE_PERMISSIONS[Role.OPERATOR]
    assert ROLE_PERMISSIONS[Role.OPERATOR] < ROLE_PERMISSIONS[Role.ADMIN]
    assert ROLE_PERMISSIONS[Role.ADMIN] < ROLE_PERMISSIONS[Role.MSP_ADMIN]
    assert Permission.JOBS_WRITE not in ROLE_PERMISSIONS[Role.VIEWER]
    assert Permission.USERS_MANAGE not in ROLE_PERMISSIONS[Role.OPERATOR]


@pytest.mark.parametrize(
    "role,audit_status,jobs_status",
    [(Role.VIEWER, 403, 403), (Role.OPERATOR, 403, 200), (Role.ADMIN, 200, 200)],
)
def test_roles_are_enforced_per_route(
    client: TestClient, engine: Engine, role: Role, audit_status: int, jobs_status: int
) -> None:
    _user(engine, "u@example.com", role)
    headers = _login(client, "u@example.com")
    audit = client.get("/test/audit", headers=headers)
    assert audit.status_code == audit_status
    if audit_status == 403:
        assert audit.json()["code"] == "FORBIDDEN"
        assert audit.json()["details"] == {"permission": "audit:read"}
    assert client.post("/test/jobs", headers=headers).status_code == jobs_status


# API tokens ------------------------------------------------------------------------------


def _create_token(client: TestClient, headers: dict[str, str], **body: Any) -> httpx.Response:
    response: httpx.Response = client.post("/auth/tokens", json=body, headers=headers)
    return response


def test_api_token_is_scoped_to_requested_role(client: TestClient, engine: Engine) -> None:
    _user(engine, "admin@example.com", Role.ADMIN)
    session_headers = _login(client, "admin@example.com")
    created = _create_token(client, session_headers, role="Viewer", expires_in_days=7)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["token"].startswith("ocm_pat_")
    assert body["role"] == "Viewer"

    with Session(engine) as session:
        stored = session.scalars(select(ApiToken)).one()
    assert stored.hash != body["token"] and body["token"] not in stored.hash

    token_headers = {"Authorization": f"Bearer {body['token']}"}
    me = client.get("/auth/me", headers=token_headers).json()
    assert me["role"] == "Viewer" and me["method"] == "api_token"
    assert client.get("/test/audit", headers=token_headers).status_code == 403
    assert client.post("/test/jobs", headers=token_headers).status_code == 403
    assert client.get("/test/audit", headers=session_headers).status_code == 200


def test_api_token_cannot_exceed_caller_role(client: TestClient, engine: Engine) -> None:
    _user(engine, "op@example.com", Role.OPERATOR)
    headers = _login(client, "op@example.com")
    response = _create_token(client, headers, role="Admin")
    assert response.status_code == 403

    viewer_token = _create_token(client, headers, role="Viewer").json()["token"]
    escalated = _create_token(client, {"Authorization": f"Bearer {viewer_token}"}, role="Operator")
    assert escalated.status_code == 403


def test_demoting_user_limits_existing_tokens(client: TestClient, engine: Engine) -> None:
    user_id = _user(engine, "op@example.com", Role.OPERATOR)
    token = _create_token(client, _login(client, "op@example.com")).json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    assert client.post("/test/jobs", headers=headers).status_code == 200
    with Session(engine) as session:
        user = session.get(User, user_id)
        assert user is not None
        user.role = Role.VIEWER
        session.commit()
    assert client.post("/test/jobs", headers=headers).status_code == 403


def test_expired_and_revoked_tokens_are_rejected(client: TestClient, engine: Engine) -> None:
    _user(engine, "op@example.com", Role.OPERATOR)
    session_headers = _login(client, "op@example.com")
    first = _create_token(client, session_headers).json()
    second = _create_token(client, session_headers).json()

    with Session(engine) as session:
        token = session.get(ApiToken, uuid.UUID(first["id"]))
        assert token is not None
        token.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        session.commit()
    assert (
        client.get("/auth/me", headers={"Authorization": f"Bearer {first['token']}"}).status_code
        == 401
    )

    listed = client.get("/auth/tokens", headers=session_headers).json()
    assert {t["id"] for t in listed} == {first["id"], second["id"]}
    assert "token" not in listed[0]

    assert client.delete(f"/auth/tokens/{second['id']}", headers=session_headers).status_code == 204
    assert (
        client.get("/auth/me", headers={"Authorization": f"Bearer {second['token']}"}).status_code
        == 401
    )


def test_cannot_revoke_another_users_token(client: TestClient, engine: Engine) -> None:
    _user(engine, "a@example.com", Role.OPERATOR)
    _user(engine, "b@example.com", Role.OPERATOR)
    token_id = _create_token(client, _login(client, "a@example.com")).json()["id"]
    response = client.delete(f"/auth/tokens/{token_id}", headers=_login(client, "b@example.com"))
    assert response.status_code == 404


# OIDC login flow -------------------------------------------------------------------------


def _oidc_login(client: TestClient, oidc: FakeOidcProvider | None = None) -> httpx.Response:
    start = client.post("/auth/oidc/start")
    assert start.status_code == 200, start.text
    body = start.json()
    query = parse_qs(urlparse(body["authorization_url"]).query)
    state = query["state"][0]
    response: httpx.Response = client.post(
        "/auth/oidc/callback",
        json={"code": "abc", "state": state, "state_token": body["state_token"]},
    )
    if oidc is not None and oidc.calls:
        # The PKCE verifier and nonce sent to the IdP match the authorization request.
        call = oidc.calls[-1]
        assert pkce_challenge(call["code_verifier"]) == query["cc"][0]
        assert call["nonce"] == query["nonce"][0]
    return response


def test_oidc_links_verified_email_to_existing_user(
    client: TestClient, engine: Engine, oidc: FakeOidcProvider
) -> None:
    user_id = _user(engine, "sso@example.com", Role.OPERATOR)
    response = _oidc_login(client, oidc)
    assert response.status_code == 200, response.text
    assert len(oidc.calls) == 1
    headers = {"Authorization": f"Bearer {response.json()['access_token']}"}
    me = client.get("/auth/me", headers=headers).json()
    assert me["id"] == str(user_id) and me["method"] == "oidc"
    with Session(engine) as session:
        user = session.get(User, user_id)
        assert user is not None and user.oidc_sub == "sub-1"


def test_oidc_rejects_unknown_user_without_auto_provisioning(client: TestClient) -> None:
    response = _oidc_login(client)
    assert response.status_code == 403
    assert response.json()["code"] == "OIDC_USER_NOT_ALLOWED"


def test_oidc_unverified_email_does_not_link(
    client: TestClient, engine: Engine, oidc: FakeOidcProvider
) -> None:
    _user(engine, "sso@example.com", Role.ADMIN)
    oidc.identity = OidcIdentity("attacker", "sso@example.com", email_verified=False)
    assert _oidc_login(client).status_code == 403


def test_oidc_auto_provisions_with_configured_role(
    client: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OCM_OIDC_AUTO_PROVISION_ROLE", "Viewer")
    get_settings.cache_clear()
    try:
        response = _oidc_login(client)
    finally:
        get_settings.cache_clear()
    assert response.status_code == 200, response.text
    with Session(engine) as session:
        user = session.scalars(select(User).where(User.oidc_sub == "sub-1")).one()
    assert user.role is Role.VIEWER and user.password_hash is None


def test_oidc_callback_rejects_tampered_state(client: TestClient) -> None:
    start = client.post("/auth/oidc/start").json()
    response = client.post(
        "/auth/oidc/callback",
        json={"code": "abc", "state": "other", "state_token": start["state_token"]},
    )
    assert response.status_code == 400
    assert response.json()["code"] == "OIDC_STATE_INVALID"


def test_oidc_not_configured_is_404(app: FastAPI, client: TestClient) -> None:
    app.dependency_overrides[get_oidc_provider] = lambda: None
    assert client.post("/auth/oidc/start").json()["code"] == "OIDC_NOT_CONFIGURED"


# DiscoveryOidcProvider against an in-process IdP -----------------------------------------

ISSUER = "https://idp.test"
CLIENT_ID = "ocm-client"


class FakeIdp:
    def __init__(self) -> None:
        self.key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        self.claims: dict[str, Any] = {}
        self.token_form: dict[str, list[str]] = {}

    def id_token(self, **overrides: Any) -> str:
        now = datetime.now(UTC)
        claims = {
            "iss": ISSUER,
            "aud": CLIENT_ID,
            "sub": "user-123",
            "email": "sso@example.com",
            "email_verified": True,
            "nonce": "n-1",
            "iat": now,
            "exp": now + timedelta(minutes=5),
            **overrides,
        }
        return jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": "k1"})

    def handler(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/.well-known/openid-configuration":
            return httpx.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": f"{ISSUER}/authorize",
                    "token_endpoint": f"{ISSUER}/token",
                    "jwks_uri": f"{ISSUER}/jwks",
                },
            )
        if request.url.path == "/jwks":
            jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(self.key.public_key()))
            return httpx.Response(200, json={"keys": [{**jwk, "kid": "k1", "use": "sig"}]})
        if request.url.path == "/token":
            self.token_form = parse_qs(request.content.decode())
            return httpx.Response(200, json={"id_token": self.id_token(**self.claims)})
        return httpx.Response(404)


@pytest.fixture
def idp() -> FakeIdp:
    return FakeIdp()


def _provider(idp: FakeIdp) -> DiscoveryOidcProvider:
    return DiscoveryOidcProvider(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        redirect_uri="https://ocm.test/callback",
        http=httpx.Client(transport=httpx.MockTransport(idp.handler)),
    )


def test_discovery_provider_builds_pkce_authorization_url(idp: FakeIdp) -> None:
    url = urlparse(_provider(idp).authorization_url(state="s", nonce="n", code_challenge="c"))
    query = parse_qs(url.query)
    assert f"{url.scheme}://{url.netloc}{url.path}" == f"{ISSUER}/authorize"
    assert query["code_challenge_method"] == ["S256"]
    assert query["state"] == ["s"] and query["nonce"] == ["n"] and query["client_id"] == [CLIENT_ID]


def test_discovery_provider_validates_id_token(idp: FakeIdp) -> None:
    identity = _provider(idp).exchange_code(code="code-1", code_verifier="v" * 43, nonce="n-1")
    assert identity == OidcIdentity("user-123", "sso@example.com", email_verified=True)
    assert idp.token_form["code_verifier"] == ["v" * 43]
    assert idp.token_form["grant_type"] == ["authorization_code"]


@pytest.mark.parametrize(
    "overrides",
    [
        {"nonce": "other"},
        {"aud": "someone-else"},
        {"iss": "https://evil.test"},
        {"exp": datetime.now(UTC) - timedelta(hours=1)},
    ],
)
def test_discovery_provider_rejects_bad_id_token(idp: FakeIdp, overrides: dict[str, Any]) -> None:
    idp.claims = overrides
    with pytest.raises(OidcError):
        _provider(idp).exchange_code(code="code-1", code_verifier="v" * 43, nonce="n-1")


def test_discovery_provider_rejects_token_signed_by_other_key(idp: FakeIdp) -> None:
    forger = FakeIdp()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/token":
            return httpx.Response(200, json={"id_token": forger.id_token()})
        return idp.handler(request)

    provider = DiscoveryOidcProvider(
        issuer=ISSUER,
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        redirect_uri="https://ocm.test/callback",
        http=httpx.Client(transport=httpx.MockTransport(handler)),
    )
    with pytest.raises(OidcError):
        provider.exchange_code(code="c", code_verifier="v" * 43, nonce="n-1")
