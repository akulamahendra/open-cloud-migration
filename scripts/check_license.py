"""CI license check (Requirement 25.1).

Verifies that the repository root has a LICENSE file containing an OSI-approved
license, and that every package manifest declares the same SPDX identifier.

Usage: python scripts/check_license.py [repo_root]
Exit code 0 on success, 1 on any failure.
"""

from __future__ import annotations

import json
import sys
import tomllib
from pathlib import Path

# OSI-approved licenses this check recognizes, keyed by SPDX id, with phrases
# that must all appear in the license text.
OSI_LICENSE_SIGNATURES: dict[str, tuple[str, ...]] = {
    "Apache-2.0": ("Apache License", "Version 2.0, January 2004"),
    "MIT": ("Permission is hereby granted, free of charge",),
    "AGPL-3.0-only": ("GNU AFFERO GENERAL PUBLIC LICENSE", "Version 3"),
    "GPL-3.0-only": ("GNU GENERAL PUBLIC LICENSE", "Version 3"),
    "MPL-2.0": ("Mozilla Public License Version 2.0",),
    "BSD-3-Clause": ("Redistribution and use in source and binary forms", "Neither the name"),
}

PYTHON_MANIFESTS = ("backend/pyproject.toml", "cli/pyproject.toml", "sdk/pyproject.toml")
NODE_MANIFESTS = ("frontend/package.json",)


def detect_license(text: str) -> str | None:
    """Return the SPDX id whose signature phrases all occur in text, or None."""
    for spdx, phrases in OSI_LICENSE_SIGNATURES.items():
        if all(phrase in text for phrase in phrases):
            return spdx
    return None


def manifest_license(path: Path) -> str | None:
    """Return the SPDX license string declared by a pyproject.toml or package.json."""
    if path.suffix == ".toml":
        project = tomllib.loads(path.read_text(encoding="utf-8")).get("project", {})
        value = project.get("license")
        if isinstance(value, dict):  # legacy table form: {text = "..."}
            value = value.get("text")
        return value if isinstance(value, str) else None
    value = json.loads(path.read_text(encoding="utf-8")).get("license")
    return value if isinstance(value, str) else None


def check(root: Path) -> list[str]:
    """Return a list of problems; empty means the check passed."""
    license_file = root / "LICENSE"
    if not license_file.is_file():
        return ["LICENSE file is missing at the repository root"]
    spdx = detect_license(license_file.read_text(encoding="utf-8"))
    if spdx is None:
        return ["LICENSE does not match a recognized OSI-approved license"]

    errors: list[str] = []
    for rel in (*PYTHON_MANIFESTS, *NODE_MANIFESTS):
        path = root / rel
        if not path.is_file():
            errors.append(f"{rel}: manifest is missing")
            continue
        declared = manifest_license(path)
        if declared != spdx:
            errors.append(f"{rel}: license is {declared!r}, expected {spdx!r} to match LICENSE")
    return errors


def main(argv: list[str]) -> int:
    root = Path(argv[1]) if len(argv) > 1 else Path(__file__).resolve().parent.parent
    errors = check(root)
    for error in errors:
        print(f"license check: {error}", file=sys.stderr)
    if errors:
        return 1
    print("license check: OK")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
