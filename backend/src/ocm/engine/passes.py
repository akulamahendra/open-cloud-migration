"""Which worker task runs a job's first pass and its Delta_Passes (Req 2.2, 7.1, 15, 16).

Relational jobs use a dedicated create-only snapshot task.
Storage jobs enumerate into ``migration_items`` and are transferred item by
item (``ocm.engine.enumerate_job``, then ``ocm.engine.delta_pass``). Mail and chat jobs run
one migrator pass per call (``ocm.mail.mail_pass``, ``ocm.chat.chat_pass``); the same task
serves the first pass and every Delta_Pass, because the message indexes make a repeated
pass transfer only what the destination lacks.

The kind comes from the job's connectors: a connector type registered by a plugin carries
its ``kind``, and the built-in mail and chat connectors are known by their type names. When
the connectors name no mail or chat kind, the job's own ``kind`` decides.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Final

from sqlalchemy.orm import Session

from ocm.db.models import ConnectorInstance, JobKind, JobStatus, MigrationJob
from ocm.plugins.registry import connector_registry

__all__ = [
    "BUILTIN_CONNECTOR_KINDS",
    "CHAT_PASS_TASK",
    "DELTA_PASS_TASK",
    "ENUMERATE_TASK",
    "MAIL_PASS_TASK",
    "connector_kind",
    "delta_task_name",
    "fail_pass",
    "finish_pass",
    "job_pass_kind",
    "start_task_name",
]

# Celery task names (not secrets).
ENUMERATE_TASK: Final = "ocm.engine.enumerate_job"
DELTA_PASS_TASK: Final = "ocm.engine.delta_pass"  # noqa: S105
MAIL_PASS_TASK: Final = "ocm.mail.mail_pass"  # noqa: S105
CHAT_PASS_TASK: Final = "ocm.chat.chat_pass"  # noqa: S105

BUILTIN_CONNECTOR_KINDS: Final[dict[str, JobKind]] = {
    "gmail": JobKind.MAIL,
    "exchange": JobKind.MAIL,
    "imap": JobKind.MAIL,
    "slack": JobKind.CHAT,
    "teams": JobKind.CHAT,
    "google_chat": JobKind.CHAT,
}

_PASS_KINDS: Final = frozenset({JobKind.MAIL, JobKind.CHAT})


def connector_kind(connector_type: str) -> JobKind | None:
    """Kind of a connector type, or ``None`` when the type is unknown here."""
    entry = connector_registry.get(connector_type)
    if entry is not None:
        try:
            return JobKind(entry.kind)
        except ValueError:
            return None
    return BUILTIN_CONNECTOR_KINDS.get(connector_type)


def job_pass_kind(session: Session, job: MigrationJob) -> JobKind:
    """The kind that picks the job's worker task (module docstring)."""
    if job.kind is JobKind.DATABASE:
        return JobKind.DATABASE
    known: set[JobKind] = set()
    for conn_id in (job.source_conn, job.dest_conn):
        instance = session.get(ConnectorInstance, conn_id)
        if instance is not None and (kind := connector_kind(instance.type)) is not None:
            known.add(kind)
    pass_kinds = known & _PASS_KINDS
    if len(pass_kinds) == 1:
        return next(iter(pass_kinds))
    return job.kind


def start_task_name(kind: JobKind) -> str:
    if kind is JobKind.DATABASE:
        return "ocm.engine.database_snapshot"
    if kind is JobKind.MAIL:
        return MAIL_PASS_TASK
    if kind is JobKind.CHAT:
        return CHAT_PASS_TASK
    return ENUMERATE_TASK


def delta_task_name(kind: JobKind) -> str:
    if kind is JobKind.DATABASE:
        return "ocm.engine.database_delta"
    if kind in _PASS_KINDS:
        return start_task_name(kind)
    return DELTA_PASS_TASK


_ACTIVE: Final = frozenset({JobStatus.ENUMERATING, JobStatus.RUNNING})


def finish_pass(job: MigrationJob, now: datetime) -> None:
    """Record a successful mail or chat pass; a started job becomes ``completed``."""
    job.last_pass_at = now
    if job.status in _ACTIVE:
        job.status = JobStatus.COMPLETED
        job.finished_at = now


def fail_pass(session: Session, job_id: uuid.UUID, now: datetime) -> None:
    """Mark a started job ``failed`` after its pass raised (the caller rolled back)."""
    try:
        job = session.get(MigrationJob, job_id, populate_existing=True)
        if job is not None and job.status in _ACTIVE:
            job.status = JobStatus.FAILED
            job.finished_at = now
            session.commit()
    except Exception:  # the original error is what the caller re-raises
        session.rollback()
