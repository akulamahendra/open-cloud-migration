"""Celery application on the Redis broker. Task modules are added to `include` as they are built."""

from __future__ import annotations

from typing import Any

from celery import Celery
from celery.signals import celeryd_after_setup, worker_process_init

from ocm.backup.schedule import TASK_ROUTES as BACKUP_TASK_ROUTES
from ocm.backup.schedule import beat_schedule as backup_beat_schedule
from ocm.config import get_settings
from ocm.plugins import worker as _plugin_loader  # noqa: F401 - loads plugins on worker_init

DISPATCH_SWEEP_SECONDS = 15.0
LEASE_SWEEP_SECONDS = 60.0
THROUGHPUT_STEP_SECONDS = 10.0
RETENTION_SCHEDULE_SECONDS = 24 * 3600.0
GITOPS_SWEEP_SECONDS = 60.0
# celery beat also evaluates the PostgreSQL ``schedules`` table (Req 9).
BEAT_SCHEDULER = "ocm.scheduling.beat:DatabaseScheduler"


def create_celery_app() -> Celery:
    settings = get_settings()
    app = Celery(
        "ocm",
        broker=settings.redis_url,
        backend=settings.redis_url,
        include=[
            "ocm.engine.tasks",
            "ocm.engine.database",
            "ocm.engine.outbox",
            "ocm.backup.tasks",
            "ocm.throughput.tasks",
            "ocm.reports.tasks",
            "ocm.mail.tasks",
            "ocm.chat.tasks",
            "ocm.saas.tasks",
            "ocm.healing.tasks",
            "ocm.runbooks.tasks",
        ],
    )
    app.conf.update(
        task_serializer="json",
        result_serializer="json",
        accept_content=["json"],
        timezone="UTC",
        enable_utc=True,
        # Item state lives in PostgreSQL; acknowledge after completion so a crashed
        # worker's task is redelivered (Requirement 2.13).
        task_acks_late=True,
        task_reject_on_worker_lost=True,
        worker_prefetch_multiplier=1,
        beat_scheduler=BEAT_SCHEDULER,
        beat_schedule={
            # Picks up newly enumerated, resumed, and backed-off items, so control commands
            # and retries take effect within 30 s (Req 9.4).
            "recover-dispatch": {"task": "ocm.engine.recover_dispatch", "schedule": 30.0},
            "dispatch-active-jobs": {
                "task": "ocm.engine.dispatch_active_jobs",
                "schedule": DISPATCH_SWEEP_SECONDS,
            },
            # Resets in_progress items whose worker died (Req 2.13).
            "reset-stale-items": {
                "task": "ocm.engine.reset_stale",
                "schedule": LEASE_SWEEP_SECONDS,
            },
            # GitOps: committed Runbook changes become pending plans (Req 22.7).
            "gitops-poll": {
                "task": "ocm.runbooks.gitops_poll",
                "schedule": GITOPS_SWEEP_SECONDS,
            },
            # Adaptive concurrency per provider account (Req 10).
            "throughput-step": {
                "task": "ocm.throughput.step",
                "schedule": THROUGHPUT_STEP_SECONDS,
            },
        },
    )
    # Backups run on their own queue, consumed only by the beat service (Req 27.7).
    # Merged after update() so other schedule entries and routes are kept.
    # Engine tasks of a job routed under a Residency_Policy go to its region queue (Req 14.1).
    app.conf.task_routes = (
        {**BACKUP_TASK_ROUTES},
        "ocm.compliance.residency.route_engine_task",
        *(
            [
                {
                    "ocm.mail.*": {"queue": "mail"},
                    "ocm.chat.*": {"queue": "chat"},
                    "ocm.engine.database_*": {"queue": "database"},
                    "ocm.engine.transfer_item": {"queue": "files"},
                }
            ]
            if settings.split_queues
            else []
        ),
    )
    if settings.item_retention_days is not None:
        app.conf.beat_schedule = {
            **app.conf.beat_schedule,
            "retention-purge": {
                "task": "ocm.compliance.retention_purge",
                "schedule": RETENTION_SCHEDULE_SECONDS,
            },
        }
    if settings.backup_enabled:
        app.conf.beat_schedule = {
            **app.conf.beat_schedule,
            **backup_beat_schedule(settings.backup_schedule),
        }
    return app


celery_app = create_celery_app()


@celeryd_after_setup.connect
def _consume_region_queue(sender: str, instance: Any, **_: Any) -> None:
    """A worker with ``OCM_WORKER_REGION`` also consumes ``q.<region>`` (Req 14.1)."""
    region = get_settings().worker_region
    if region:
        instance.app.amqp.queues.select_add(f"q.{region}")


@worker_process_init.connect
def _worker_tracing(**_: Any) -> None:
    import os

    if os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        from opentelemetry.instrumentation.celery import CeleryInstrumentor

        from ocm.tracing import provider

        instrumentor = CeleryInstrumentor()  # type: ignore[no-untyped-call]
        instrumentor.instrument(tracer_provider=provider("ocm-worker"))
