"""Loads installed Connector plugins on worker start (Req 4.6).

:func:`discover_plugins` takes the ``plugins`` table rows and:

1. re-checks each plugin's stored bundle against the running Platform (interface version,
   signature, conformance metadata) and the recorded package hash, so a Platform upgrade or
   a change to the plugins volume cannot slip an incompatible or altered plugin in;
2. puts each accepted plugin's ``site`` directory on ``sys.path``;
3. walks every ``ocm.connectors`` entry point and loads only those that come from an
   accepted plugin's directory and match its record. Entry points from anywhere else (for
   example a package pip-installed into the image) were not installed through the
   :class:`~ocm.plugins.installer.PluginInstaller` and are rejected;
4. checks the loaded class (a Connector subclass, compatible ``interface_version``, the
   declared kind) and registers it under the entry point name.

Nothing here raises for a bad plugin: it is skipped and reported in :class:`DiscoveryReport`.
"""

from __future__ import annotations

import hashlib
import hmac
import importlib
import importlib.metadata
import sys
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib.metadata import EntryPoint
from pathlib import Path

import structlog
from packaging.utils import canonicalize_name

from ocm import __version__
from ocm.db.plugins import Plugin
from ocm.plugins.bundle import BundleError, PluginBundle
from ocm.plugins.checks import compatibility
from ocm.plugins.evaluation import evaluate_bundle, unsigned_confirmation_phrase
from ocm.plugins.installer import BUNDLE_DIR, ENTRY_POINT_GROUP, SITE_DIR, same_version
from ocm.plugins.registry import ConnectorRegistry, RegisteredConnector
from ocm.plugins.signature import DEFAULT_VERIFIERS, Verifier
from ocm_connector_sdk.interface import INTERFACE_VERSION, Connector
from ocm_connector_sdk.manifest import MANIFEST_FILENAME

__all__ = ["DiscoveryReport", "InstalledPlugin", "discover_plugins"]

_log = structlog.get_logger(__name__)

EntryPointSource = Callable[[], Iterable[EntryPoint]]


def _group_entry_points() -> Iterable[EntryPoint]:
    return importlib.metadata.entry_points(group=ENTRY_POINT_GROUP)


@dataclass(frozen=True, slots=True)
class InstalledPlugin:
    """The parts of a ``plugins`` row that discovery needs."""

    name: str
    version: str
    kind: str
    connector_type: str
    entry_point: str
    signature_status: str
    package_filename: str
    package_sha256: str
    install_path: str

    @classmethod
    def from_row(cls, row: Plugin) -> InstalledPlugin:
        return cls(
            name=row.name,
            version=row.version,
            kind=row.kind,
            connector_type=row.connector_type,
            entry_point=row.entry_point,
            signature_status=row.signature_status,
            package_filename=row.package_filename,
            package_sha256=row.package_sha256,
            install_path=row.install_path,
        )


@dataclass
class DiscoveryReport:
    loaded: list[RegisteredConnector] = field(default_factory=list)
    # (plugin name or "entry point <name>", reason)
    rejected: list[tuple[str, str]] = field(default_factory=list)

    def reject(self, what: str, reason: str) -> None:
        _log.warning("plugin_rejected", plugin=what, reason=reason)
        self.rejected.append((what, reason))


def _read_bundle(directory: Path) -> PluginBundle:
    files: dict[str, bytes] = {}
    for path in directory.iterdir():
        if not path.is_file():
            raise BundleError(f"unexpected entry {path.name!r} in the stored bundle")
        files[path.name] = path.read_bytes()
    if MANIFEST_FILENAME not in files:
        raise BundleError("the stored bundle has no manifest")
    return PluginBundle.from_files(files)


def _check_record(
    record: InstalledPlugin,
    root: Path,
    *,
    platform_interface_version: str,
    platform_version: str,
    verifiers: Mapping[str, Verifier],
) -> tuple[Path | None, str | None]:
    """The plugin's site directory if it still passes every install check, else the reason."""
    base = (root / record.install_path).resolve()
    if base == root or not base.is_relative_to(root):
        return None, "the recorded install path is outside the plugins directory"
    site, bundle_dir = base / SITE_DIR, base / BUNDLE_DIR
    if not site.is_dir() or not bundle_dir.is_dir():
        return None, f"{base} is missing; reinstall the plugin"
    try:
        bundle = _read_bundle(bundle_dir)
    except (OSError, BundleError) as exc:
        return None, f"the stored bundle is invalid: {exc}"
    manifest = bundle.manifest
    if (manifest.name, manifest.version, bundle.package_name) != (
        record.name,
        record.version,
        record.package_filename,
    ):
        return None, "the stored bundle does not match the installed record"
    if not hmac.compare_digest(hashlib.sha256(bundle.package).hexdigest(), record.package_sha256):
        return None, "the stored package does not match the recorded SHA-256"
    unsigned = record.signature_status == "unsigned"
    verdict = evaluate_bundle(
        bundle,
        platform_interface_version=platform_interface_version,
        platform_version=platform_version,
        # The Administrator confirmed an unsigned install at install time (audited).
        allow_unsigned=unsigned,
        confirmation=unsigned_confirmation_phrase(record.name) if unsigned else None,
        verifiers=verifiers,
    )
    if not verdict.ok:
        return None, verdict.reason or verdict.code or "rejected"
    if verdict.signature_status != record.signature_status:
        return None, "the signature status differs from the installed record"
    return site.resolve(), None


def _dist_root(point: EntryPoint) -> Path | None:
    dist = point.dist
    if dist is None:
        return None
    try:
        return Path(str(dist.locate_file(""))).resolve()
    except (OSError, ValueError, NotImplementedError):
        return None


def discover_plugins(
    records: Sequence[InstalledPlugin],
    registry: ConnectorRegistry,
    *,
    plugins_dir: Path,
    platform_interface_version: str = INTERFACE_VERSION,
    platform_version: str = __version__,
    verifiers: Mapping[str, Verifier] = DEFAULT_VERIFIERS,
    entry_points: EntryPointSource = _group_entry_points,
) -> DiscoveryReport:
    report = DiscoveryReport()
    root = plugins_dir.resolve()
    accepted: dict[Path, InstalledPlugin] = {}
    for record in records:
        site, reason = _check_record(
            record,
            root,
            platform_interface_version=platform_interface_version,
            platform_version=platform_version,
            verifiers=verifiers,
        )
        if site is None:
            report.reject(record.name, reason or "rejected")
            continue
        accepted[site] = record
        if str(site) not in sys.path:
            sys.path.append(str(site))
    importlib.invalidate_caches()

    found: set[Path] = set()
    for point in entry_points():
        if point.group != ENTRY_POINT_GROUP:
            continue
        where = _dist_root(point)
        owner = accepted.get(where) if where is not None else None
        if where is None or owner is None:
            report.reject(
                f"entry point {point.name}",
                f"{point.value} was not installed through the PluginInstaller",
            )
            continue
        if where in found:
            continue  # the same site seen twice on sys.path
        found.add(where)
        reason = _match(point, owner)
        if reason is None:
            reason = _load(point, owner, registry, platform_interface_version, report)
        if reason is not None:
            report.reject(owner.name, reason)
    for site, record in accepted.items():
        if site not in found:
            report.reject(record.name, f"no {ENTRY_POINT_GROUP} entry point found in {site}")
    return report


def _match(point: EntryPoint, record: InstalledPlugin) -> str | None:
    dist = point.dist
    name = (dist.metadata["Name"] or "") if dist is not None else ""
    version = dist.version if dist is not None else ""
    if canonicalize_name(name) != canonicalize_name(record.name) or not same_version(
        version, record.version
    ):
        return f"the installed distribution {name} {version} does not match the record"
    if point.name != record.connector_type:
        return f"entry point {point.name!r} is not the recorded type {record.connector_type!r}"
    if point.value.replace(" ", "") != record.entry_point:
        return f"entry point {point.value!r} is not the recorded {record.entry_point!r}"
    return None


def _load(
    point: EntryPoint,
    record: InstalledPlugin,
    registry: ConnectorRegistry,
    platform_interface_version: str,
    report: DiscoveryReport,
) -> str | None:
    try:
        loaded = point.load()
    except Exception as exc:  # plugin code: any import error is a rejection, not a crash
        return f"cannot import {point.value}: {type(exc).__name__}: {exc}"
    if not isinstance(loaded, type) or not issubclass(loaded, Connector):
        return f"{point.value} is not a Connector subclass"
    declared = getattr(loaded, "interface_version", None)
    if not isinstance(declared, str):
        return f"{point.value} has no interface_version"
    check = compatibility(declared, platform_interface_version)
    if not check:
        return check.reason
    if getattr(loaded, "kind", None) != record.kind:
        return f"{point.value} is not a {record.kind} connector"
    entry = RegisteredConnector(
        connector_type=record.connector_type,
        kind=loaded.kind,
        connector_class=loaded,
        plugin_name=record.name,
        plugin_version=record.version,
    )
    try:
        registry.register(entry)
    except ValueError as exc:
        return str(exc)
    report.loaded.append(entry)
    _log.info(
        "plugin_loaded", plugin=record.name, version=record.version, type=entry.connector_type
    )
    return None
