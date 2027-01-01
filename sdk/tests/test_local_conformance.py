"""The ocm-conformance suite against the reference LocalFolderConnector (Req 4.1)."""

from __future__ import annotations

from pathlib import Path

import pytest

from ocm_connector_sdk import LocalFolderConnector
from ocm_connector_sdk.conformance import ConformanceTarget, ConnectorConformance, ConnectorFactory
from ocm_connector_sdk.conformance.reference import local_folder


class TestLocalFolderConformance(ConnectorConformance):
    @pytest.fixture
    def ocm_connector_factory(self) -> ConnectorFactory:
        return local_folder


class TestLocalFolderWithoutOptionalFeatures(ConnectorConformance):
    """An instance may narrow its capabilities; the gated tests then skip or expect errors."""

    @pytest.fixture
    def ocm_connector_factory(self) -> ConnectorFactory:
        def make(workdir: Path) -> ConformanceTarget:
            connector = LocalFolderConnector(workdir, create=True)
            connector.capabilities = frozenset()
            return ConformanceTarget(connector, connector.root)

        return make
