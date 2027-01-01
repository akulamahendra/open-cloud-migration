"""Phase 9 models: SaaS applications, licenses, and offboarding plans (Req 17).

- :class:`SaaSApp` (Req 17.1): an application connected to the Tenant's Google Workspace
  or Microsoft Entra ID, found through an OAuth grant (``source=oauth_grant``) or an SSO
  configuration (``source=sso``). ``users`` counts the distinct users seen with it.
- :class:`License` (Req 17.2, 17.3, 17.5): one license assignment (``sku``) of one user,
  with the user's last sign-in, the ``inactive`` flag set by the last sync, and the
  Administrator-entered monthly ``unit_price`` of the SKU.
- :class:`OffboardingPlan` (Req 17.4): the offboarding steps for one user (data transfer
  job, license removal, account suspension). Nothing runs until an Administrator confirms
  the plan; ``steps_json`` holds each step's outcome afterwards.

Rows are written by the SaaS sync of an admin connector (``connector_id``); a sync
replaces that connector's apps and licenses.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from decimal import Decimal
from typing import Any

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    Numeric,
    String,
    Text,
    UniqueConstraint,
    func,
)
from sqlalchemy.orm import Mapped, mapped_column

from ocm.db.base import Base
from ocm.db.models import TenantScoped, _enum
from ocm.db.types import JSONType

__all__ = [
    "License",
    "OffboardingPlan",
    "OffboardingStatus",
    "SaaSApp",
    "SaaSAppSource",
    "SaaSProvider",
]


class SaaSProvider(enum.StrEnum):
    GOOGLE = "google"
    MICROSOFT = "microsoft"


class SaaSAppSource(enum.StrEnum):
    OAUTH_GRANT = "oauth_grant"
    SSO = "sso"


class OffboardingStatus(enum.StrEnum):
    PLANNED = "planned"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class SaaSApp(TenantScoped, Base):
    __tablename__ = "saas_apps"
    __table_args__ = (
        UniqueConstraint(
            "connector_id", "app_id", "source", name="uq_saas_apps_connector_id_app_id_source"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    connector_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("connector_instances.id", ondelete="CASCADE"), index=True
    )
    provider: Mapped[SaaSProvider] = mapped_column(_enum(SaaSProvider, "saas_provider"))
    app_id: Mapped[str] = mapped_column(String(255))
    name: Mapped[str] = mapped_column(String(500))
    source: Mapped[SaaSAppSource] = mapped_column(_enum(SaaSAppSource, "saas_app_source"))
    users: Mapped[int] = mapped_column(Integer, default=0)
    scopes_json: Mapped[list[str]] = mapped_column(JSONType, default=list)
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class License(TenantScoped, Base):
    __tablename__ = "saas_licenses"
    __table_args__ = (
        UniqueConstraint(
            "connector_id", "sku", "user", name="uq_saas_licenses_connector_id_sku_user"
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    connector_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("connector_instances.id", ondelete="CASCADE"), index=True
    )
    provider: Mapped[SaaSProvider] = mapped_column(_enum(SaaSProvider, "saas_provider"))
    sku: Mapped[str] = mapped_column(String(255))
    sku_name: Mapped[str | None] = mapped_column(String(255))
    # Google product id or Microsoft user object id needed to remove the license.
    product_id: Mapped[str | None] = mapped_column(String(255))
    user: Mapped[str] = mapped_column(String(320))
    last_sign_in: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    inactive: Mapped[bool] = mapped_column(Boolean, default=False)
    unit_price: Mapped[Decimal | None] = mapped_column(Numeric(12, 2))
    synced_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class OffboardingPlan(TenantScoped, Base):
    __tablename__ = "offboarding_plans"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    connector_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("connector_instances.id", ondelete="CASCADE"), index=True
    )
    provider: Mapped[SaaSProvider] = mapped_column(_enum(SaaSProvider, "saas_provider"))
    user: Mapped[str] = mapped_column(String(320))
    status: Mapped[OffboardingStatus] = mapped_column(
        _enum(OffboardingStatus, "offboarding_status"), default=OffboardingStatus.PLANNED
    )
    # [{"step": "transfer"|"remove_licenses"|"suspend", "status": ..., ...}] in run order.
    steps_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    transfer_job_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("migration_jobs.id", ondelete="SET NULL"), index=True
    )
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())
    confirmed_by: Mapped[str | None] = mapped_column(String(320))
    confirmed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error: Mapped[str | None] = mapped_column(Text)
