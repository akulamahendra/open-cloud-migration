"""Request and response schemas of ``/api/v1/saas`` (Req 17)."""

from __future__ import annotations

import uuid
from datetime import datetime
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints

from ocm.db.models import JobKind
from ocm.db.saas import OffboardingStatus, SaaSAppSource, SaaSProvider

__all__ = [
    "LicenseOut",
    "LicensePriceOut",
    "LicensePricePut",
    "OffboardingConfirm",
    "OffboardingCreate",
    "OffboardingOut",
    "OffboardingTransfer",
    "SaaSAppOut",
    "SaaSSummaryOut",
    "SaaSSyncOut",
    "SaaSSyncRequest",
    "SkuCostOut",
]

Email = Annotated[
    str,
    StringConstraints(
        strip_whitespace=True, to_lower=True, max_length=320, pattern=r"^[^@\s]+@[^@\s]+$"
    ),
]
Sku = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=255)]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class SaaSSyncRequest(_Body):
    connector_id: uuid.UUID = Field(description="Admin connector whose credential is used.")
    provider: SaaSProvider


class SaaSSyncOut(BaseModel):
    connector_id: uuid.UUID
    provider: SaaSProvider
    status: Literal["queued"] = "queued"


class SaaSAppOut(BaseModel):
    id: uuid.UUID
    connector_id: uuid.UUID
    provider: SaaSProvider
    app_id: str
    name: str
    source: SaaSAppSource
    users: int
    scopes: list[str]
    synced_at: datetime | None


class LicenseOut(BaseModel):
    id: uuid.UUID
    connector_id: uuid.UUID
    provider: SaaSProvider
    sku: str
    sku_name: str | None
    user: str
    last_sign_in: datetime | None
    inactive: bool = Field(description="No sign-in within the requested number of days.")
    unit_price: float | None = Field(description="Monthly price entered by an Administrator.")
    synced_at: datetime | None


class LicensePricePut(_Body):
    provider: SaaSProvider
    sku: Sku
    unit_price: Annotated[Decimal, Field(ge=0, le=Decimal("1000000"), decimal_places=2)] | None = (
        Field(description="Monthly price per license; null clears it.")
    )


class LicensePriceOut(BaseModel):
    provider: SaaSProvider
    sku: str
    unit_price: float | None
    licenses: int


class SkuCostOut(BaseModel):
    provider: SaaSProvider
    sku: str
    sku_name: str | None
    unit_price: float | None
    licenses: int
    inactive: int
    monthly_cost: float


class SaaSSummaryOut(BaseModel):
    inactive_days: int
    apps: int
    licenses: int
    inactive: int
    unpriced_inactive: int
    monthly_inactive_cost: float
    skus: list[SkuCostOut]


class OffboardingTransfer(_Body):
    source_conn: uuid.UUID
    dest_conn: uuid.UUID
    kind: JobKind = JobKind.STORAGE
    scope: dict[str, JsonValue] = Field(default_factory=dict)


class OffboardingCreate(_Body):
    connector_id: uuid.UUID = Field(description="Admin connector of the user's provider.")
    provider: SaaSProvider
    user: Email
    transfer: OffboardingTransfer | None = None
    remove_licenses: bool = True
    suspend: bool = True


class OffboardingConfirm(_Body):
    confirm: Literal[True] = Field(description="Must be true: the steps change the account.")


class OffboardingOut(BaseModel):
    id: uuid.UUID
    connector_id: uuid.UUID
    provider: SaaSProvider
    user: str
    status: OffboardingStatus
    steps: list[dict[str, Any]]
    transfer_job_id: uuid.UUID | None
    created_by: str
    created_at: datetime | None
    confirmed_by: str | None
    confirmed_at: datetime | None
    finished_at: datetime | None
    error: str | None
