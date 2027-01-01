"""``ocm-conformance``: the Connector conformance test suite (Req 4.1). Requires pytest.

Run it from a plugin's tests::

    import pytest
    from ocm_connector_sdk.conformance import ConformanceTarget, ConnectorConformance

    class TestMyConnector(ConnectorConformance):
        @pytest.fixture
        def ocm_connector_factory(self):
            def make(workdir):
                connector = MyConnector(...)
                return ConformanceTarget(connector, root=connector.root)
            return make

or from the command line: ``ocm-conformance my_plugin.testing:make_target``.
"""

from __future__ import annotations

from .suite import ConnectorConformance, Harness, Session
from .target import ConformanceTarget, ConnectorFactory, load_factory

__all__ = [
    "ConformanceTarget",
    "ConnectorConformance",
    "ConnectorFactory",
    "Harness",
    "Session",
    "load_factory",
]
