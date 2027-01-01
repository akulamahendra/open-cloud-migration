"""SaaS_Manager persistence: sync results, license prices, offboarding steps (Req 17).

* :func:`store_inventory` replaces one admin connector's apps and licenses with a fresh
  read, flags inactive licenses (Req 17.3), and keeps the price entered for each SKU.
* :func:`set_price` stores an Administrator-entered monthly price per SKU (Req 17.5).
* :func:`plan_steps` and :func:`execute_offboarding` (Req 17.4): a plan is a list of steps
  in run order. ``transfer`` creates and starts a data transfer job when the plan is
  confirmed (in the API); ``remove_licenses`` and ``suspend`` call the provider on a worker.
  The first failing step stops the plan; later steps are ``skipped``.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Any, Final

import structlog
from sqlalchemy import delete, select, update
from sqlalchemy.orm import Session

from ocm.db.models import ConnectorInstance
from ocm.db.saas import License, OffboardingPlan, OffboardingStatus, SaaSApp, SaaSProvider

from .licenses import is_inactive
from .readers import LicenseRef, SaaSAdmin, SaaSApiError, SaaSInventory

__all__ = [
    "STEP_REMOVE_LICENSES",
    "STEP_SUSPEND",
    "STEP_TRANSFER",
    "SyncResult",
    "execute_offboarding",
    "plan_steps",
    "set_price",
    "store_inventory",
]

_log = structlog.get_logger(__name__)

STEP_TRANSFER: Final = "transfer"
STEP_REMOVE_LICENSES: Final = "remove_licenses"
STEP_SUSPEND: Final = "suspend"


@dataclass(frozen=True, slots=True)
class SyncResult:
    apps: int
    licenses: int
    inactive: int


def store_inventory(
    session: Session,
    connector: ConnectorInstance,
    inventory: SaaSInventory,
    now: datetime,
    days: int,
) -> SyncResult:
    """Replace the connector's apps and licenses (the caller commits)."""
    prices: dict[str, Decimal] = {
        sku: price
        for sku, price in session.execute(
            select(License.sku, License.unit_price).where(
                License.tenant_id == connector.tenant_id,
                License.provider == inventory.provider,
                License.unit_price.is_not(None),
            )
        )
        if price is not None
    }
    session.execute(delete(SaaSApp).where(SaaSApp.connector_id == connector.id))
    session.execute(delete(License).where(License.connector_id == connector.id))
    seen_apps: set[tuple[str, str]] = set()
    for app in inventory.apps:
        key = (app.app_id, app.source.value)
        if key in seen_apps:
            continue
        seen_apps.add(key)
        session.add(
            SaaSApp(
                tenant_id=connector.tenant_id,
                connector_id=connector.id,
                provider=inventory.provider,
                app_id=app.app_id[:255],
                name=app.name[:500],
                source=app.source,
                users=app.users,
                scopes_json=list(app.scopes),
                synced_at=now,
            )
        )
    inactive = 0
    seen_licenses: set[tuple[str, str]] = set()
    for lic in inventory.licenses:
        key = (lic.sku, lic.user)
        if key in seen_licenses:
            continue
        seen_licenses.add(key)
        flagged = is_inactive(lic.last_sign_in, now, days)
        inactive += flagged
        session.add(
            License(
                tenant_id=connector.tenant_id,
                connector_id=connector.id,
                provider=inventory.provider,
                sku=lic.sku[:255],
                sku_name=lic.sku_name[:255] if lic.sku_name else None,
                product_id=lic.product_id,
                user=lic.user[:320],
                last_sign_in=lic.last_sign_in,
                inactive=flagged,
                unit_price=prices.get(lic.sku),
                synced_at=now,
            )
        )
    session.flush()
    return SyncResult(len(seen_apps), len(seen_licenses), inactive)


def set_price(
    session: Session,
    tenant_id: uuid.UUID,
    provider: SaaSProvider,
    sku: str,
    price: Decimal | None,
) -> int:
    """Set the monthly price of every license of the SKU; returns how many there are."""
    result = session.execute(
        update(License)
        .where(License.tenant_id == tenant_id, License.provider == provider, License.sku == sku)
        .values(unit_price=price)
        .execution_options(synchronize_session=False)
    )
    return int(getattr(result, "rowcount", 0) or 0)


def plan_steps(
    *, transfer: dict[str, Any] | None, remove_licenses: bool, suspend: bool
) -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = []
    if transfer is not None:
        steps.append({"step": STEP_TRANSFER, "status": "planned", **transfer})
    if remove_licenses:
        steps.append({"step": STEP_REMOVE_LICENSES, "status": "planned"})
    if suspend:
        steps.append({"step": STEP_SUSPEND, "status": "planned"})
    return steps


def _license_rows(session: Session, plan: OffboardingPlan) -> list[License]:
    return list(
        session.scalars(
            select(License)
            .where(License.connector_id == plan.connector_id, License.user == plan.user)
            .order_by(License.sku)
        )
    )


async def execute_offboarding(
    session: Session, plan: OffboardingPlan, admin: SaaSAdmin, now: datetime
) -> OffboardingPlan:
    """Run the provider steps of a confirmed plan in order (the caller commits)."""
    steps = [dict(s) for s in plan.steps_json]
    failed = False
    for step in steps:
        if step["step"] == STEP_TRANSFER or step["status"] != "planned":
            continue
        if failed:
            step["status"] = "skipped"
            continue
        try:
            if step["step"] == STEP_REMOVE_LICENSES:
                rows = _license_rows(session, plan)
                await admin.remove_licenses(
                    plan.user, [LicenseRef(r.sku, r.product_id) for r in rows]
                )
                step["removed"] = [r.sku for r in rows]
                for row in rows:
                    session.delete(row)
            elif step["step"] == STEP_SUSPEND:
                await admin.suspend(plan.user)
            step["status"] = "done"
        except SaaSApiError as exc:
            _log.warning("offboarding_step_failed", plan_id=str(plan.id), step=step["step"])
            step["status"] = "failed"
            step["error"] = f"HTTP_{exc.status}"
            failed = True
            plan.error = f"{step['step']}: HTTP {exc.status}"
    plan.steps_json = steps
    plan.status = OffboardingStatus.FAILED if failed else OffboardingStatus.COMPLETED
    plan.finished_at = now
    return plan
