"""The Throughput_Controller loop over running adaptive jobs (Req 10.1-10.5).

Each run (every :data:`~ocm.throughput.controller.STEP_SECONDS`, from celery beat) takes
one :func:`~ocm.throughput.controller.step` per (job, provider account) for every
``enumerating`` or ``running`` job with ``adaptive`` enabled, between the job's
``concurrency_min`` and ``concurrency_max``. The job's limit, written to the
:class:`~ocm.engine.control_store.ControlStore` where the dispatcher reads it, is the
smallest of its accounts' values: the most constrained provider sets the pace. Every
change is stored as a ``concurrency_events`` row with timestamp, account, old and new value,
and trigger (Req 10.5). Jobs that are not adaptive keep their configured limit.

The shared budget per provider account across jobs (Req 10.4) is enforced by the
dispatcher's account slots, so the per-job limits here only ever draw from it.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.db.models import MigrationJob
from ocm.db.scheduling import ConcurrencyEvent
from ocm.engine.control_store import ControlStore
from ocm.engine.dispatch import CLAIMABLE_JOB_STATUSES
from ocm.engine.retry import utcnow
from ocm.throughput.controller import TCConfig, TCState, step
from ocm.throughput.store import StoredState, ThroughputStore

__all__ = ["run_controller"]

_log = structlog.get_logger(__name__)


def _accounts(job: MigrationJob) -> list[str]:
    return list(dict.fromkeys((str(job.source_conn), str(job.dest_conn))))


def run_controller(
    session: Session,
    control: ControlStore,
    metrics: ThroughputStore,
    *,
    clock: Callable[[], datetime] = utcnow,
) -> list[ConcurrencyEvent]:
    """One controller pass; commits the recorded events and returns them."""
    now_dt = clock()
    now = now_dt.timestamp()
    jobs = list(
        session.scalars(
            select(MigrationJob).where(MigrationJob.status.in_(list(CLAIMABLE_JOB_STATUSES)))
        )
    )
    events: list[ConcurrencyEvent] = []
    limits: dict[uuid.UUID, int | None] = {}
    for job in jobs:
        if not job.adaptive:
            if control.get_limit(job.id) is not None:
                limits[job.id] = None
            continue
        try:
            cfg = TCConfig.for_job(job.concurrency_min, job.concurrency_max, job.options_json)
        except (TypeError, ValueError) as exc:
            _log.warning("throughput_config_invalid", job_id=str(job.id), error=str(exc))
            continue
        values: list[int] = []
        for account in _accounts(job):
            stored = metrics.get_state(job.id, account) or StoredState(
                concurrency=cfg.max, quiet_seconds=0.0, last_step_at=now, last_change_at=now
            )
            window = metrics.metrics(
                account, max(now - cfg.window_seconds, stored.last_change_at), now
            )
            state, change = step(
                TCState(stored.concurrency, stored.quiet_seconds),
                window,
                cfg,
                elapsed=now - stored.last_step_at,
            )
            last_change = stored.last_change_at
            if change is not None:
                last_change = now
                event = ConcurrencyEvent(
                    tenant_id=job.tenant_id,
                    ts=now_dt,
                    job_id=job.id,
                    connector_account=account,
                    old=change.old,
                    new=change.new,
                    trigger=change.trigger,
                )
                session.add(event)
                events.append(event)
                _log.info(
                    "concurrency_changed", job_id=str(job.id), account=account,
                    old=change.old, new=change.new, trigger=change.trigger,
                    requests=window.requests, rate_limited=window.rate_limited,
                )  # fmt: skip
            metrics.set_state(
                job.id,
                account,
                StoredState(state.concurrency, state.quiet_seconds, now, last_change),
            )
            values.append(state.concurrency)
        limits[job.id] = min(values)
    session.commit()
    for job_id, limit in limits.items():
        control.set_limit(job_id, limit)
    return events
