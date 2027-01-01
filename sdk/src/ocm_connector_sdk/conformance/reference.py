"""Conformance factory for the reference connector.

``ocm-conformance ocm_connector_sdk.conformance.reference:local_folder``
"""

from __future__ import annotations

from pathlib import Path

from ..local import LocalFolderConnector, RequestBudget
from .target import ConformanceTarget


def local_folder(workdir: Path) -> ConformanceTarget:
    budget = RequestBudget(10_000, per_seconds=60.0)
    connector = LocalFolderConnector(workdir / "root", create=True, budget=budget)
    return ConformanceTarget(connector, connector.root, trigger_rate_limit=budget.exhaust)
