"""``/api/v1/plugins``: Admin-only install, list and uninstall (task 11.2, Req 4.2, 4.4-4.6)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.api.plugins import get_plugin_installer
from ocm.auth.rbac import Role
from ocm.db import AuditEntry, Plugin
from ocm.plugins.bundle import build_bundle_zip
from ocm.plugins.evaluation import unsigned_confirmation_phrase
from ocm.plugins.installer import PluginInstaller
from tests.api_harness import API, Env, build_env
from tests.plugin_fixtures import make_plugin, unzip_pip_runner

ZIP = {"Content-Type": "application/zip"}


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    with build_env(tmp_path) as built:
        installer = PluginInstaller(tmp_path / "plugins", pip=unzip_pip_runner())
        built.app.dependency_overrides[get_plugin_installer] = lambda: installer
        yield built


def test_admin_installs_lists_and_uninstalls_a_plugin(env: Env) -> None:
    h = {**env.headers(Role.ADMIN), **ZIP}
    plugin = make_plugin()
    created = env.client.post(f"{API}/plugins", content=plugin.zip(), headers=h)
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["name"] == plugin.manifest.name and body["signature_status"] == "verified"
    assert body["connector_type"] == plugin.connector_type
    assert body["operations"] == list(plugin.manifest.operations)

    listed = env.client.get(f"{API}/plugins", headers=h).json()
    assert listed["total"] == 1 and [p["id"] for p in listed["items"]] == [body["id"]]

    removed = env.client.delete(f"{API}/plugins/{body['id']}", headers=h)
    assert removed.status_code == 204
    assert env.client.get(f"{API}/plugins", headers=h).json()["total"] == 0
    missing = env.client.delete(f"{API}/plugins/{body['id']}", headers=h)
    assert missing.status_code == 404 and missing.json()["code"] == "PLUGIN_NOT_FOUND"
    assert [a for a in env.audit_actions() if a.startswith("plugin.")] == [
        "plugin.installed",
        "plugin.uninstalled",
    ]


def test_refused_install_shows_the_failure_and_writes_nothing(env: Env) -> None:
    h = {**env.headers(Role.ADMIN), **ZIP}
    plugin = make_plugin()
    tampered = plugin.files()
    tampered[plugin.wheel_name] = plugin.wheel + b"\0"
    response = env.client.post(f"{API}/plugins", content=build_bundle_zip(tampered), headers=h)
    assert response.status_code == 422
    assert response.json()["code"] == "PLUGIN_SIGNATURE_INVALID"
    assert "SHA-256" in response.json()["details"]["reason"]

    bad = env.client.post(f"{API}/plugins", content=b"not a zip", headers=h)
    assert bad.status_code == 400 and bad.json()["code"] == "PLUGIN_BUNDLE_INVALID"
    with Session(env.engine) as session:
        assert session.scalars(select(Plugin)).all() == []
        assert not session.scalars(
            select(AuditEntry).where(AuditEntry.action.like("plugin.%"))
        ).all()


def test_unsigned_install_needs_allow_unsigned_and_confirmation(env: Env) -> None:
    h = {**env.headers(Role.ADMIN), **ZIP}
    plugin = make_plugin(signed=False)
    url = f"{API}/plugins"
    refused = env.client.post(url, content=plugin.zip(), headers=h, params={"allow_unsigned": True})
    assert refused.status_code == 422
    assert refused.json()["code"] == "PLUGIN_UNSIGNED_NOT_CONFIRMED"

    phrase = unsigned_confirmation_phrase(plugin.manifest.name)
    params = {"allow_unsigned": "true", "confirmation": phrase}
    created = env.client.post(url, content=plugin.zip(), headers=h, params=params)
    assert created.status_code == 201, created.text
    assert created.json()["signature_status"] == "unsigned"
    with Session(env.engine) as session:
        entry = session.scalars(
            select(AuditEntry).where(AuditEntry.action == "plugin.installed")
        ).one()
    assert entry.details_json["unsigned_confirmation"] == phrase


@pytest.mark.parametrize("role", [Role.OPERATOR, Role.VIEWER])
def test_plugin_routes_are_admin_only(env: Env, role: Role) -> None:
    h = {**env.headers(role), **ZIP}
    assert env.client.get(f"{API}/plugins", headers=h).status_code == 403
    assert (
        env.client.post(f"{API}/plugins", content=make_plugin().zip(), headers=h).status_code == 403
    )
    deleted = env.client.delete(f"{API}/plugins/00000000-0000-0000-0000-000000000000", headers=h)
    assert deleted.status_code == 403


def test_registry(env: Env, monkeypatch: pytest.MonkeyPatch) -> None:
    import hashlib
    import json

    import httpx
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    from ocm.plugins import catalog
    from ocm.plugins.settings import PluginSettings
    from ocm.plugins.signature import minisign_public_key, minisign_sign

    plugin = make_plugin()
    bundle = plugin.zip()
    digest = hashlib.sha256(bundle).hexdigest()
    url = "https://registry.example/index.json"
    key = Ed25519PrivateKey.generate()
    kid = b"12345678"
    entry = {
        k: getattr(plugin.manifest, k)
        for k in ("name", "version", "author", "license", "platform_compat", "operations")
    }
    raw = json.dumps(
        {
            "entries": [
                dict(entry, bundle_url=url + ".zip", signature_url=url + ".sig", sha256=digest)
            ]
        }
    ).encode()
    files = {url: raw, url + ".minisig": minisign_sign(key, kid, raw), url + ".zip": bundle}
    settings = PluginSettings(registry_url=url, registry_public_key=minisign_public_key(key, kid))
    monkeypatch.setattr(catalog, "get_plugin_settings", lambda: settings)

    def download(client: httpx.Client, address: str, limit: int) -> bytes:
        return files[address]

    monkeypatch.setattr(catalog, "_download", download)
    path = f"{API}/plugins/registry"
    headers = env.headers(Role.ADMIN)
    assert env.client.get(path, headers=headers).json()["entries"][0]["sha256"] == digest
    install = f"{API}/plugins?registry_sha256={digest}"
    files[url + ".zip"] = b"bad"
    assert env.client.post(install, headers=headers).status_code == 502
    files[url + ".zip"] = bundle
    assert env.client.post(install, headers=headers).status_code == 201
    files[url] += b" "
    assert env.client.get(path, headers=headers).status_code == 502
