"""PluginInstaller: verified installs of Connector plugins into the plugins volume (Req 4.2-4.6).

An install evaluates the bundle (:func:`~ocm.plugins.evaluation.evaluate_bundle`), installs
the package with pip into a staging directory, checks that it holds exactly the distribution
and ``ocm.connectors`` entry point the manifest declares, moves it into place and records it
in the ``plugins`` table with an Audit_Log entry. Layout of the plugins directory::

    <plugins dir>/<name>/<version>/bundle/   the uploaded bundle files, re-checked by workers
    <plugins dir>/<name>/<version>/site/     pip --target directory, put on sys.path by workers

pip runs with ``--no-index --no-deps``, so an install never reaches the network and installs
exactly the uploaded (and for signed plugins, verified) package. A plugin's dependencies must
already be installed on the Platform.
"""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from importlib.metadata import Distribution, distributions
from pathlib import Path
from typing import Any, Final

from packaging.utils import canonicalize_name
from packaging.version import InvalidVersion, Version
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ocm import __version__
from ocm.audit import AuditLog
from ocm.db.models import DEFAULT_TENANT_ID, ConnectorInstance
from ocm.db.plugins import Plugin
from ocm.errors import AppError
from ocm.plugins.bundle import PluginBundle
from ocm.plugins.evaluation import Verdict, evaluate_bundle, unsigned_confirmation_phrase
from ocm.plugins.settings import get_plugin_settings
from ocm.plugins.signature import DEFAULT_VERIFIERS, Verifier
from ocm_connector_sdk.interface import INTERFACE_VERSION

__all__ = [
    "BUNDLE_DIR",
    "ENTRY_POINT_GROUP",
    "SITE_DIR",
    "PipError",
    "PipRunner",
    "PluginInstaller",
    "pip_install_args",
    "same_version",
    "subprocess_pip_runner",
]

ENTRY_POINT_GROUP: Final = "ocm.connectors"
BUNDLE_DIR: Final = "bundle"
SITE_DIR: Final = "site"
_STAGING_DIR: Final = ".staging"
# Entry point names become ConnectorInstance.type, so they follow the same pattern.
CONNECTOR_TYPE: Final = re.compile(r"[a-z][a-z0-9_.-]{0,99}")

PipRunner = Callable[[Sequence[str]], None]
"""Runs ``pip <args>``; raises :class:`PipError` on failure."""


class PipError(RuntimeError):
    """pip failed; the message is a short, log-safe summary."""


def pip_install_args(package: Path, target: Path, *, wheel: bool) -> list[str]:
    args = [
        "install",
        "--no-deps",
        "--no-index",
        "--no-input",
        "--disable-pip-version-check",
        "--target",
        str(target),
    ]
    if not wheel:
        # An sdist builds with the build backend already installed; isolation would fetch it.
        args.append("--no-build-isolation")
    return [*args, str(package)]


def subprocess_pip_runner(timeout: float = 600) -> PipRunner:
    def run(args: Sequence[str]) -> None:
        try:
            completed = subprocess.run(  # noqa: S603 - fixed interpreter, no shell
                [sys.executable, "-m", "pip", *args],
                capture_output=True,
                text=True,
                timeout=timeout,
                check=False,
                env={**os.environ, "PIP_NO_INPUT": "1", "PIP_NO_INDEX": "1"},
            )
        except subprocess.TimeoutExpired:
            raise PipError(f"pip did not finish within {timeout:g} s") from None
        if completed.returncode != 0:
            tail = completed.stderr.strip().splitlines()[-3:]
            raise PipError("pip install failed: " + " | ".join(tail))

    return run


def _rejected(code: str, reason: str | None, status_code: int = 422) -> AppError:
    return AppError(
        code, "errors.plugin_rejected", status_code=status_code, details={"reason": reason}
    )


def _not_found() -> AppError:
    return AppError("PLUGIN_NOT_FOUND", "errors.plugin_not_found", status_code=404)


def same_version(left: str, right: str) -> bool:
    try:
        return Version(left) == Version(right)
    except InvalidVersion:
        return left == right


def find_connector_entry_point(site: Path, bundle: PluginBundle) -> str:
    """The ``ocm.connectors`` entry point name of the one distribution installed in ``site``.

    Raises :class:`AppError` unless ``site`` holds exactly the manifest's distribution with
    exactly one ``ocm.connectors`` entry point whose value is the manifest's entry_point.
    """
    manifest = bundle.manifest
    dists: list[Distribution] = list(distributions(path=[str(site)]))
    if len(dists) != 1:
        raise _rejected(
            "PLUGIN_PACKAGE_INVALID", f"the package installed {len(dists)} distributions, not 1"
        )
    dist = dists[0]
    name, version = dist.metadata["Name"] or "", dist.version
    if canonicalize_name(name) != canonicalize_name(manifest.name) or not same_version(
        version, manifest.version
    ):
        raise _rejected(
            "PLUGIN_PACKAGE_INVALID",
            f"the package is {name} {version}, but the manifest declares "
            f"{manifest.name} {manifest.version}",
        )
    points = [ep for ep in dist.entry_points if ep.group == ENTRY_POINT_GROUP]
    if len(points) != 1:
        raise _rejected(
            "PLUGIN_PACKAGE_INVALID",
            f"the package must declare exactly one {ENTRY_POINT_GROUP} entry point",
        )
    (point,) = points
    if point.value.replace(" ", "") != manifest.entry_point:
        raise _rejected(
            "PLUGIN_PACKAGE_INVALID",
            f"the entry point {point.value!r} is not the manifest's {manifest.entry_point!r}",
        )
    if not CONNECTOR_TYPE.fullmatch(point.name):
        raise _rejected(
            "PLUGIN_PACKAGE_INVALID", f"the entry point name {point.name!r} is not a valid type"
        )
    return point.name


@dataclass
class PluginInstaller:
    plugins_dir: Path
    pip: PipRunner = field(default_factory=subprocess_pip_runner)
    verifiers: Mapping[str, Verifier] = field(default_factory=lambda: dict(DEFAULT_VERIFIERS))
    platform_interface_version: str = INTERFACE_VERSION
    platform_version: str = __version__

    @classmethod
    def from_settings(cls) -> PluginInstaller:
        settings = get_plugin_settings()
        return cls(settings.dir, pip=subprocess_pip_runner(settings.pip_timeout))

    def evaluate(
        self, bundle: PluginBundle, *, allow_unsigned: bool = False, confirmation: str | None = None
    ) -> Verdict:
        return evaluate_bundle(
            bundle,
            platform_interface_version=self.platform_interface_version,
            platform_version=self.platform_version,
            allow_unsigned=allow_unsigned,
            confirmation=confirmation,
            verifiers=self.verifiers,
        )

    def path_of(self, install_path: str) -> Path:
        """The absolute directory of a recorded ``install_path``, kept inside the plugins dir."""
        root = self.plugins_dir.resolve()
        path = (root / install_path).resolve()
        if path == root or not path.is_relative_to(root):
            raise ValueError(f"plugin path {install_path!r} is outside the plugins directory")
        return path

    def install(
        self,
        session: Session,
        bundle: PluginBundle,
        *,
        actor: str,
        tenant_id: uuid.UUID = DEFAULT_TENANT_ID,
        allow_unsigned: bool = False,
        confirmation: str | None = None,
    ) -> Plugin:
        """Verifies and installs ``bundle``; the caller commits the session.

        Raises :class:`AppError` with the reason when any check fails; nothing is written then.
        """
        manifest = bundle.manifest
        verdict = self.evaluate(bundle, allow_unsigned=allow_unsigned, confirmation=confirmation)
        if not verdict.ok or verdict.signature_status is None:
            raise _rejected(verdict.code or "PLUGIN_REJECTED", verdict.reason)
        if session.scalar(select(Plugin.id).where(Plugin.name == manifest.name)) is not None:
            raise _rejected(
                "PLUGIN_ALREADY_INSTALLED",
                f"{manifest.name} is already installed; uninstall it first",
                409,
            )

        install_path = f"{manifest.name}/{manifest.version}"
        final = self.path_of(install_path)
        staging = self.plugins_dir / _STAGING_DIR / uuid.uuid4().hex
        moved = False
        try:
            connector_type = self._stage(bundle, staging)
            if session.scalar(select(Plugin.id).where(Plugin.connector_type == connector_type)):
                raise _rejected(
                    "PLUGIN_CONNECTOR_TYPE_TAKEN",
                    f"another plugin already provides connector type {connector_type!r}",
                    409,
                )
            if final.exists():  # left behind by an install whose transaction rolled back
                shutil.rmtree(final)
            final.parent.mkdir(parents=True, exist_ok=True)
            staging.rename(final)
            moved = True
            plugin = Plugin(
                name=manifest.name,
                version=manifest.version,
                author=manifest.author,
                license=manifest.license,
                interface_version=manifest.interface_version,
                platform_compat=manifest.platform_compat,
                kind=manifest.kind,
                connector_type=connector_type,
                entry_point=manifest.entry_point,
                capabilities=[c.value for c in manifest.capabilities],
                operations=list(manifest.operations),
                signature_method=manifest.signature.method,
                signature_status=verdict.signature_status,
                package_filename=bundle.package_name,
                package_sha256=hashlib.sha256(bundle.package).hexdigest(),
                install_path=install_path,
                installed_by=actor,
            )
            session.add(plugin)
            try:
                session.flush()
            except IntegrityError:
                session.rollback()
                raise _rejected(
                    "PLUGIN_ALREADY_INSTALLED", f"{manifest.name} was installed concurrently", 409
                ) from None
            details: dict[str, Any] = {
                "plugin_id": str(plugin.id),
                "name": plugin.name,
                "version": plugin.version,
                "connector_type": connector_type,
                "interface_version": plugin.interface_version,
                "signature_method": plugin.signature_method,
                "signature_status": plugin.signature_status,
                "package_sha256": plugin.package_sha256,
            }
            if verdict.signature_status == "unsigned":
                # Req 4.5: the explicit confirmation is part of the audit record.
                details["allow_unsigned"] = True
                details["unsigned_confirmation"] = unsigned_confirmation_phrase(manifest.name)
            AuditLog(session).record("plugin.installed", actor, tenant_id=tenant_id, **details)
            return plugin
        except BaseException:
            shutil.rmtree(staging, ignore_errors=True)
            if moved:
                shutil.rmtree(final, ignore_errors=True)
            raise

    def _stage(self, bundle: PluginBundle, staging: Path) -> str:
        bundle_dir, site = staging / BUNDLE_DIR, staging / SITE_DIR
        bundle_dir.mkdir(parents=True)
        site.mkdir()
        for name, content in bundle.files().items():
            (bundle_dir / name).write_bytes(content)
        package = bundle_dir / bundle.package_name
        try:
            self.pip(pip_install_args(package, site, wheel=bundle.is_wheel))
        except PipError as exc:
            raise _rejected("PLUGIN_INSTALL_FAILED", str(exc)) from None
        return find_connector_entry_point(site, bundle)

    def uninstall(
        self,
        session: Session,
        plugin_id: uuid.UUID,
        *,
        actor: str,
        tenant_id: uuid.UUID = DEFAULT_TENANT_ID,
    ) -> Plugin:
        """Removes the record and audits it; call :meth:`discard_files` after the commit.

        Refuses while any connector (of any Tenant) uses the plugin's connector type.
        Workers stop loading the plugin at their next restart.
        """
        plugin = session.get(Plugin, plugin_id)
        if plugin is None:
            raise _not_found()
        in_use = session.scalar(
            select(ConnectorInstance.id)
            .where(ConnectorInstance.type == plugin.connector_type)
            .limit(1)
        )
        if in_use is not None:
            raise AppError(
                "PLUGIN_IN_USE",
                "errors.plugin_in_use",
                status_code=409,
                details={"connector_type": plugin.connector_type},
            )
        session.delete(plugin)
        session.flush()
        AuditLog(session).record(
            "plugin.uninstalled",
            actor,
            tenant_id=tenant_id,
            plugin_id=str(plugin.id),
            name=plugin.name,
            version=plugin.version,
            connector_type=plugin.connector_type,
        )
        return plugin

    def discard_files(self, install_path: str) -> None:
        shutil.rmtree(self.path_of(install_path), ignore_errors=True)
