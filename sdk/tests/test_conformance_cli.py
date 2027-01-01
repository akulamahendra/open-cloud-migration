"""The ``ocm-conformance`` command, its JSON report and the pytest11 entry point (Req 4.1)."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
from importlib.metadata import entry_points
from pathlib import Path

from ocm_connector_sdk.manifest import load_manifest

MANIFEST = """
manifest_version = 1

[plugin]
name = "ocm-connector-local"
version = "0.1.0"
interface_version = "1.1.0"
author = "Open Cloud Migration"
license = "Apache-2.0"
platform_compat = ">=0.1"

[connector]
entry_point = "ocm_connector_sdk.local:LocalFolderConnector"
kind = "storage"
capabilities = ["hash", "versions", "timestamps", "change_feed", "permissions"]

[signature]
method = "none"
"""

# A connector whose reads lose the last byte: the suite must catch it.
BROKEN = """
from ocm_connector_sdk import LocalFolderConnector
from ocm_connector_sdk.conformance import ConformanceTarget


class Lossy(LocalFolderConnector):
    async def read(self, item, chunk_size):
        data = b"".join([c async for c in super().read(item, chunk_size)])
        if data:
            yield data[:-1]


def make(workdir):
    connector = Lossy(workdir, create=True)
    return ConformanceTarget(connector, connector.root)
"""


def run_cli(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "PYTHONPATH": str(cwd)}
    return subprocess.run(  # noqa: S603 - fixed interpreter and arguments
        [sys.executable, "-m", "ocm_connector_sdk.conformance", *args],
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )


def test_entry_points_are_registered() -> None:
    pytest11 = {ep.name: ep.value for ep in entry_points(group="pytest11")}
    assert pytest11["ocm_conformance"] == "ocm_connector_sdk.conformance.plugin"
    scripts = {ep.name: ep.value for ep in entry_points(group="console_scripts")}
    assert scripts["ocm-conformance"] == "ocm_connector_sdk.conformance.cli:main"


def test_reference_connector_passes_and_result_lands_in_manifest(tmp_path: Path) -> None:
    manifest = tmp_path / "ocm-plugin.toml"
    manifest.write_text(MANIFEST, encoding="utf-8")
    report = tmp_path / "report.json"
    proc = run_cli(
        tmp_path,
        "ocm_connector_sdk.conformance.reference:local_folder",
        "--report",
        str(report),
        "--manifest",
        str(manifest),
        "-q",
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr

    data = json.loads(report.read_text(encoding="utf-8"))
    assert data["failed"] == 0 and data["passed"] >= 10
    assert set(data["tests"].values()) <= {"passed", "skipped"}
    result = load_manifest(manifest).conformance
    assert result is not None and result.ok
    assert (result.passed, result.failed, result.skipped) == (
        data["passed"],
        data["failed"],
        data["skipped"],
    )
    assert result.report_sha256 == hashlib.sha256(report.read_bytes()).hexdigest()


def test_broken_connector_fails(tmp_path: Path) -> None:
    (tmp_path / "broken_plugin.py").write_text(BROKEN, encoding="utf-8")
    report = tmp_path / "report.json"
    proc = run_cli(tmp_path, "broken_plugin:make", "--report", str(report), "-q")
    assert proc.returncode == 1, proc.stdout + proc.stderr
    data = json.loads(report.read_text(encoding="utf-8"))
    failed = {name for name, outcome in data["tests"].items() if outcome == "failed"}
    assert any("round_trip" in name for name in failed)


def test_bad_factory_is_a_usage_error(tmp_path: Path) -> None:
    proc = run_cli(tmp_path, "no_such_module:make")
    assert proc.returncode == 2
    assert "cannot load factory" in proc.stderr
