"""Schedules, concurrency events, and Batch rollbacks (Phases 4 and 5).

- :class:`Schedule` (Req 9.1-9.3): when the Scheduler starts a job or a Delta_Pass. ``kind``
  ``at`` runs once at ``expr`` (a local ISO 8601 date-time), ``cron`` on the five-field
  ``expr``, and ``window`` opens at ``window_start`` on the days of week in ``expr`` (a cron
  day-of-week field) and pauses the job at ``window_end``. Every time is wall-clock time in
  the IANA zone ``tz``; ``next_run_at`` and ``window_ends_at`` are the UTC instants.
- :class:`ConcurrencyEvent` (Req 10.5): one row per Throughput_Controller change.
- :class:`RollbackRun` (Req 8.2-8.6): one requested rollback of a Batch and its report.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, Index, Integer, String, Text, func
from sqlalchemy.orm import Mapped, mapped_column

from ocm.db.base import Base
from ocm.db.models import TenantScoped, _enum
from ocm.db.types import JSONType

__all__ = [
    "ConcurrencyEvent",
    "RollbackRun",
    "RollbackStatus",
    "Schedule",
    "ScheduleAction",
    "ScheduleKind",
]


class ScheduleKind(enum.StrEnum):
    AT = "at"
    CRON = "cron"
    WINDOW = "window"


class ScheduleAction(enum.StrEnum):
    RUN = "run"  # start the job (or resume it when a window opens on a paused job)
    DELTA = "delta"  # start a Delta_Pass of a completed job


class RollbackStatus(enum.StrEnum):
    REQUESTED = "requested"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"


class Schedule(TenantScoped, Base):
    __tablename__ = "schedules"
    __table_args__ = (Index("ix_schedules_enabled_next_run_at", "enabled", "next_run_at"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("migration_jobs.id", ondelete="CASCADE"), index=True
    )
    kind: Mapped[ScheduleKind] = mapped_column(_enum(ScheduleKind, "schedule_kind"))
    action: Mapped[ScheduleAction] = mapped_column(_enum(ScheduleAction, "schedule_action"))
    expr: Mapped[str] = mapped_column(String(200))
    tz: Mapped[str] = mapped_column(String(64))
    window_start: Mapped[str | None] = mapped_column(String(5))  # "HH:MM"
    window_end: Mapped[str | None] = mapped_column(String(5))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    next_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # End of the window the Scheduler opened last; at this instant it pauses the job.
    window_ends_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    last_outcome: Mapped[str | None] = mapped_column(String(64))
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class ConcurrencyEvent(TenantScoped, Base):
    __tablename__ = "concurrency_events"
    __table_args__ = (Index("ix_concurrency_events_job_id_ts", "job_id", "ts"),)

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    ts: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("migration_jobs.id", ondelete="CASCADE"))
    # The ConnectorInstance (provider account) whose responses triggered the change.
    connector_account: Mapped[str] = mapped_column(String(64))
    old: Mapped[int] = mapped_column(Integer)
    new: Mapped[int] = mapped_column(Integer)
    trigger: Mapped[str] = mapped_column(String(32))  # rate_limit | quiet


class RollbackRun(TenantScoped, Base):
    __tablename__ = "rollback_runs"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    job_id: Mapped[uuid.UUID] = mapped_column(ForeignKey("migration_jobs.id", ondelete="CASCADE"))
    batch_id: Mapped[uuid.UUID] = mapped_column(
        ForeignKey("batches.id", ondelete="CASCADE"), index=True
    )
    status: Mapped[RollbackStatus] = mapped_column(
        _enum(RollbackStatus, "rollback_status"), default=RollbackStatus.REQUESTED
    )
    requested_by: Mapped[str] = mapped_column(String(320))
    requested_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now()
    )
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    # Outcome counts (Req 8.6) and the per-item rollback report (Req 8.4).
    reversible: Mapped[int] = mapped_column(Integer, default=0)
    irreversible: Mapped[int] = mapped_column(Integer, default=0)
    reversed: Mapped[int] = mapped_column(Integer, default=0)
    failed: Mapped[int] = mapped_column(Integer, default=0)
    items_json: Mapped[list[dict[str, Any]]] = mapped_column(JSONType, default=list)
    error: Mapped[str | None] = mapped_column(Text)
