"""``/api/v1/setup``: first-run setup wizard routes (task 8.1, Req 27.6, 26.1).

Runs the real app against SQLite with the session, token signer, and Credential_Store
replaced through dependency overrides.
"""

from __future__ import annotations

import secrets
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

from ocm.api.deps import get_credential_store_provider
from ocm.api.setup import settings_credential_id
from ocm.auth.dependencies import get_oidc_provider, get_token_signer
from ocm.auth.rbac import Role
from ocm.auth.service import create_local_user
from ocm.auth.tokens import TokenSigner
from ocm.credential_store import CredentialStore, generate_key
from ocm.db import DEFAULT_TENANT_ID, AuditEntry, Base, Tenant
from ocm.db.models import Credential, User
from ocm.db.session import get_session
from ocm.main import create_app

SETUP = "/api/v1/setup"
PASSWORD = "correct horse battery staple"  # noqa: S105 - test fixture
SMTP_PASSWORD = "smtp-very-secret-value"  # noqa: S105 - test fixture
LLM_KEY = "sk-very-secret-llm-key"


@dataclass
class Env:
    client: TestClient
    engine: Engine
    signer: TokenSigner

    def headers(self, role: Role) -> dict[str, str]:
        with Session(self.engine) as session:
            user = create_local_user(
                session,
                email=f"{role.value}-{secrets.token_hex(4)}@example.com",
                password=PASSWORD,
                role=role,
                actor="test",
            )
            session.commit()
            token = self.signer.issue_session(user.id, DEFAULT_TENANT_ID, "password")[0]
        return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'setup.db').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Tenant(id=DEFAULT_TENANT_ID, name="Default", slug="default"))
        session.commit()
    app = create_app()

    def session_override() -> Iterator[Session]:
        with Session(engine, expire_on_commit=False) as session:
            try:
                yield session
                session.commit()
            except BaseException:
                session.rollback()
                raise

    signer = TokenSigner(secrets.token_bytes(32))
    credentials = CredentialStore(generate_key())
    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_token_signer] = lambda: signer
    app.dependency_overrides[get_oidc_provider] = lambda: None
    app.dependency_overrides[get_credential_store_provider] = lambda: lambda: credentials
    with TestClient(app) as client:
        yield Env(client, engine, signer)
    engine.dispose()


def _settings(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "tls": {"mode": "acme", "hostname": "ocm.example.com", "acme_email": "ops@example.com"},
        "notifications": {
            "email_enabled": True,
            "smtp_host": "smtp.example.com",
            "smtp_password": SMTP_PASSWORD,
            "from_address": "ocm@example.com",
            "recipients": ["ops@example.com"],
            "webhook_enabled": True,
            "webhook_url": "https://hooks.example.com/ocm",
        },
        "llm": {
            "enabled": True,
            "provider": "openai",
            "model": "gpt-4o-mini",
            "api_key": LLM_KEY,
            "external_confirmed": True,
        },
    }
    body.update(overrides)
    return body


def test_fresh_install_needs_an_admin(env: Env) -> None:
    response = env.client.get(f"{SETUP}/status")
    assert response.status_code == 200
    assert response.json() == {"needs_admin": True, "settings_configured": False}


def test_first_admin_is_created_once_and_gets_a_session(env: Env) -> None:
    response = env.client.post(
        f"{SETUP}/admin", json={"email": "Admin@Example.com", "password": PASSWORD}
    )
    assert response.status_code == 201, response.text
    token = response.json()["access_token"]

    me = env.client.get("/auth/me", headers={"Authorization": f"Bearer {token}"})
    assert me.status_code == 200
    assert me.json()["role"] == Role.ADMIN.value
    assert me.json()["email"] == "admin@example.com"
    assert env.client.get(f"{SETUP}/status").json()["needs_admin"] is False

    again = env.client.post(
        f"{SETUP}/admin", json={"email": "second@example.com", "password": PASSWORD}
    )
    assert again.status_code == 409
    assert again.json()["code"] == "SETUP_COMPLETE"
    with Session(env.engine) as session:
        assert session.scalar(select(User.email).where(User.role == Role.ADMIN)) == (
            "admin@example.com"
        )
        assert len(session.scalars(select(User)).all()) == 1


def test_first_admin_rejects_a_short_password(env: Env) -> None:
    response = env.client.post(
        f"{SETUP}/admin", json={"email": "admin@example.com", "password": "short"}
    )
    assert response.status_code == 422
    assert env.client.get(f"{SETUP}/status").json()["needs_admin"] is True


@pytest.mark.parametrize("role", [Role.OPERATOR, Role.VIEWER])
def test_settings_need_an_admin(env: Env, role: Role) -> None:
    headers = env.headers(role)
    assert env.client.get(f"{SETUP}/settings", headers=headers).status_code == 403
    assert env.client.put(f"{SETUP}/settings", json=_settings(), headers=headers).status_code == (
        403
    )
    assert env.client.put(f"{SETUP}/settings", json=_settings()).status_code == 401


def test_admin_saves_settings_sealed_and_redacted(env: Env) -> None:
    headers = env.headers(Role.ADMIN)
    before = env.client.get(f"{SETUP}/settings", headers=headers)
    assert before.status_code == 200
    assert before.json()["configured"] is False

    saved = env.client.put(f"{SETUP}/settings", json=_settings(), headers=headers)
    assert saved.status_code == 200, saved.text
    body = saved.json()
    assert body["configured"] is True
    assert body["notifications"]["has_smtp_password"] is True
    assert body["llm"]["has_api_key"] is True
    assert SMTP_PASSWORD not in saved.text
    assert LLM_KEY not in saved.text
    assert env.client.get(f"{SETUP}/status").json()["settings_configured"] is True

    with Session(env.engine) as session:
        row = session.get(Credential, settings_credential_id(DEFAULT_TENANT_ID))
        assert row is not None
        assert SMTP_PASSWORD.encode() not in row.ciphertext
        actions = list(session.scalars(select(AuditEntry.action)))
        details = session.scalars(
            select(AuditEntry.details_json).where(AuditEntry.action == "settings.updated")
        ).one()
    assert "settings.updated" in actions
    assert SMTP_PASSWORD not in str(details) and LLM_KEY not in str(details)


def test_empty_secret_keeps_the_stored_value(env: Env) -> None:
    headers = env.headers(Role.ADMIN)
    assert env.client.put(f"{SETUP}/settings", json=_settings(), headers=headers).status_code == (
        200
    )
    update = _settings()
    update["notifications"]["smtp_password"] = None
    update["llm"]["api_key"] = ""
    update["llm"]["model"] = "gpt-4.1"
    response = env.client.put(f"{SETUP}/settings", json=update, headers=headers)
    assert response.status_code == 200, response.text
    current = env.client.get(f"{SETUP}/settings", headers=headers).json()
    assert current["notifications"]["has_smtp_password"] is True
    assert current["llm"]["has_api_key"] is True
    assert current["llm"]["model"] == "gpt-4.1"


@pytest.mark.parametrize(
    "overrides",
    [
        {"tls": {"mode": "acme", "hostname": "ocm.example.com"}},
        {"tls": {"mode": "provided", "hostname": "ocm.example.com"}},
        {"notifications": {"webhook_enabled": True}},
        {"llm": {"enabled": True, "provider": "anthropic", "api_key": "k"}},
        {"llm": {"enabled": True, "provider": "openai", "external_confirmed": True}},
        {"tls": {"mode": "self_signed", "unknown": 1}},
    ],
)
def test_invalid_settings_are_rejected(env: Env, overrides: dict[str, Any]) -> None:
    headers = env.headers(Role.ADMIN)
    response = env.client.put(f"{SETUP}/settings", json=_settings(**overrides), headers=headers)
    assert response.status_code == 422
    assert env.client.get(f"{SETUP}/status").json()["settings_configured"] is False


def test_local_llm_needs_no_confirmation(env: Env) -> None:
    headers = env.headers(Role.ADMIN)
    body = _settings(llm={"enabled": True, "provider": "ollama"}, tls={"mode": "self_signed"})
    response = env.client.put(f"{SETUP}/settings", json=body, headers=headers)
    assert response.status_code == 200, response.text
    assert response.json()["llm"]["provider"] == "ollama"


def test_first_admin_requires_the_setup_token_when_configured(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pydantic import SecretStr

    from ocm.config import get_settings
    from tests.api_harness import build_env

    monkeypatch.setattr(get_settings(), "setup_token", SecretStr("s3tup-token-value"))
    with build_env(tmp_path) as env:
        body = {"email": "first@example.com", "password": "correct horse battery staple"}
        for token in (None, "wrong"):
            denied = env.client.post("/api/v1/setup/admin", json={**body, "setup_token": token})
            assert denied.status_code == 403
            assert denied.json()["code"] == "SETUP_TOKEN_INVALID"
        ok = env.client.post(
            "/api/v1/setup/admin", json={**body, "setup_token": "s3tup-token-value"}
        )
        assert ok.status_code == 201, ok.text
