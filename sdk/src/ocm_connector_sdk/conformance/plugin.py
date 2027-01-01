"""pytest plugin for the conformance suite, loaded through the ``pytest11`` entry point.

It adds the ``ocm_connector_factory`` fixture (read from ``--ocm-connector-factory`` or the
``ocm_connector_factory`` ini option; override it in a test class to pass a factory
directly), the ``ocm_harness`` fixture the suite uses, the ``ocm_conformance`` marker, and
``--ocm-conformance-report=PATH``, which writes the outcome of every suite test as JSON.

The plugin does nothing to sessions that do not use the suite. If plugin autoloading is off
(``PYTEST_DISABLE_PLUGIN_AUTOLOAD``), add ``-p ocm_connector_sdk.conformance.plugin``.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path

import pytest

from .report import Outcome, build_report
from .suite import Harness
from .target import ConnectorFactory, load_factory

FACTORY_OPTION = "--ocm-connector-factory"
REPORT_OPTION = "--ocm-conformance-report"
MARKER = "ocm_conformance"


def pytest_addoption(parser: pytest.Parser) -> None:
    group = parser.getgroup("ocm-conformance", "Open Cloud Migration connector conformance")
    group.addoption(
        FACTORY_OPTION,
        default=None,
        metavar="MODULE:CALLABLE",
        help="factory returning a ConformanceTarget for a scratch directory",
    )
    group.addoption(
        REPORT_OPTION,
        default=None,
        metavar="PATH",
        help="write the conformance outcome as JSON to PATH",
    )
    parser.addini("ocm_connector_factory", "default for --ocm-connector-factory", default="")


def pytest_configure(config: pytest.Config) -> None:
    config.addinivalue_line("markers", f"{MARKER}: a test from the ocm-conformance suite")
    report = config.getoption(REPORT_OPTION)
    if report:
        config.pluginmanager.register(_Recorder(Path(report)), "ocm-conformance-recorder")


@pytest.fixture
def ocm_connector_factory(request: pytest.FixtureRequest) -> ConnectorFactory:
    spec = request.config.getoption(FACTORY_OPTION) or request.config.getini(
        "ocm_connector_factory"
    )
    if not spec:
        pytest.fail(
            f"no connector factory: pass {FACTORY_OPTION}=module:callable or override the "
            "ocm_connector_factory fixture",
            pytrace=False,
        )
    try:
        return load_factory(str(spec))
    except (ImportError, AttributeError, TypeError, ValueError) as exc:
        pytest.fail(f"cannot load connector factory {spec!r}: {exc}", pytrace=False)


@pytest.fixture
def ocm_harness(ocm_connector_factory: ConnectorFactory, tmp_path: Path) -> Harness:
    return Harness(ocm_connector_factory, tmp_path)


class _Recorder:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.outcomes: dict[str, Outcome] = {}

    @pytest.hookimpl
    def pytest_runtest_logreport(self, report: pytest.TestReport) -> None:
        if MARKER not in report.keywords:
            return
        previous = self.outcomes.get(report.nodeid)
        if report.failed:
            self.outcomes[report.nodeid] = "failed"
        elif report.skipped and previous != "failed":
            self.outcomes[report.nodeid] = "skipped"
        elif report.when == "call" and report.passed and previous is None:
            self.outcomes[report.nodeid] = "passed"

    @pytest.hookimpl
    def pytest_sessionfinish(self, session: pytest.Session) -> None:
        payload = build_report(self.outcomes, datetime.now(UTC))
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
