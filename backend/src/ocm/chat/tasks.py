"""Celery task for chat jobs: one ChatMigrator pass per call (Req 16).

``chat_pass(job_id)`` migrates the channels mapped in ``options_json["chat"]["channels"]``
of a ``kind=chat`` job. Authors resolve through the job's confirmed and valid
User_Mappings; others post as ``options_json["chat"]["fallback_account"]``. Written
messages are recorded in ``chat_message_index``, so a re-run writes only what is missing.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import datetime

from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.celery_app import celery_app
from ocm.db.models import JobKind, MigrationJob
from ocm.db.session import get_engine
from ocm.engine.dispatch import JobNotFoundError
from ocm.engine.passes import fail_pass, finish_pass
from ocm.engine.providers import provider_session
from ocm.engine.retry import utcnow
from ocm.engine.tasks import ConnectorResolver, get_connector_resolver
from ocm.mail.tasks import resolve_client

from .mapping import AuthorResolver
from .migrator import ChatMigrator, ChatOptions, ChatPassResult, SqlChatIndex

__all__ = ["chat_pass", "run_chat_pass"]


async def run_chat_pass(
    job_id: uuid.UUID,
    session_factory: Callable[[], Session],
    resolver: ConnectorResolver,
    clock: Callable[[], datetime] = utcnow,
) -> ChatPassResult:
    async with provider_session(session_factory) as session:
        try:
            job = session.get(MigrationJob, job_id)
            if job is None:
                raise JobNotFoundError(job_id)
            if job.kind is not JobKind.CHAT:
                raise ValueError(f"job {job_id} is a {job.kind.value} job, not chat")
            options = ChatOptions.from_options(job.options_json)
            source = await resolve_client(session, resolver, job.source_conn, job.tenant_id)
            dest = await resolve_client(session, resolver, job.dest_conn, job.tenant_id)
            authors = AuthorResolver.from_session(session, job.id, options.fallback_account)
            index = SqlChatIndex(session, tenant_id=job.tenant_id, job_id=job.id)
            migrator = ChatMigrator(source, dest, options, authors, index, commit=session.commit)
            result = await migrator.run()
            finish_pass(job, clock())
            AuditLog(session).record(
                "chat.pass",
                "chat-migrator",
                tenant_id=job.tenant_id,
                job_id=str(job.id),
                channels=result.channels,
                written=result.written,
                fallback_authors=result.fallback_authors,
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


@celery_app.task(name="ocm.chat.chat_pass")
def chat_pass(job_id: str) -> dict[str, int]:
    """Migrate the job's mapped channels with threads, attachments and authors (Req 16)."""
    result = asyncio.run(run_chat_pass(uuid.UUID(job_id), _session, get_connector_resolver()))
    return {
        "channels": result.channels,
        "written": result.written,
        "duplicates": result.duplicates,
        "fallback_authors": result.fallback_authors,
        "failed": result.failed,
    }
