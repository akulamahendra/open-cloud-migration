"""Celery hook: load installed plugins when a worker starts (Req 4.6).

``ocm.celery_app`` imports this module, so the ``worker_init`` handler is connected in every
worker. It runs once in the main worker process before the pool starts; prefork children
inherit ``sys.path`` and the filled :data:`~ocm.plugins.registry.connector_registry`. A newly
installed or uninstalled plugin therefore takes effect after a worker restart, without a
Platform rebuild.
"""

from __future__ import annotations

from typing import Any

import structlog
from celery.signals import worker_init
from sqlalchemy import create_engine, select
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from ocm.config import get_settings
from ocm.db.plugins import Plugin
from ocm.plugins.discovery import DiscoveryReport, InstalledPlugin, discover_plugins
from ocm.plugins.registry import ConnectorRegistry, connector_registry
from ocm.plugins.settings import get_plugin_settings

__all__ = ["load_installed_plugins"]

_log = structlog.get_logger(__name__)


def load_installed_plugins(
    session: Session | None = None, registry: ConnectorRegistry = connector_registry
) -> DiscoveryReport:
    """Reads the ``plugins`` table and registers every plugin that passes discovery.

    Without ``session`` it opens a short, unpooled connection, so no pooled connection is
    inherited by forked pool processes. A database error is logged and loads no plugins.
    """
    try:
        if session is not None:
            rows = session.scalars(select(Plugin).order_by(Plugin.name)).all()
            records = [InstalledPlugin.from_row(row) for row in rows]
        else:
            engine = create_engine(get_settings().database_url, poolclass=NullPool)
            try:
                with Session(engine) as own:
                    rows = own.scalars(select(Plugin).order_by(Plugin.name)).all()
                    records = [InstalledPlugin.from_row(row) for row in rows]
            finally:
                engine.dispose()
    except SQLAlchemyError as exc:
        _log.error("plugins_not_loaded", reason=type(exc).__name__)
        return DiscoveryReport()
    report = discover_plugins(records, registry, plugins_dir=get_plugin_settings().dir)
    _log.info(
        "plugins_discovered",
        loaded=[entry.connector_type for entry in report.loaded],
        rejected=len(report.rejected),
    )
    return report


def _on_worker_init(**_: Any) -> None:
    from ocm.engine.providers import resolve_builtin
    from ocm.engine.tasks import (
        ConnectorResolverNotConfiguredError,
        get_connector_resolver,
        set_connector_resolver,
    )

    try:
        get_connector_resolver()
    except ConnectorResolverNotConfiguredError:
        set_connector_resolver(resolve_builtin)
    load_installed_plugins()


worker_init.connect(_on_worker_init, weak=False)
