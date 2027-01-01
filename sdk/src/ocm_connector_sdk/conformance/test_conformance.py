"""The suite as a collectable module, run by ``ocm-conformance`` via ``pytest --pyargs``.

The connector comes from ``--ocm-connector-factory`` (see :mod:`.plugin`).
"""

from __future__ import annotations

from .suite import ConnectorConformance


class TestConformance(ConnectorConformance):
    pass
