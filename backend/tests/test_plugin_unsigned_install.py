"""Unsigned plugin installs need allow_unsigned and the exact phrase (task 11.4, Req 4.5).

Covered at both levels: :class:`PluginInstaller` directly against SQLite, and
``POST /api/v1/plugins`` through the real app. A refused attempt writes no ``plugins`` row and
no Audit_Log entry; an accepted one records the confirmation in ``plugin.installed``.
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

from ocm.api.plugins import get_plugin_installer
from ocm.auth.rbac import Role
from ocm.db import DEFAULT_TENANT_ID, AuditEntry, Base, Plugin, Tenant
from ocm.errors import AppError
from ocm.plugins.evaluation import unsigned_confirmation_phrase
from ocm.plugins.installer import PluginInstaller
from tests.api_harness import API, Env, build_env
from tests.plugin_fixtures import PluginFiles, make_plugin, unzip_pip_runner

ACTOR = "admin@example.com"
ZIP = {"Content-Type": "application/zip"}
URL = f"{API}/plugins"


def _bad_confirmations(name: str) -> list[dict[str, Any]]:
    """Every way an unsigned install must be refused for the plugin ``name``."""
    phrase = unsigned_confirmation_phrase(name)
    return [
        {},  # no flag, no phrase
        {"confirmation": phrase},  # the phrase without the flag
        {"allow_unsigned": True},  # the flag without a phrase
        {"allow_unsigned": True, "confirmation": ""},
        {"allow_unsigned": True, "confirmation": "yes"},
        {"allow_unsigned": True, "confirmation": phrase.upper()},
        {"allow_unsigned": True, "confirmation": phrase.capitalize()},
        {"allow_unsigned": True, "confirmation": f" {phrase} "},
        {"allow_unsigned": True, "confirmation": unsigned_confirmation_phrase("other-plugin")},
    ]


def _plugin_rows(engine: Engine) -> list[Plugin]:
    with Session(engine) as session:
        return list(session.scalars(select(Plugin)))


def _plugin_audit(engine: Engine) -> list[AuditEntry]:
    with Session(engine) as session:
        return list(
            session.scalars(
                select(AuditEntry).where(AuditEntry.action.like("plugin.%")).order_by(AuditEntry.id)
            )
        )


# ----- installer --------------------------------------------------------------------------


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite:///{(tmp_path / 'unsigned.db').as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Tenant(id=DEFAULT_TENANT_ID, name="Default", slug="default"))
        session.commit()
    yield engine
    engine.dispose()


@pytest.fixture
def installer(tmp_path: Path) -> PluginInstaller:
    return PluginInstaller(tmp_path / "plugins", pip=unzip_pip_runner())


@pytest.fixture
def unsigned() -> PluginFiles:
    return make_plugin(signed=False)


def _install(
    engine: Engine, installer: PluginInstaller, plugin: PluginFiles, **kwargs: Any
) -> Plugin:
    with Session(engine, expire_on_commit=False) as session:
        row = installer.install(session, plugin.bundle(), actor=ACTOR, **kwargs)
        session.commit()
        return row


def test_installer_refuses_unconfirmed_unsigned_installs(
    engine: Engine, installer: PluginInstaller, unsigned: PluginFiles
) -> None:
    phrase = unsigned_confirmation_phrase(unsigned.manifest.name)
    for kwargs in _bad_confirmations(unsigned.manifest.name):
        with Session(engine) as session, pytest.raises(AppError) as caught:
            installer.install(session, unsigned.bundle(), actor=ACTOR, **kwargs)
        error = caught.value
        assert error.code == "PLUGIN_UNSIGNED_NOT_CONFIRMED", kwargs
        assert error.status_code == 422
        # The refusal tells the Administrator what to type.
        assert phrase in str(error.details["reason"])
    assert _plugin_rows(engine) == []
    assert _plugin_audit(engine) == []
    staged = installer.plugins_dir
    assert not staged.exists() or [p for p in staged.rglob("*") if p.is_file()] == []


def test_installer_installs_with_the_exact_phrase_and_audits_it(
    engine: Engine, installer: PluginInstaller, unsigned: PluginFiles
) -> None:
    phrase = unsigned_confirmation_phrase(unsigned.manifest.name)
    assert phrase == f"install unsigned plugin {unsigned.manifest.name}"
    row = _install(engine, installer, unsigned, allow_unsigned=True, confirmation=phrase)

    assert row.signature_status == "unsigned" and row.signature_method == "none"
    assert [r.name for r in _plugin_rows(engine)] == [unsigned.manifest.name]
    (entry,) = _plugin_audit(engine)
    assert entry.action == "plugin.installed" and entry.actor == ACTOR
    assert entry.details_json["plugin_id"] == str(row.id)
    assert entry.details_json["signature_status"] == "unsigned"
    assert entry.details_json["allow_unsigned"] is True
    assert entry.details_json["unsigned_confirmation"] == phrase


def test_allow_unsigned_does_not_mark_a_signed_install_as_confirmed(
    engine: Engine, installer: PluginInstaller
) -> None:
    signed = make_plugin()
    phrase = unsigned_confirmation_phrase(signed.manifest.name)
    row = _install(engine, installer, signed, allow_unsigned=True, confirmation=phrase)
    assert row.signature_status == "verified"
    (entry,) = _plugin_audit(engine)
    assert "allow_unsigned" not in entry.details_json
    assert "unsigned_confirmation" not in entry.details_json


# ----- API --------------------------------------------------------------------------------


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    with build_env(tmp_path) as built:
        installer = PluginInstaller(tmp_path / "plugins", pip=unzip_pip_runner())
        built.app.dependency_overrides[get_plugin_installer] = lambda: installer
        yield built


def _query(kwargs: dict[str, Any]) -> dict[str, str]:
    return {k: str(v).lower() if isinstance(v, bool) else v for k, v in kwargs.items()}


def test_api_refuses_unconfirmed_unsigned_installs_with_the_reason(
    env: Env, unsigned: PluginFiles
) -> None:
    h = {**env.headers(Role.ADMIN), **ZIP}
    phrase = unsigned_confirmation_phrase(unsigned.manifest.name)
    for kwargs in _bad_confirmations(unsigned.manifest.name):
        response = env.client.post(URL, content=unsigned.zip(), headers=h, params=_query(kwargs))
        assert response.status_code == 422, (kwargs, response.text)
        body = response.json()
        assert body["code"] == "PLUGIN_UNSIGNED_NOT_CONFIRMED"
        assert phrase in body["details"]["reason"]
    assert _plugin_rows(env.engine) == []
    assert _plugin_audit(env.engine) == []
    assert env.client.get(URL, headers=h).json()["total"] == 0


def test_api_installs_with_the_exact_phrase_and_audits_it(env: Env, unsigned: PluginFiles) -> None:
    h = {**env.headers(Role.ADMIN), **ZIP}
    phrase = unsigned_confirmation_phrase(unsigned.manifest.name)
    params = {"allow_unsigned": "true", "confirmation": phrase}
    created = env.client.post(URL, content=unsigned.zip(), headers=h, params=params)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["signature_status"] == "unsigned" and body["name"] == unsigned.manifest.name

    (row,) = _plugin_rows(env.engine)
    assert str(row.id) == body["id"]
    (entry,) = _plugin_audit(env.engine)
    assert entry.action == "plugin.installed"
    assert entry.details_json["allow_unsigned"] is True
    assert entry.details_json["unsigned_confirmation"] == phrase


@pytest.mark.parametrize("role", [Role.OPERATOR, Role.VIEWER])
def test_api_unsigned_install_is_admin_only(env: Env, unsigned: PluginFiles, role: Role) -> None:
    h = {**env.headers(role), **ZIP}
    phrase = unsigned_confirmation_phrase(unsigned.manifest.name)
    params = {"allow_unsigned": "true", "confirmation": phrase}
    response = env.client.post(URL, content=unsigned.zip(), headers=h, params=params)
    assert response.status_code == 403
    assert _plugin_rows(env.engine) == []
    assert _plugin_audit(env.engine) == []
