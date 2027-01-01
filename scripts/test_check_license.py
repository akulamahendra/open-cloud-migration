"""Unit tests for scripts/check_license.py (Requirement 25.1)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

from check_license import NODE_MANIFESTS, PYTHON_MANIFESTS, check, detect_license

REPO_ROOT = Path(__file__).resolve().parent.parent


def _make_repo(tmp_path: Path, spdx: str = "Apache-2.0") -> Path:
    shutil.copy(REPO_ROOT / "LICENSE", tmp_path / "LICENSE")
    for rel in PYTHON_MANIFESTS:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f'[project]\nname = "x"\nlicense = "{spdx}"\n', encoding="utf-8")
    for rel in NODE_MANIFESTS:
        path = tmp_path / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"name": "x", "license": spdx}), encoding="utf-8")
    return tmp_path


def test_repository_passes_license_check() -> None:
    assert check(REPO_ROOT) == []


def test_detects_apache_license_text() -> None:
    assert detect_license((REPO_ROOT / "LICENSE").read_text(encoding="utf-8")) == "Apache-2.0"


def test_unrecognized_license_text_is_rejected() -> None:
    assert detect_license("All rights reserved. Proprietary.") is None


def test_missing_license_file_fails(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "LICENSE").unlink()
    assert check(repo) == ["LICENSE file is missing at the repository root"]


def test_manifest_with_mismatched_license_fails(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    (repo / "frontend/package.json").write_text(json.dumps({"license": "UNLICENSED"}))
    errors = check(repo)
    assert len(errors) == 1
    assert errors[0].startswith("frontend/package.json")


def test_consistent_synthetic_repo_passes(tmp_path: Path) -> None:
    assert check(_make_repo(tmp_path)) == []
