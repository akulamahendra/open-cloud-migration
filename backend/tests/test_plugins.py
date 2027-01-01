"""PluginInstaller, checks, signatures and worker discovery (task 11.2, Req 4.2, 4.4-4.6)."""

from __future__ import annotations

import dataclasses
import hashlib
import io
import sys
import zipfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.db import DEFAULT_TENANT_ID, AuditEntry, Base, ConnectorInstance, Plugin, Tenant
from ocm.errors import AppError
from ocm.plugins import worker
from ocm.plugins.bundle import BundleError, PluginBundle, build_bundle_zip
from ocm.plugins.checks import check_conformance, compatibility, platform_compatibility
from ocm.plugins.discovery import InstalledPlugin, discover_plugins
from ocm.plugins.evaluation import unsigned_confirmation_phrase
from ocm.plugins.installer import (
    BUNDLE_DIR,
    PluginInstaller,
    pip_install_args,
    subprocess_pip_runner,
)
from ocm.plugins.registry import ConnectorRegistry
from ocm.plugins.settings import get_plugin_settings
from ocm.plugins.signature import (
    MinisignVerifier,
    SignatureError,
    SigstoreVerifier,
    minisign_public_key,
    minisign_sign,
    verify_signature,
)
from tests.plugin_fixtures import (
    PluginFiles,
    build_wheel,
    make_plugin,
    make_report,
    unzip_pip_runner,
)

ACTOR = "admin@example.com"


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite:///{(tmp_path / 'plugins.db').as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Tenant(id=DEFAULT_TENANT_ID, name="Default", slug="default"))
        session.commit()
    yield engine
    engine.dispose()


@pytest.fixture
def installer(tmp_path: Path) -> PluginInstaller:
    return PluginInstaller(tmp_path / "plugins", pip=unzip_pip_runner())


@pytest.fixture(autouse=True)
def _restore_sys_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "path", list(sys.path))


def _install(
    engine: Engine, installer: PluginInstaller, plugin: PluginFiles, **kwargs: Any
) -> Plugin:
    with Session(engine, expire_on_commit=False) as session:
        row = installer.install(session, plugin.bundle(), actor=ACTOR, **kwargs)
        session.commit()
        return row


def _refusal(
    engine: Engine, installer: PluginInstaller, plugin: PluginFiles, **kwargs: Any
) -> AppError:
    with Session(engine) as session, pytest.raises(AppError) as caught:
        installer.install(session, plugin.bundle(), actor=ACTOR, **kwargs)
    return caught.value


def _nothing_installed(engine: Engine, installer: PluginInstaller) -> None:
    with Session(engine) as session:
        assert session.scalars(select(Plugin)).all() == []
        assert AuditLog(session).count() == 0
    # Only the (empty) staging directory may be left.
    root = installer.plugins_dir
    leftovers = [p for p in root.rglob("*") if p != root / ".staging"] if root.exists() else []
    assert leftovers == []


# ----- pure checks ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("plugin_iv", "platform_iv", "ok"),
    [
        ("1.1.0", "1.1.0", True),
        ("1.0.7", "1.1.0", True),
        ("1.1.9", "1.1.0", True),
        ("1.2.0", "1.1.0", False),
        ("2.0.0", "1.1.0", False),
        ("0.1.0", "1.1.0", False),
        ("1.1", "1.1.0", False),
    ],
)
def test_interface_compatibility(plugin_iv: str, platform_iv: str, ok: bool) -> None:
    result = compatibility(plugin_iv, platform_iv)
    assert result.ok is ok
    assert (result.reason is None) is ok


def test_platform_compat_specifiers() -> None:
    assert platform_compatibility(">=0.1,<1.0", "0.1.0")
    assert not platform_compatibility(">=0.2", "0.1.0")
    assert not platform_compatibility(">=0.1,<1.0", "1.0.0")


def test_conformance_metadata_checks() -> None:
    plugin = make_plugin()
    manifest = plugin.manifest
    assert check_conformance(manifest, plugin.report)
    assert "does not match report_sha256" in str(
        check_conformance(manifest, plugin.report + b" ").reason
    )
    assert not check_conformance(manifest, None)
    assert not check_conformance(dataclasses.replace(manifest, conformance=None), plugin.report)

    failing_report, failing = make_report(failed=2)
    failed = dataclasses.replace(manifest, conformance=failing)
    assert "2 failing" in str(check_conformance(failed, failing_report).reason)

    # The [conformance] counts must agree with the hashed report.
    assert manifest.conformance is not None
    edited = dataclasses.replace(manifest.conformance, passed=99)
    assert not check_conformance(dataclasses.replace(manifest, conformance=edited), plugin.report)

    # A 1.0 suite does not cover a plugin built for interface 1.1.
    old_report, old = make_report(interface_version="1.0.0")
    assert not check_conformance(dataclasses.replace(manifest, conformance=old), old_report)


# ----- signatures -------------------------------------------------------------------------


@pytest.mark.parametrize("prehashed", [True, False])
def test_minisign_signature_verifies_and_detects_tampering(prehashed: bool) -> None:
    key, key_id = Ed25519PrivateKey.generate(), b"\x01" * 8
    data = b"wheel bytes"
    signature = minisign_sign(key, key_id, data, prehashed=prehashed)
    spec = make_plugin().manifest.signature
    spec = dataclasses.replace(spec, public_key=minisign_public_key(key, key_id))
    verifier = MinisignVerifier()
    verifier.verify(data, signature, spec)

    with pytest.raises(SignatureError, match="does not match"):
        verifier.verify(data + b"!", signature, spec)
    other = Ed25519PrivateKey.generate()
    with pytest.raises(SignatureError, match="does not match"):
        verifier.verify(
            data,
            signature,
            dataclasses.replace(spec, public_key=minisign_public_key(other, key_id)),
        )
    with pytest.raises(SignatureError, match="different minisign key"):
        verifier.verify(
            data,
            signature,
            dataclasses.replace(spec, public_key=minisign_public_key(key, b"\x02" * 8)),
        )
    lines = signature.decode().splitlines()
    lines[2] = "trusted comment: edited"
    with pytest.raises(SignatureError, match="trusted comment"):
        verifier.verify(data, "\n".join(lines).encode(), spec)
    with pytest.raises(SignatureError, match="malformed"):
        verifier.verify(data, b"garbage", spec)


@pytest.mark.parametrize("comment", ["\x85", "a\u2028b", "x\x0by\x0cz\x1c\x1d\x1e\u2029"])
def test_minisign_trusted_comment_may_hold_unicode_line_separators(comment: str) -> None:
    # Regression (Property 15 counterexample): str.splitlines() broke the .minisig on these
    # characters, so a valid signature was reported as malformed.
    key, key_id = Ed25519PrivateKey.generate(), b"\x00" * 8
    data = b"\x00"
    spec = dataclasses.replace(
        make_plugin().manifest.signature, public_key=minisign_public_key(key, key_id)
    )
    verifier = MinisignVerifier()
    signature = minisign_sign(key, key_id, data, prehashed=False, trusted_comment=comment)
    verifier.verify(data, signature, spec)
    verifier.verify(data, signature.replace(b"\n", b"\r\n"), spec)  # CRLF line endings

    with pytest.raises(SignatureError, match="does not match"):
        verifier.verify(data + b"!", signature, spec)
    edited = signature.replace(comment.encode(), b"edited")
    with pytest.raises(SignatureError, match="trusted comment"):
        verifier.verify(data, edited, spec)
    with pytest.raises(SignatureError, match="malformed"):
        verifier.verify(data, b"\n".join(signature.split(b"\n")[:3]), spec)


def test_sigstore_refuses_unless_configured() -> None:
    spec = make_plugin().manifest.signature
    with pytest.raises(SignatureError, match="not configured"):
        SigstoreVerifier().verify(b"x", b"bundle", spec)
    seen: list[bytes] = []
    SigstoreVerifier(lambda artifact, _sig, _spec: seen.append(artifact)).verify(b"x", b"b", spec)
    assert seen == [b"x"]


def test_verify_signature_checks_name_and_hash_first() -> None:
    plugin = make_plugin()
    spec = plugin.manifest.signature
    assert verify_signature(spec, plugin.wheel_name, plugin.wheel, plugin.signature)
    assert "SHA-256" in str(
        verify_signature(spec, plugin.wheel_name, plugin.wheel + b"x", plugin.signature).reason
    )
    assert not verify_signature(spec, "other.whl", plugin.wheel, plugin.signature)
    assert not verify_signature(spec, plugin.wheel_name, plugin.wheel, None)
    assert not verify_signature(spec, plugin.wheel_name, plugin.wheel, plugin.signature, {})


# ----- bundle -----------------------------------------------------------------------------


def test_bundle_round_trip_and_layout_checks() -> None:
    plugin = make_plugin()
    bundle = PluginBundle.from_zip(plugin.zip())
    assert bundle.package == plugin.wheel and bundle.signature == plugin.signature
    for bad in (
        {**plugin.files(), "../evil.py": b"x"},
        {**plugin.files(), "notes.txt": b"x"},
        {k: v for k, v in plugin.files().items() if not k.endswith(".whl")},
    ):
        with pytest.raises(BundleError):
            PluginBundle.from_zip(build_bundle_zip(bad))
    with pytest.raises(BundleError, match="not a zip"):
        PluginBundle.from_zip(b"not a zip")


# ----- installer --------------------------------------------------------------------------


def test_signed_plugin_installs_with_record_and_audit(
    engine: Engine, installer: PluginInstaller
) -> None:
    calls: list[list[str]] = []
    installer.pip = unzip_pip_runner(calls)
    plugin = make_plugin()
    row = _install(engine, installer, plugin)

    assert (row.name, row.signature_status, row.connector_type) == (
        plugin.manifest.name,
        "verified",
        plugin.connector_type,
    )
    assert row.package_sha256 == hashlib.sha256(plugin.wheel).hexdigest()
    base = installer.path_of(row.install_path)
    assert (base / "site" / plugin.module / "__init__.py").is_file()
    assert (base / BUNDLE_DIR / plugin.wheel_name).read_bytes() == plugin.wheel
    (args,) = calls
    assert args[:3] == ["install", "--no-deps", "--no-index"]
    with Session(engine) as session:
        (entry,) = session.scalars(select(AuditEntry)).all()
    assert entry.action == "plugin.installed" and entry.actor == ACTOR
    assert entry.details_json["signature_status"] == "verified"
    assert "unsigned_confirmation" not in entry.details_json


def test_unsigned_install_needs_the_flag_and_the_phrase(
    engine: Engine, installer: PluginInstaller
) -> None:
    plugin = make_plugin(signed=False)
    phrase = unsigned_confirmation_phrase(plugin.manifest.name)
    for kwargs in (
        {},
        {"allow_unsigned": True},
        {"allow_unsigned": True, "confirmation": "yes"},
        {"allow_unsigned": False, "confirmation": phrase},
    ):
        assert _refusal(engine, installer, plugin, **kwargs).code == "PLUGIN_UNSIGNED_NOT_CONFIRMED"
    _nothing_installed(engine, installer)

    row = _install(engine, installer, plugin, allow_unsigned=True, confirmation=phrase)
    assert row.signature_status == "unsigned" and row.signature_method == "none"
    with Session(engine) as session:
        (entry,) = session.scalars(select(AuditEntry)).all()
    assert entry.action == "plugin.installed"
    assert entry.details_json["allow_unsigned"] is True
    assert entry.details_json["unsigned_confirmation"] == phrase


def test_tampered_signed_package_is_refused_even_with_allow_unsigned(
    engine: Engine, installer: PluginInstaller
) -> None:
    plugin = make_plugin()
    # Re-signed by someone else: the hash in the manifest is updated, the key is not.
    tampered_wheel = plugin.wheel + b"\0"
    other = Ed25519PrivateKey.generate()
    tampered = dataclasses.replace(
        plugin,
        wheel=tampered_wheel,
        signature=minisign_sign(other, b"\x00" * 8, tampered_wheel),
    ).with_manifest(
        signature=dataclasses.replace(
            plugin.manifest.signature,
            artifact_sha256=hashlib.sha256(tampered_wheel).hexdigest(),
        )
    )
    phrase = unsigned_confirmation_phrase(plugin.manifest.name)
    error = _refusal(engine, installer, tampered, allow_unsigned=True, confirmation=phrase)
    assert error.code == "PLUGIN_SIGNATURE_INVALID" and error.status_code == 422
    assert error.details["reason"]
    hash_only = dataclasses.replace(plugin, wheel=tampered_wheel)
    assert _refusal(engine, installer, hash_only).details["reason"] == (
        "the package SHA-256 does not match the manifest"
    )
    _nothing_installed(engine, installer)


def test_incompatible_plugins_are_refused(engine: Engine, installer: PluginInstaller) -> None:
    for plugin in (make_plugin(interface_version="1.9.0"), make_plugin(platform_compat=">=5.0")):
        assert _refusal(engine, installer, plugin).code == "PLUGIN_INCOMPATIBLE"
    failed_report, failed = make_report(failed=1)
    failing = dataclasses.replace(make_plugin(), report=failed_report).with_manifest(
        conformance=failed
    )
    assert _refusal(engine, installer, failing).code == "PLUGIN_CONFORMANCE_FAILED"
    _nothing_installed(engine, installer)


def test_installed_package_must_match_the_manifest(
    engine: Engine, installer: PluginInstaller
) -> None:
    # The signature covers the wheel; a manifest pointing elsewhere is caught after pip.
    plugin = make_plugin().with_manifest(entry_point="elsewhere:Connector")
    error = _refusal(engine, installer, plugin)
    assert error.code == "PLUGIN_PACKAGE_INVALID"
    _nothing_installed(engine, installer)


def test_duplicate_name_is_refused(engine: Engine, installer: PluginInstaller) -> None:
    plugin = make_plugin()
    _install(engine, installer, plugin)
    assert _refusal(engine, installer, plugin).code == "PLUGIN_ALREADY_INSTALLED"


def test_uninstall_removes_record_and_files(engine: Engine, installer: PluginInstaller) -> None:
    plugin = make_plugin()
    row = _install(engine, installer, plugin)
    with Session(engine) as session:
        session.add(
            ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name="p", type=row.connector_type)
        )
        session.commit()
        with pytest.raises(AppError) as caught:
            installer.uninstall(session, row.id, actor=ACTOR)
        assert caught.value.code == "PLUGIN_IN_USE"
        session.rollback()
        session.delete(session.scalars(select(ConnectorInstance)).one())
        session.commit()
        installer.uninstall(session, row.id, actor=ACTOR)
        session.commit()
        installer.discard_files(row.install_path)
        assert session.get(Plugin, row.id) is None
        actions = [e.action for e in session.scalars(select(AuditEntry).order_by(AuditEntry.id))]
    assert actions == ["plugin.installed", "plugin.uninstalled"]
    assert not installer.path_of(row.install_path).exists()


def test_subprocess_pip_installs_a_wheel_offline(tmp_path: Path) -> None:
    plugin = make_plugin()
    wheel = tmp_path / plugin.wheel_name
    wheel.write_bytes(plugin.wheel)
    target = tmp_path / "site"
    subprocess_pip_runner(timeout=300)(pip_install_args(wheel, target, wheel=True))
    assert (target / plugin.module / "__init__.py").is_file()
    assert "--no-build-isolation" in pip_install_args(wheel, target, wheel=False)


# ----- discovery --------------------------------------------------------------------------


def _records(engine: Engine) -> list[InstalledPlugin]:
    with Session(engine) as session:
        return [InstalledPlugin.from_row(r) for r in session.scalars(select(Plugin))]


def test_discovery_registers_installed_plugins_and_rejects_stray_entry_points(
    engine: Engine, installer: PluginInstaller, tmp_path: Path
) -> None:
    plugin = make_plugin()
    _install(engine, installer, plugin)
    # A package installed next to the Platform, not through the installer.
    stray_dir = tmp_path / "stray"
    _, stray_wheel = build_wheel("ocm-stray", "1.0.0", "ocm_stray_mod", "stray")
    with zipfile.ZipFile(io.BytesIO(stray_wheel)) as archive:
        archive.extractall(stray_dir)
    sys.path.append(str(stray_dir))

    registry = ConnectorRegistry()
    report = discover_plugins(_records(engine), registry, plugins_dir=installer.plugins_dir)

    entry = registry.get(plugin.connector_type)
    assert entry is not None and entry.plugin_name == plugin.manifest.name
    assert entry.connector_class.__module__ == plugin.module
    assert registry.get("stray") is None
    assert any(what == "entry point stray" for what, _ in report.rejected)
    assert "ocm_stray_mod" not in sys.modules


def test_discovery_rechecks_the_stored_bundle(engine: Engine, installer: PluginInstaller) -> None:
    tampered, outdated = make_plugin(), make_plugin()
    for plugin in (tampered, outdated):
        _install(engine, installer, plugin)
    row = next(r for r in _records(engine) if r.name == tampered.manifest.name)
    stored = installer.path_of(row.install_path) / BUNDLE_DIR / tampered.wheel_name
    stored.write_bytes(tampered.wheel + b"\0")

    registry = ConnectorRegistry()
    report = discover_plugins(
        _records(engine),
        registry,
        plugins_dir=installer.plugins_dir,
        platform_interface_version="1.0.0",
    )
    assert registry.types() == []
    reasons = dict(report.rejected)
    assert "SHA-256" in reasons[tampered.manifest.name]
    assert "newer than the Platform" in reasons[outdated.manifest.name]


def test_worker_start_loads_plugins_from_the_database(
    engine: Engine, installer: PluginInstaller, monkeypatch: pytest.MonkeyPatch
) -> None:
    plugin = make_plugin()
    _install(engine, installer, plugin)
    monkeypatch.setenv("OCM_PLUGINS_DIR", str(installer.plugins_dir))
    get_plugin_settings.cache_clear()
    registry = ConnectorRegistry()
    try:
        with Session(engine) as session:
            report = worker.load_installed_plugins(session, registry)
    finally:
        get_plugin_settings.cache_clear()
    assert [e.connector_type for e in report.loaded] == [plugin.connector_type]
    assert registry.types() == [plugin.connector_type]
