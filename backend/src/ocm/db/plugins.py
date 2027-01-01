"""Installed Connector plugins (design: Data Models ``Plugin``; Req 4.2-4.6).

Plugins are Platform-wide: they are installed into the shared plugins volume and loaded by
every worker, so this table has no ``tenant_id``. Only plugins recorded here are loaded.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, String, func
from sqlalchemy.orm import Mapped, mapped_column

from ocm.db.base import Base
from ocm.db.types import JSONType

__all__ = ["Plugin"]


class Plugin(Base):
    __tablename__ = "plugins"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    name: Mapped[str] = mapped_column(String(100), unique=True)
    version: Mapped[str] = mapped_column(String(64))
    author: Mapped[str] = mapped_column(String(200))
    license: Mapped[str] = mapped_column(String(200))
    interface_version: Mapped[str] = mapped_column(String(32))
    platform_compat: Mapped[str] = mapped_column(String(200))
    kind: Mapped[str] = mapped_column(String(16))
    # The ``ocm.connectors`` entry point name, used as ConnectorInstance.type.
    connector_type: Mapped[str] = mapped_column(String(100), unique=True)
    entry_point: Mapped[str] = mapped_column(String(200))
    capabilities: Mapped[list[Any]] = mapped_column(JSONType, default=list)
    operations: Mapped[list[Any]] = mapped_column(JSONType, default=list)
    signature_method: Mapped[str] = mapped_column(String(16))
    signature_status: Mapped[str] = mapped_column(String(16))  # "verified" or "unsigned"
    package_filename: Mapped[str] = mapped_column(String(255))
    package_sha256: Mapped[str] = mapped_column(String(64))
    # Relative to the plugins directory: "<name>/<version>".
    install_path: Mapped[str] = mapped_column(String(300))
    installed_by: Mapped[str] = mapped_column(String(320))
    installed_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
