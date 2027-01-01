"""Connector types loaded from plugins, for connector resolvers to look up (Req 4.6).

Workers fill :data:`connector_registry` on start (see :mod:`ocm.plugins.worker`). A resolver
passed to :func:`ocm.engine.tasks.set_connector_resolver` can build a plugin connector with
``connector_registry.get(instance.type)``.
"""

from __future__ import annotations

import threading
from dataclasses import dataclass

from ocm_connector_sdk.interface import Connector, ConnectorKind

__all__ = ["ConnectorRegistry", "RegisteredConnector", "connector_registry"]


@dataclass(frozen=True, slots=True)
class RegisteredConnector:
    connector_type: str  # the ocm.connectors entry point name, matched to ConnectorInstance.type
    kind: ConnectorKind
    connector_class: type[Connector]
    plugin_name: str
    plugin_version: str


class ConnectorRegistry:
    def __init__(self) -> None:
        self._entries: dict[str, RegisteredConnector] = {}
        self._lock = threading.Lock()

    def register(self, entry: RegisteredConnector) -> None:
        """Adds a connector type; raises ``ValueError`` if the type is already registered."""
        with self._lock:
            if entry.connector_type in self._entries:
                raise ValueError(f"connector type {entry.connector_type!r} is already registered")
            self._entries[entry.connector_type] = entry

    def get(self, connector_type: str) -> RegisteredConnector | None:
        with self._lock:
            return self._entries.get(connector_type)

    def types(self) -> list[str]:
        with self._lock:
            return sorted(self._entries)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()


connector_registry = ConnectorRegistry()
