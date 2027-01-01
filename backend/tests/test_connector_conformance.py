"""The SDK's ocm-conformance suite against the in-memory FakeStorage (Req 4.1).

The fakes stand in for providers throughout the engine tests, so they must behave the way
the suite requires of every Connector.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from ocm.connectors.fakes import FakeStorage
from ocm_connector_sdk.conformance import (
    ConformanceTarget,
    ConnectorConformance,
    ConnectorFactory,
)


class TestFakeStorageConformance(ConnectorConformance):
    @pytest.fixture
    def ocm_connector_factory(self) -> ConnectorFactory:
        def make(_: Path) -> ConformanceTarget:
            fake = FakeStorage()
            return ConformanceTarget(
                fake,
                fake.root,
                trigger_rate_limit=lambda: fake.faults.rate_limit("enumerate", retry_after=2.0),
            )

        return make


class TestFakeStorageWithoutCapabilitiesConformance(ConnectorConformance):
    @pytest.fixture
    def ocm_connector_factory(self) -> ConnectorFactory:
        def make(_: Path) -> ConformanceTarget:
            fake = FakeStorage(capabilities=[])
            return ConformanceTarget(fake, fake.root)

        return make
