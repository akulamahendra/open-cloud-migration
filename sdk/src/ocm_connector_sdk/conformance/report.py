"""The JSON report of a conformance run and its conversion to manifest metadata."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Literal

from .. import __version__
from ..interface import INTERFACE_VERSION
from ..manifest import ConformanceResult

__all__ = ["Outcome", "build_report", "result_from_report"]

Outcome = Literal["passed", "failed", "skipped"]


def build_report(outcomes: Mapping[str, Outcome], run_at: datetime) -> dict[str, object]:
    counts = {k: sum(1 for o in outcomes.values() if o == k) for k in ("passed", "failed")}
    return {
        "suite_version": __version__,
        "interface_version": INTERFACE_VERSION,
        "passed": counts["passed"],
        "failed": counts["failed"],
        "skipped": sum(1 for o in outcomes.values() if o == "skipped"),
        "run_at": run_at.isoformat(),
        "tests": dict(sorted(outcomes.items())),
    }


def result_from_report(path: Path) -> ConformanceResult:
    raw = path.read_bytes()
    data = json.loads(raw)
    return ConformanceResult(
        suite_version=str(data["suite_version"]),
        interface_version=str(data["interface_version"]),
        passed=int(data["passed"]),
        failed=int(data["failed"]),
        skipped=int(data["skipped"]),
        run_at=datetime.fromisoformat(data["run_at"]),
        report_sha256=hashlib.sha256(raw).hexdigest(),
    )
