"""Celery task for mail jobs: one MailMigrator pass per call (Req 15).

``mail_pass(job_id)`` runs the first pass of a ``kind=mail`` job and every Delta_Pass after
it: the Message-ID index in ``mail_message_index`` makes repeated passes transfer only the
messages the destination does not hold yet (Req 15.6). Connectors come from the resolver
installed with :func:`ocm.engine.tasks.set_connector_resolver`.

Options come from ``MigrationJob.options_json["mail"]`` (see
:meth:`ocm.mail.migrator.MailOptions.from_options`): ``label_strategy``,
``received_after``, ``received_before``, ``include_folders``, ``exclude_folders``,
``include_calendar``, ``include_contacts``, ``seed_from_destination`` and ``mailbox`` (the
index partition; defaults to the source connector id). ``scope_json["root_ids"]`` limits
the pass to the listed source folders or labels.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import datetime

from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.celery_app import celery_app
from ocm.connectors.client import ConnectorClient
from ocm.connectors.interface import Scope
from ocm.db.models import ConnectorInstance, JobKind, MigrationJob
from ocm.db.session import get_engine
from ocm.engine.dispatch import JobNotFoundError
from ocm.engine.passes import fail_pass, finish_pass
from ocm.engine.providers import provider_session
from ocm.engine.retry import utcnow
from ocm.engine.tasks import ConnectorResolver, get_connector_resolver

from .dedupe import SqlMessageIdIndex
from .migrator import MailMigrator, MailOptions, MailPassResult

__all__ = ["mail_pass", "resolve_client", "run_mail_pass"]


async def resolve_client(
    session: Session, resolver: ConnectorResolver, connector_id: uuid.UUID, tenant_id: uuid.UUID
) -> ConnectorClient:
    instance = session.get(ConnectorInstance, connector_id)
    if (
        instance is None or instance.tenant_id != tenant_id
    ):  # FK is RESTRICT, so this means a broken database
        raise LookupError(f"connector {connector_id} not found")
    client = await resolver(session, instance)
    if not isinstance(client, ConnectorClient):
        raise TypeError(f"resolver returned {type(client).__name__}, expected ConnectorClient")
    return client


def scope_of(job: MigrationJob) -> Scope:
    roots = job.scope_json.get("root_ids") or []
    return Scope(root_ids=tuple(str(r) for r in roots))


async def run_mail_pass(
    job_id: uuid.UUID,
    session_factory: Callable[[], Session],
    resolver: ConnectorResolver,
    clock: Callable[[], datetime] = utcnow,
) -> MailPassResult:
    async with provider_session(session_factory) as session:
        try:
            job = session.get(MigrationJob, job_id)
            if job is None:
                raise JobNotFoundError(job_id)
            if job.kind is not JobKind.MAIL:
                raise ValueError(f"job {job_id} is a {job.kind.value} job, not mail")
            options = MailOptions.from_options(job.options_json)
            source = await resolve_client(session, resolver, job.source_conn, job.tenant_id)
            dest = await resolve_client(session, resolver, job.dest_conn, job.tenant_id)
            mailbox = options.mailbox or str(job.source_conn)
            index = SqlMessageIdIndex(
                session, tenant_id=job.tenant_id, job_id=job.id, mailbox=mailbox
            )
            migrator = MailMigrator(source, dest, options, index, commit=session.commit)
            result = await migrator.run(scope_of(job))
            finish_pass(job, clock())
            AuditLog(session).record(
                "mail.pass",
                "mail-migrator",
                tenant_id=job.tenant_id,
                job_id=str(job.id),
                written=result.written,
                duplicates=result.duplicates,
                filtered=result.filtered,
                failed=result.failed,
            )
            session.commit()
            return result
        except BaseException:
            session.rollback()
            fail_pass(session, job_id, clock())
            raise


def _session() -> Session:
    return Session(get_engine(), expire_on_commit=False)


@celery_app.task(name="ocm.mail.mail_pass")
def mail_pass(job_id: str) -> dict[str, int]:
    """Migrate the messages, folders, events and contacts the destination lacks (Req 15)."""
    result = asyncio.run(run_mail_pass(uuid.UUID(job_id), _session, get_connector_resolver()))
    return {
        "seen": result.seen,
        "written": result.written,
        "duplicates": result.duplicates,
        "filtered": result.filtered,
        "failed": result.failed,
    }
