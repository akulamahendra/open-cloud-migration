"""Builders for Connector plugin bundles used by the plugin tests (tasks 11.2-11.4).

:func:`make_plugin` writes a real, minimal wheel (one module with a Connector subclass and an
``ocm.connectors`` entry point), a conformance report, the manifest, and optionally a
minisign signature. :func:`unzip_pip_runner` installs a pure wheel the way pip does for
``--target`` (unpacking it), so installer tests run without pip or the network.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import io
import json
import uuid
import zipfile
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

from ocm.plugins.bundle import REPORT_FILENAME, PluginBundle, build_bundle_zip
from ocm.plugins.installer import PipRunner
from ocm.plugins.signature import minisign_public_key, minisign_sign
from ocm_connector_sdk.interface import INTERFACE_VERSION, Capability
from ocm_connector_sdk.manifest import (
    MANIFEST_FILENAME,
    ConformanceResult,
    PluginManifest,
    Signature,
)

__all__ = ["PluginFiles", "build_wheel", "make_plugin", "make_report", "unzip_pip_runner"]

RUN_AT = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)


@dataclass
class PluginFiles:
    manifest: PluginManifest
    wheel_name: str
    wheel: bytes
    report: bytes
    signature: bytes | None
    module: str
    connector_type: str
    key: Ed25519PrivateKey | None = None
    extra: dict[str, bytes] = field(default_factory=dict)

    def files(self) -> dict[str, bytes]:
        out = {
            MANIFEST_FILENAME: self.manifest.to_toml().encode("utf-8"),
            self.wheel_name: self.wheel,
            REPORT_FILENAME: self.report,
        }
        if self.signature is not None and self.manifest.signature.signature_file:
            out[self.manifest.signature.signature_file] = self.signature
        return {**out, **self.extra}

    def zip(self) -> bytes:
        return build_bundle_zip(self.files())

    def bundle(self) -> PluginBundle:
        return PluginBundle.from_files(self.files())

    def with_manifest(self, **changes: Any) -> PluginFiles:
        return dataclasses.replace(self, manifest=dataclasses.replace(self.manifest, **changes))


def _record_hash(content: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(content).digest()).rstrip(b"=")
    return "sha256=" + digest.decode("ascii")


def build_wheel(
    dist_name: str,
    version: str,
    module: str,
    connector_type: str,
    *,
    interface_version: str = INTERFACE_VERSION,
    entry_points: str | None = None,
) -> tuple[str, bytes]:
    source = (
        "from ocm_connector_sdk.interface import Connector\n\n\n"
        "class ExampleConnector(Connector):\n"
        f"    interface_version = {interface_version!r}\n"
        "    kind = 'storage'\n"
    )
    normalized = dist_name.replace("-", "_")
    info = f"{normalized}-{version}.dist-info"
    eps = entry_points or f"[ocm.connectors]\n{connector_type} = {module}:ExampleConnector\n"
    files = {
        f"{module}/__init__.py": source.encode(),
        f"{info}/METADATA": (
            f"Metadata-Version: 2.1\nName: {dist_name}\nVersion: {version}\n"
        ).encode(),
        f"{info}/WHEEL": (
            b"Wheel-Version: 1.0\nGenerator: ocm-tests\nRoot-Is-Purelib: true\nTag: py3-none-any\n"
        ),
        f"{info}/entry_points.txt": eps.encode(),
    }
    record = "".join(f"{p},{_record_hash(c)},{len(c)}\n" for p, c in files.items())
    record += f"{info}/RECORD,,\n"
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as wheel:
        for path, content in files.items():
            wheel.writestr(path, content)
        wheel.writestr(f"{info}/RECORD", record)
    return f"{normalized}-{version}-py3-none-any.whl", buffer.getvalue()


def make_report(
    *, passed: int = 14, failed: int = 0, interface_version: str = INTERFACE_VERSION
) -> tuple[bytes, ConformanceResult]:
    data = {
        "suite_version": "0.1.0",
        "interface_version": interface_version,
        "passed": passed,
        "failed": failed,
        "skipped": 1,
        "run_at": RUN_AT.isoformat(),
        "tests": {},
    }
    raw = json.dumps(data, sort_keys=True).encode("utf-8")
    result = ConformanceResult(
        suite_version="0.1.0",
        interface_version=interface_version,
        passed=passed,
        failed=failed,
        skipped=1,
        run_at=RUN_AT,
        report_sha256=hashlib.sha256(raw).hexdigest(),
    )
    return raw, result


def make_plugin(
    *,
    signed: bool = True,
    interface_version: str = INTERFACE_VERSION,
    platform_compat: str = ">=0.1,<1.0",
    version: str = "1.0.0",
    suffix: str | None = None,
) -> PluginFiles:
    """A plugin with a unique module and connector type, so tests can load several."""
    tag = suffix or uuid.uuid4().hex[:10]
    name = f"ocm-testplugin-{tag}"
    module = f"ocm_testplugin_{tag}"
    connector_type = f"test-{tag}"
    wheel_name, wheel = build_wheel(
        name, version, module, connector_type, interface_version=interface_version
    )
    report, conformance = make_report(interface_version=interface_version)
    key = Ed25519PrivateKey.generate() if signed else None
    signature: bytes | None = None
    if key is not None:
        key_id = uuid.uuid4().bytes[:8]
        signature = minisign_sign(key, key_id, wheel)
        sig = Signature(
            method="minisign",
            artifact=wheel_name,
            artifact_sha256=hashlib.sha256(wheel).hexdigest(),
            signature_file=f"{wheel_name}.minisig",
            public_key=minisign_public_key(key, key_id),
        )
    else:
        sig = Signature(method="none")
    manifest = PluginManifest(
        name=name,
        version=version,
        interface_version=interface_version,
        author="Test Author <t@example.com>",
        license="Apache-2.0",
        platform_compat=platform_compat,
        entry_point=f"{module}:ExampleConnector",
        kind="storage",
        capabilities=(Capability.HASH,),
        operations=("authorize", "refresh", "enumerate", "read", "write", "delete"),
        signature=sig,
        conformance=conformance,
    )
    return PluginFiles(manifest, wheel_name, wheel, report, signature, module, connector_type, key)


def unzip_pip_runner(calls: list[list[str]] | None = None) -> PipRunner:
    """A PipRunner that unpacks the wheel into ``--target`` (what pip does for pure wheels)."""

    def run(args: Sequence[str]) -> None:
        if calls is not None:
            calls.append(list(args))
        target = Path(args[args.index("--target") + 1])
        with zipfile.ZipFile(args[-1]) as wheel:
            wheel.extractall(target)

    return run
