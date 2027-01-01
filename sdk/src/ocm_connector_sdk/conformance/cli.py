"""``ocm-conformance``: run the conformance suite against a connector factory.

    ocm-conformance my_plugin.testing:make_target [--report PATH] [--manifest PATH] [PYTEST ARGS]

``--manifest`` writes the result into the ``[conformance]`` table of an ``ocm-plugin.toml``
(the file is rewritten in canonical form, so comments are not kept). Arguments the command
does not know are passed to pytest, for example ``-k versions`` or ``-x``.
"""

from __future__ import annotations

import argparse
import importlib.util
import os
import subprocess
import sys
import tempfile
from collections.abc import Sequence
from pathlib import Path

SUITE_MODULE = "ocm_connector_sdk.conformance.test_conformance"
PLUGIN_MODULE = "ocm_connector_sdk.conformance.plugin"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="ocm-conformance",
        description="Run the Open Cloud Migration connector conformance suite.",
    )
    parser.add_argument(
        "factory", help="MODULE:CALLABLE returning a ConformanceTarget for a scratch directory"
    )
    parser.add_argument("--report", type=Path, help="write the JSON report to this path")
    parser.add_argument(
        "--manifest", type=Path, help="ocm-plugin.toml to update with the conformance result"
    )
    args, pytest_args = parser.parse_known_args(argv)

    if importlib.util.find_spec("pytest") is None:
        print("ocm-conformance needs pytest: pip install 'ocm-connector-sdk[conformance]'")
        return 2

    from ..manifest import ManifestError, load_manifest
    from .report import result_from_report
    from .target import load_factory

    try:
        load_factory(args.factory)
    except (ImportError, AttributeError, TypeError, ValueError) as exc:
        print(f"ocm-conformance: cannot load factory {args.factory!r}: {exc}", file=sys.stderr)
        return 2
    if args.manifest is not None:
        try:
            load_manifest(args.manifest)
        except (OSError, ManifestError) as exc:
            print(f"ocm-conformance: {exc}", file=sys.stderr)
            return 2

    with tempfile.TemporaryDirectory(prefix="ocm-conformance-") as scratch:
        report = args.report or Path(scratch) / "report.json"
        command = [
            "--pyargs",
            SUITE_MODULE,
            f"--ocm-connector-factory={args.factory}",
            f"--ocm-conformance-report={report}",
            "-p",
            "no:cacheprovider",
            "-o",
            "python_files=test_*.py",
            "-o",
            "python_classes=Test*",
            "-o",
            "python_functions=test_*",
        ]
        if os.environ.get("PYTEST_DISABLE_PLUGIN_AUTOLOAD"):
            command += ["-p", PLUGIN_MODULE]
        # A fresh interpreter, so pytest can rewrite the suite's asserts (this process has
        # already imported the SDK) and the run cannot disturb the caller's state.
        code = subprocess.call([sys.executable, "-m", "pytest", *command, *pytest_args])  # noqa: S603

        if args.manifest is not None and report.is_file():
            manifest = load_manifest(args.manifest).with_conformance(result_from_report(report))
            args.manifest.write_text(manifest.to_toml(), encoding="utf-8")
            print(f"ocm-conformance: wrote the result to {args.manifest}")
    return code


if __name__ == "__main__":
    raise SystemExit(main())
