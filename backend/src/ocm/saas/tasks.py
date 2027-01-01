"""Celery tasks of the SaaS_Manager (Req 17).

* ``ocm.saas.sync(connector_id, provider)`` reads the apps, licenses and sign-in activity
  of one admin connector and replaces its stored inventory, flagging licenses with no
  sign-in within ``OCM_SAAS_INACTIVE_DAYS`` days (default 90).
* ``ocm.saas.offboard(plan_id)`` runs the provider steps (license removal, suspension) of
  a confirmed offboarding plan.

The admin connector is a ConnectorInstance whose credential holds an ``access_token`` with
the admin scopes (Graph: ``Application.Read.All``, ``Directory.Read.All``,
``AuditLog.Read.All``, plus ``User.ReadWrite.All`` and ``LicenseAssignment.ReadWrite.All``
for offboarding; Google: ``admin.directory.user``, ``admin.directory.user.security``,
``admin.reports.audit.readonly``, ``apps.licensing``). Google connectors take
``config.customer_id`` (primary domain or customer id) and optional ``config.products``.
Tests and deployments with their own token handling replace the client factory with
:func:`set_saas_admin_factory`.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Awaitable, Callable
from datetime import datetime

from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.celery_app import celery_app
from ocm.config import get_settings
from ocm.credential_store import CredentialStore
from ocm.db.models import ConnectorInstance, Credential, Tenant
from ocm.db.saas import OffboardingPlan, OffboardingStatus, SaaSProvider
from ocm.db.session import get_engine
from ocm.engine.retry import utcnow

from .readers import GoogleSaaSReader, GraphSaaSReader, SaaSAdmin
from .service import SyncResult, execute_offboarding, store_inventory

__all__ = [
    "SaaSAdminFactory",
    "default_admin_factory",
    "offboard",
    "run_offboarding",
    "run_sync",
    "set_saas_admin_factory",
    "sync",
]

SaaSAdminFactory = Callable[[Session, ConnectorInstance, SaaSProvider], Awaitable[SaaSAdmin]]


class SaaSConfigurationError(Exception):
    """The admin connector has no usable credential or configuration."""


async def default_admin_factory(
    session: Session, connector: ConnectorInstance, provider: SaaSProvider
) -> SaaSAdmin:
    tenant = session.get(Tenant, connector.tenant_id)
    credential = (
        session.get(Credential, connector.credential_id) if connector.credential_id else None
    )
    if tenant is None or credential is None:
        raise SaaSConfigurationError(f"connector {connector.id} has no credential")
    secret = json.loads(CredentialStore.from_environment().open(tenant, connector.id, credential))
    token = secret.get("access_token") if isinstance(secret, dict) else None
    if not isinstance(token, str) or not token:
        raise SaaSConfigurationError(f"connector {connector.id} credential has no access_token")
    if provider is SaaSProvider.MICROSOFT:
        return GraphSaaSReader(token)
    config = connector.config_json or {}
    customer_id = config.get("customer_id") or config.get("domain")
    if not isinstance(customer_id, str) or not customer_id:
        raise SaaSConfigurationError(f"connector {connector.id} needs config.customer_id")
    products = config.get("products") or ["Google-Apps"]
    return GoogleSaaSReader(token, customer_id=customer_id, products=[str(p) for p in products])


_factory: SaaSAdminFactory = default_admin_factory


def set_saas_admin_factory(factory: SaaSAdminFactory | None) -> None:
    global _factory
    _factory = factory or default_admin_factory


def _connector(session: Session, connector_id: uuid.UUID) -> ConnectorInstance:
    connector = session.get(ConnectorInstance, connector_id)
    if connector is None:
        raise LookupError(f"connector {connector_id} not found")
    return connector


async def run_sync(
    connector_id: uuid.UUID,
    provider: SaaSProvider,
    session_factory: Callable[[], Session],
    factory: SaaSAdminFactory,
    *,
    days: int,
    clock: Callable[[], datetime] = utcnow,
) -> SyncResult:
    with session_factory() as session:
        connector = _connector(session, connector_id)
        admin = await factory(session, connector, provider)
        try:
            inventory = await admin.read()
        finally:
            await admin.aclose()
        result = store_inventory(session, connector, inventory, clock(), days)
        AuditLog(session).record(
            "saas.synced",
            "saas-manager",
            tenant_id=connector.tenant_id,
            connector_id=str(connector.id),
            provider=provider.value,
            apps=result.apps,
            licenses=result.licenses,
            inactive=result.inactive,
            inactive_days=days,
        )
        session.commit()
        return result


async def run_offboarding(
    plan_id: uuid.UUID,
    session_factory: Callable[[], Session],
    factory: SaaSAdminFactory,
    *,
    clock: Callable[[], datetime] = utcnow,
) -> OffboardingPlan:
    with session_factory() as session:
        plan = session.get(OffboardingPlan, plan_id)
        if plan is None:
            raise LookupError(f"offboarding plan {plan_id} not found")
        if plan.status is not OffboardingStatus.RUNNING:
            return plan  # not confirmed, or already finished: nothing to run
        connector = _connector(session, plan.connector_id)
        admin = await factory(session, connector, plan.provider)
        try:
            await execute_offboarding(session, plan, admin, clock())
        finally:
            await admin.aclose()
        AuditLog(session).record(
            "saas.offboarding_finished",
            "saas-manager",
            tenant_id=plan.tenant_id,
            plan_id=str(plan.id),
            user=plan.user,
            status=plan.status.value,
            steps=[{"step": s["step"], "status": s["status"]} for s in plan.steps_json],
        )
        session.commit()
        return plan


def _session() -> Session:
    return Session(get_engine(), expire_on_commit=False)


@celery_app.task(name="ocm.saas.sync")
def sync(connector_id: str, provider: str) -> dict[str, int]:
    """Read and store one admin connector's apps and licenses (Req 17.1-17.3)."""
    result = asyncio.run(
        run_sync(
            uuid.UUID(connector_id),
            SaaSProvider(provider),
            _session,
            _factory,
            days=get_settings().saas_inactive_days,
        )
    )
    return {"apps": result.apps, "licenses": result.licenses, "inactive": result.inactive}


@celery_app.task(name="ocm.saas.offboard")
def offboard(plan_id: str) -> str:
    """Remove the user's licenses and suspend the account, as the plan says (Req 17.4)."""
    plan = asyncio.run(run_offboarding(uuid.UUID(plan_id), _session, _factory))
    return plan.status.value
