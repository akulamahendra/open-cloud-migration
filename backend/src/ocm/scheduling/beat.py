"""celery-beat scheduler that also runs the ``schedules`` table (Req 9.1-9.3).

``celery_app`` sets ``beat_scheduler`` to :class:`DatabaseScheduler`, so the beat service
evaluates PostgreSQL schedules every :data:`EVALUATE_SECONDS` next to the static beat
entries (dispatch sweep, lease reset, backups, Throughput_Controller).
"""

from __future__ import annotations

import time
import uuid
from typing import Any, Final

import structlog
from celery import beat
from sqlalchemy.orm import Session

from ocm.config import get_settings
from ocm.db.models import JobKind
from ocm.db.session import get_engine
from ocm.engine.control_store import ControlStore, RedisControlStore
from ocm.engine.passes import delta_task_name, start_task_name
from ocm.scheduling.service import ScheduleActions, evaluate_schedules

__all__ = ["EVALUATE_SECONDS", "CeleryScheduleActions", "DatabaseScheduler"]

_log = structlog.get_logger(__name__)

EVALUATE_SECONDS: Final = 15.0
"""How often schedules are evaluated; a schedule fires at most this late."""


class CeleryScheduleActions:
    """Sends the engine tasks by name."""

    def __init__(self, app: Any) -> None:
        self._app = app

    def start_job(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None:
        self._app.send_task(start_task_name(kind), args=(str(job_id),))

    def start_delta(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None:
        self._app.send_task(delta_task_name(kind), args=(str(job_id),))

    def dispatch_job(self, job_id: uuid.UUID) -> None:
        self._app.send_task("ocm.engine.dispatch", args=(str(job_id),))


class DatabaseScheduler(beat.PersistentScheduler):
    """PersistentScheduler plus :func:`~ocm.scheduling.service.evaluate_schedules`."""

    def __init__(self, *args: Any, **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._next_evaluation = 0.0
        self._store: ControlStore | None = None
        self._actions: ScheduleActions = CeleryScheduleActions(self.app)

    def evaluate(self) -> int:
        """Run due schedules once; returns how many firings there were."""
        if self._store is None:
            self._store = RedisControlStore.from_url(get_settings().redis_url)
        with Session(get_engine(), expire_on_commit=False) as session:
            return len(evaluate_schedules(session, self._store, self._actions))

    def tick(self, *args: Any, **kwargs: Any) -> float:
        now = time.monotonic()
        if now >= self._next_evaluation:
            self._next_evaluation = now + EVALUATE_SECONDS
            try:
                self.evaluate()
            except Exception:  # a database outage must not stop the static beat entries
                _log.exception("schedule_evaluation_failed")
        delay = super().tick(*args, **kwargs)
        return min(delay, max(self._next_evaluation - time.monotonic(), 0.0))
