"""Transaction-local RLS for authenticated PostgreSQL requests in MSP mode."""

import uuid

from sqlalchemy import Connection, event, text
from sqlalchemy.orm import Session, SessionTransaction

from ocm.config import get_settings


def _scope(session: Session, transaction: SessionTransaction, connection: Connection) -> None:
    _apply(connection, session.info["ocm_tenant"])


def _apply(connection: Connection, tenant: uuid.UUID) -> None:
    connection.exec_driver_sql("SET LOCAL ROLE ocm_scoped")
    connection.execute(
        text("SELECT set_config('ocm.tenant', :tenant, true)"), {"tenant": str(tenant)}
    )


def bind_scope(session: Session, tenant: uuid.UUID) -> None:
    if not get_settings().msp_enabled or session.get_bind().dialect.name != "postgresql":
        return
    connection = session.connection()
    _apply(connection, tenant)
    session.info["ocm_tenant"] = tenant
    if not event.contains(session, "after_begin", _scope):
        event.listen(session, "after_begin", _scope)
