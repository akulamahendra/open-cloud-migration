"""Integration: an installed plugin is applied after a worker restart (task 11.4, Req 4.6).

The plugin is a real wheel installed with pip by :class:`PluginInstaller` into a temporary
plugins directory and recorded in a SQLite database. Each "worker restart" is a fresh Python
interpreter that imports ``ocm.celery_app`` (which connects the plugin loader) and sends
Celery's ``worker_init`` signal, the same hook a real worker fires at start. The child then
reports what ``connector_registry`` holds and uses the loaded connector.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import io
import json
import os
import subprocess
import sys
import uuid
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

from ocm.db import DEFAULT_TENANT_ID, Base, Plugin, Tenant
from ocm.plugins.installer import BUNDLE_DIR, PluginInstaller, subprocess_pip_runner
from ocm.plugins.signature import minisign_public_key, minisign_sign
from ocm_connector_sdk.interface import INTERFACE_VERSION
from tests.plugin_fixtures import PluginFiles, build_wheel, make_plugin, unzip_pip_runner

ACTOR = "admin@example.com"
CONTENT = b"hello from a hot-loaded plugin"
RESULT_PREFIX = "OCM-WORKER-RESULT "

# Runs in the restarted worker. argv: connector type, a scratch root for the connector.
WORKER_SCRIPT = f"""
import asyncio, json, sys

from celery.signals import worker_init

import ocm.celery_app  # noqa: F401 - connects the plugin loader to worker_init
from ocm.plugins.registry import connector_registry

connector_type, root = sys.argv[1], sys.argv[2]
worker_init.send(sender=None)
out = {{"types": connector_registry.types(), "modules": sorted(sys.modules)}}
entry = connector_registry.get(connector_type)
if entry is not None:
    from ocm_connector_sdk.interface import ItemMeta, ItemType, Scope, WriteOptions

    connector = entry.connector_class(root)

    async def chunks():
        yield {CONTENT!r}

    async def use():
        meta = ItemMeta(
            source_id="/hello.txt", name="hello.txt", path="/hello.txt",
            type=ItemType.FILE, size={len(CONTENT)},
        )
        written = await connector.write(connector.root, meta, chunks(), WriteOptions())
        listed = [m async for m in connector.enumerate(Scope())]
        return written, listed

    written, listed = asyncio.run(use())
    out.update(
        plugin=entry.plugin_name,
        version=entry.plugin_version,
        kind=entry.kind,
        module=entry.connector_class.__module__,
        action=written.action,
        hash=written.hash,
        listed=[(m.path, m.size, m.hash) for m in listed],
    )
print({RESULT_PREFIX!r} + json.dumps(out), flush=True)
"""


@dataclasses.dataclass
class WorkerRun:
    result: dict[str, Any]
    output: str  # everything the worker printed, logs included


def _record_hash(content: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=")
    return "sha256=" + digest.decode("ascii")


def _working_wheel(dist_name: str, version: str, module: str, connector_type: str) -> bytes:
    """A wheel whose connector is usable: it extends the SDK's reference local connector."""
    source = (
        "from ocm_connector_sdk.local import LocalFolderConnector\n\n\n"
        "class ExampleConnector(LocalFolderConnector):\n"
        f"    interface_version = {INTERFACE_VERSION!r}\n"
        "    kind = 'storage'\n"
    )
    info = f"{dist_name.replace('-', '_')}-{version}.dist-info"
    files = {
        f"{module}/__init__.py": source.encode(),
        f"{info}/METADATA": (
            f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n"
        ).encode(),
        f"{info}/WHEEL": (
            b"Wheel-Version: 1.0\nGenerator: ocm-tests\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        f"{info}/entry_points.txt": (
            f"[ocm.connectors]\n{connector_type} = {module}:ExampleConnector\n"
        ).encode(),
    }
    record = "".join(f"{p},{_record_hash(c)},{len(c)}\n" for p, c in files.items())
    record += f"{info}/RECORD,,\n"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as wheel:
        for path, content in files.items():
            wheel.writestr(path, content)
        wheel.writestr(f"{info}/RECORD", record)
    return buffer.getvalue()


def _working_plugin() -> PluginFiles:
    """A signed plugin bundle around :func:`_working_wheel`."""
    base = make_plugin()
    manifest = base.manifest
    wheel = _working_wheel(manifest.name, manifest.version, base.module, base.connector_type)
    key, key_id = Ed25519PrivateKey.generate(), uuid.uuid4().bytes[:8]
    signature = dataclasses.replace(
        manifest.signature,
        artifact_sha256=hashlib.sha256(wheel).hexdigest(),
        public_key=minisign_public_key(key, key_id),
    )
    return dataclasses.replace(
        base, wheel=wheel, signature=minisign_sign(key, key_id, wheel), key=key
    ).with_manifest(signature=signature)


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite:///{(tmp_path / 'worker.db').as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Tenant(id=DEFAULT_TENANT_ID, name="Default", slug="default"))
        session.commit()
    yield engine
    engine.dispose()


def _install(engine: Engine, installer: PluginInstaller, plugin: PluginFiles) -> Plugin:
    with Session(engine, expire_on_commit=False) as session:
        row = installer.install(session, plugin.bundle(), actor=ACTOR)
        session.commit()
        return row


def _restart_worker(
    engine: Engine,
    plugins_dir: Path,
    tmp_path: Path,
    connector_type: str,
    *,
    extra_path: Path | None = None,
) -> WorkerRun:
    """Start a fresh interpreter against the same database and plugins dir."""
    secrets_dir = tmp_path / "secrets"  # empty: no secret files are read
    secrets_dir.mkdir(exist_ok=True)
    root = tmp_path / f"connector-root-{uuid.uuid4().hex[:6]}"
    root.mkdir()
    env = {
        **os.environ,
        "OCM_DATABASE_URL": engine.url.render_as_string(hide_password=False),
        "OCM_PLUGINS_DIR": str(plugins_dir),
        "OCM_SECRETS_DIR": str(secrets_dir),
        "OCM_BACKUP_ENABLED": "false",
    }
    if extra_path is not None:
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (str(extra_path), os.environ.get("PYTHONPATH")) if p
        )
    completed = subprocess.run(  # noqa: S603 - fixed interpreter and script, no shell
        [sys.executable, "-c", WORKER_SCRIPT, connector_type, str(root)],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
        env=env,
        cwd=tmp_path,
    )
    output = completed.stdout + completed.stderr
    assert completed.returncode == 0, output
    lines = [line for line in completed.stdout.splitlines() if line.startswith(RESULT_PREFIX)]
    assert len(lines) == 1, output
    result: dict[str, Any] = json.loads(lines[0][len(RESULT_PREFIX) :])
    return WorkerRun(result, output)


def test_installed_plugin_is_applied_after_a_worker_restart(engine: Engine, tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    installer = PluginInstaller(plugins_dir, pip=subprocess_pip_runner(timeout=300))
    plugin = _working_plugin()

    # A worker that started before the install does not know the type.
    before = _restart_worker(engine, plugins_dir, tmp_path, plugin.connector_type)
    assert plugin.connector_type not in before.result["types"]

    row = _install(engine, installer, plugin)
    assert row.signature_status == "verified"
    assert (installer.path_of(row.install_path) / "site" / plugin.module).is_dir()

    after = _restart_worker(engine, plugins_dir, tmp_path, plugin.connector_type)
    result = after.result
    assert result["types"] == [plugin.connector_type], after.output
    assert (result["plugin"], result["version"], result["kind"]) == (
        plugin.manifest.name,
        plugin.manifest.version,
        "storage",
    )
    assert result["module"] == plugin.module
    # The loaded connector works: it wrote the file and enumerates it back.
    digest = hashlib.sha256(CONTENT).hexdigest()
    assert (result["action"], result["hash"]) == ("created", digest)
    assert result["listed"] == [["/hello.txt", len(CONTENT), digest]]


def test_restart_rejects_a_tampered_stored_bundle(engine: Engine, tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    installer = PluginInstaller(plugins_dir, pip=unzip_pip_runner())
    plugin = _working_plugin()
    row = _install(engine, installer, plugin)
    stored = installer.path_of(row.install_path) / BUNDLE_DIR / plugin.wheel_name
    stored.write_bytes(plugin.wheel + b"\0")

    run = _restart_worker(engine, plugins_dir, tmp_path, plugin.connector_type)
    assert run.result["types"] == [], run.output
    # Rejected before anything was imported from the plugin.
    assert plugin.module not in run.result["modules"]
    assert "plugin_rejected" in run.output and "SHA-256" in run.output
    with Session(engine) as session:  # the record is kept; only loading is refused
        assert session.scalars(select(Plugin.name)).all() == [plugin.manifest.name]


def test_restart_rejects_an_unrecorded_entry_point(engine: Engine, tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    installer = PluginInstaller(plugins_dir, pip=unzip_pip_runner())
    plugin = _working_plugin()
    _install(engine, installer, plugin)
    # A package with an ocm.connectors entry point that is on sys.path but was never
    # installed through the PluginInstaller, so it has no plugins row.
    stray_dir = tmp_path / "stray"
    stray_module = f"ocm_stray_{uuid.uuid4().hex[:8]}"
    _, stray_wheel = build_wheel("ocm-stray", "1.0.0", stray_module, "stray")
    with zipfile.ZipFile(io.BytesIO(stray_wheel)) as archive:
        archive.extractall(stray_dir)

    run = _restart_worker(
        engine, plugins_dir, tmp_path, plugin.connector_type, extra_path=stray_dir
    )
    assert run.result["types"] == [plugin.connector_type], run.output
    assert stray_module not in run.result["modules"]
    assert "entry point stray" in run.output
    assert "was not installed through the PluginInstaller" in run.output
    # The recorded plugin next to it still loads and works.
    assert run.result["action"] == "created"
