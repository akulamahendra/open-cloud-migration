"""Pause, resume, and cancel a Migration_Job (Req 9.4).

Each command updates ``migration_jobs.status`` in PostgreSQL, commits, then writes the job
flag in the :class:`~ocm.engine.control_store.ControlStore`. The dispatcher reads both
before every claim and stops on either, so a pause or cancel takes effect at the next claim
even if one of the two writes is late. Items already ``in_progress`` finish their transfer;
no new item starts. With the periodic dispatch sweep and the lease reset this keeps the
effect of each command within 30 seconds.

Resume clears the flag after the status is back to ``running``; the caller then schedules
a dispatch (the ``ocm.engine`` tasks do this). Repeating a command that already holds is a
no-op that re-writes the flag, which repairs a store that lost it.
"""

from __future__ import annotations

import enum
import uuid
from typing import Final

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.db.models import JobStatus, MigrationJob
from ocm.engine.control_store import ControlStore, JobFlag
from ocm.engine.dispatch import JobNotFoundError

__all__ = [
    "ControlCommand",
    "InvalidJobTransitionError",
    "apply_command",
    "cancel_job",
    "pause_job",
    "resume_job",
]

_log = structlog.get_logger(__name__)


class ControlCommand(enum.StrEnum):
    PAUSE = "pause"
    RESUME = "resume"
    CANCEL = "cancel"


# command -> (statuses it applies to, resulting status, flag to write)
_TRANSITIONS: Final[
    dict[ControlCommand, tuple[frozenset[JobStatus], JobStatus, JobFlag | None]]
] = {
    ControlCommand.PAUSE: (
        frozenset({JobStatus.ENUMERATING, JobStatus.RUNNING}),
        JobStatus.PAUSED,
        JobFlag.PAUSED,
    ),
    ControlCommand.RESUME: (frozenset({JobStatus.PAUSED}), JobStatus.RUNNING, None),
    ControlCommand.CANCEL: (
        frozenset({JobStatus.PENDING, JobStatus.ENUMERATING, JobStatus.RUNNING, JobStatus.PAUSED}),
        JobStatus.CANCELLED,
        JobFlag.CANCELLED,
    ),
}


class InvalidJobTransitionError(ValueError):
    def __init__(self, job_id: uuid.UUID, command: ControlCommand, status: JobStatus) -> None:
        super().__init__(f"cannot {command.value} job {job_id} in status {status.value}")
        self.job_id = job_id
        self.command = command
        self.status = status


def apply_command(
    session: Session, store: ControlStore, job_id: uuid.UUID, command: ControlCommand
) -> JobStatus:
    """Apply one control command and return the job's new status."""
    allowed, target, flag = _TRANSITIONS[command]
    job = session.scalars(
        select(MigrationJob).where(MigrationJob.id == job_id).with_for_update()
    ).one_or_none()
    if job is None:
        session.rollback()
        raise JobNotFoundError(job_id)
    previous = job.status
    if previous is not target:
        if previous not in allowed:
            session.rollback()
            raise InvalidJobTransitionError(job_id, command, previous)
        job.status = target
    session.commit()
    store.set_flag(job_id, flag)
    _log.info(
        "job_control",
        job_id=str(job_id),
        command=command.value,
        previous=previous.value,
        status=target.value,
    )
    return target


def pause_job(session: Session, store: ControlStore, job_id: uuid.UUID) -> JobStatus:
    return apply_command(session, store, job_id, ControlCommand.PAUSE)


def resume_job(session: Session, store: ControlStore, job_id: uuid.UUID) -> JobStatus:
    return apply_command(session, store, job_id, ControlCommand.RESUME)


def cancel_job(session: Session, store: ControlStore, job_id: uuid.UUID) -> JobStatus:
    return apply_command(session, store, job_id, ControlCommand.CANCEL)
