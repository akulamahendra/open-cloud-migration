"""``/api/v1/connectors``: Connector instances and their stored credentials (Req 1.2, 1.3).

Credentials are sealed by the Credential_Store with the connector's id in the AAD, so the id
is chosen before sealing. Responses report only ``has_credential`` and the expiry.
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime
from typing import Annotated, Any

from fastapi import APIRouter, Query, Response
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ocm.api.deps import CredentialStoreProviderDep, PageDep, count_rows
from ocm.api.schemas import ConnectorCreate, ConnectorOut, ConnectorUpdate, CredentialPut, Page
from ocm.audit import AuditLog
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.credential_store import CredentialStore
from ocm.db.models import ConnectorInstance, Credential, MigrationJob, Tenant
from ocm.errors import AppError

__all__ = ["router"]

router = APIRouter(prefix="/connectors", tags=["connectors"])

Reader = Annotated[Principal, requires(Permission.CONNECTORS_READ)]
Writer = Annotated[Principal, requires(Permission.CONNECTORS_WRITE)]


def _out(instance: ConnectorInstance, credential: Credential | None) -> ConnectorOut:
    return ConnectorOut(
        id=instance.id,
        name=instance.name,
        type=instance.type,
        plugin_version=instance.plugin_version,
        config=dict(instance.config_json or {}),
        has_credential=credential is not None,
        credential_expires_at=credential.expires_at if credential is not None else None,
        created_at=instance.created_at,
    )


def _connector_or_404(
    session: Session, principal: Principal, connector_id: uuid.UUID
) -> ConnectorInstance:
    instance = session.scalar(
        select(ConnectorInstance).where(
            ConnectorInstance.id == connector_id,
            ConnectorInstance.tenant_id == principal.tenant_id,
        )
    )
    if instance is None:
        raise AppError("CONNECTOR_NOT_FOUND", "errors.connector_not_found", status_code=404)
    return instance


def _credential_of(session: Session, instance: ConnectorInstance) -> Credential | None:
    if instance.credential_id is None:
        return None
    return session.scalar(
        select(Credential).where(
            Credential.id == instance.credential_id,
            Credential.tenant_id == instance.tenant_id,
        )
    )


def _seal(
    session: Session,
    store: CredentialStore,
    principal: Principal,
    connector_id: uuid.UUID,
    secrets: dict[str, Any],
    expires_at: datetime | None,
) -> Credential:
    tenant = session.get(Tenant, principal.tenant_id)
    if tenant is None:  # the principal's tenant always exists (FK on users)
        raise AppError("TENANT_NOT_FOUND", "errors.tenant_not_found", status_code=404)
    plaintext = json.dumps(secrets, separators=(",", ":"), sort_keys=True).encode("utf-8")
    credential = store.seal(tenant, connector_id, plaintext)
    credential.expires_at = expires_at
    session.add(credential)
    session.flush()
    return credential


def _name_taken() -> AppError:
    return AppError("CONNECTOR_NAME_TAKEN", "errors.connector_name_taken", status_code=409)


def _flush_unique_name(session: Session) -> None:
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        raise _name_taken() from None


@router.get("")
def list_connectors(
    principal: Reader,
    session: SessionDep,
    page: PageDep,
    connector_type: Annotated[str | None, Query(alias="type", max_length=100)] = None,
) -> Page[ConnectorOut]:
    stmt = select(ConnectorInstance).where(ConnectorInstance.tenant_id == principal.tenant_id)
    if connector_type is not None:
        stmt = stmt.where(ConnectorInstance.type == connector_type)
    total = count_rows(session, stmt)
    rows = session.scalars(
        stmt.order_by(ConnectorInstance.name, ConnectorInstance.id)
        .limit(page.limit)
        .offset(page.offset)
    ).all()
    credential_ids = [r.credential_id for r in rows if r.credential_id is not None]
    credentials = {
        c.id: c
        for c in session.scalars(
            select(Credential).where(
                Credential.id.in_(credential_ids), Credential.tenant_id == principal.tenant_id
            )
        )
    }
    items = [_out(r, credentials.get(r.credential_id) if r.credential_id else None) for r in rows]
    return Page(items=items, total=total, limit=page.limit, offset=page.offset)


@router.post("", status_code=201)
def create_connector(
    principal: Writer,
    body: ConnectorCreate,
    session: SessionDep,
    stores: CredentialStoreProviderDep,
) -> ConnectorOut:
    if session.scalar(
        select(ConnectorInstance.id).where(
            ConnectorInstance.tenant_id == principal.tenant_id,
            ConnectorInstance.name == body.name,
        )
    ):
        raise _name_taken()
    connector_id = uuid.uuid4()  # bound into the credential AAD, so chosen before sealing
    credential = None
    if body.credentials is not None:
        credential = _seal(
            session,
            stores(),
            principal,
            connector_id,
            body.credentials,
            body.credentials_expires_at,
        )
    instance = ConnectorInstance(
        id=connector_id,
        tenant_id=principal.tenant_id,
        name=body.name,
        type=body.type,
        plugin_version=body.plugin_version,
        config_json=body.config,
        credential_id=credential.id if credential is not None else None,
    )
    session.add(instance)
    _flush_unique_name(session)
    AuditLog(session).record(
        "connector.created",
        principal.email,
        tenant_id=principal.tenant_id,
        connector_id=str(connector_id),
        name=body.name,
        type=body.type,
        has_credential=credential is not None,
    )
    session.commit()
    return _out(instance, credential)


@router.get("/{connector_id}")
def get_connector(principal: Reader, connector_id: uuid.UUID, session: SessionDep) -> ConnectorOut:
    instance = _connector_or_404(session, principal, connector_id)
    return _out(instance, _credential_of(session, instance))


@router.patch("/{connector_id}")
def update_connector(
    principal: Writer, connector_id: uuid.UUID, body: ConnectorUpdate, session: SessionDep
) -> ConnectorOut:
    instance = _connector_or_404(session, principal, connector_id)
    changed: list[str] = []
    if body.name is not None and body.name != instance.name:
        instance.name = body.name
        changed.append("name")
    if body.config is not None:
        instance.config_json = body.config
        changed.append("config")
    _flush_unique_name(session)
    AuditLog(session).record(
        "connector.updated",
        principal.email,
        tenant_id=principal.tenant_id,
        connector_id=str(connector_id),
        fields=changed,
    )
    session.commit()
    return _out(instance, _credential_of(session, instance))


@router.put("/{connector_id}/credential")
def put_credential(
    principal: Writer,
    connector_id: uuid.UUID,
    body: CredentialPut,
    session: SessionDep,
    stores: CredentialStoreProviderDep,
) -> ConnectorOut:
    """Stores new credentials for the connector, replacing any previous ones."""
    instance = _connector_or_404(session, principal, connector_id)
    previous = _credential_of(session, instance)
    credential = _seal(session, stores(), principal, instance.id, body.credentials, body.expires_at)
    instance.credential_id = credential.id
    session.flush()
    if previous is not None:
        session.delete(previous)
    AuditLog(session).record(
        "connector.credential_replaced" if previous else "connector.credential_set",
        principal.email,
        tenant_id=principal.tenant_id,
        connector_id=str(connector_id),
    )
    session.commit()
    return _out(instance, credential)


@router.delete("/{connector_id}", status_code=204)
def delete_connector(principal: Writer, connector_id: uuid.UUID, session: SessionDep) -> Response:
    instance = _connector_or_404(session, principal, connector_id)
    in_use = session.scalar(
        select(MigrationJob.id)
        .where(
            MigrationJob.tenant_id == principal.tenant_id,
            or_(MigrationJob.source_conn == instance.id, MigrationJob.dest_conn == instance.id),
        )
        .limit(1)
    )
    if in_use is not None:
        raise AppError(
            "CONNECTOR_IN_USE",
            "errors.connector_in_use",
            status_code=409,
            details={"job_id": str(in_use)},
        )
    credential = _credential_of(session, instance)
    session.delete(instance)
    session.flush()
    if credential is not None:
        session.delete(credential)
    AuditLog(session).record(
        "connector.deleted",
        principal.email,
        tenant_id=principal.tenant_id,
        connector_id=str(connector_id),
        name=instance.name,
    )
    session.commit()
    return Response(status_code=204)
