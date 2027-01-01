"""Beat schedule entry and queue for the backup task (Req 27.7).

Backups run on their own queue, consumed only by the single ``beat`` service (which runs
``celery worker --beat --queues=ocm.backup --concurrency=1``). Only that container mounts
the backup volume and the PostgreSQL client tools, a Kubernetes ReadWriteOnce volume is
enough, and two backups never run at once.
"""

from __future__ import annotations

from typing import Any, Final

from celery.schedules import crontab

BACKUP_QUEUE: Final = "ocm.backup"
BACKUP_TASK: Final = "ocm.backup.run"


def parse_crontab(expression: str) -> crontab:
    """Parse a five-field cron expression (minute hour day-of-month month day-of-week)."""
    fields = expression.split()
    if len(fields) != 5:
        raise ValueError(
            f"backup schedule must have 5 cron fields, got {len(fields)}: {expression!r}"
        )
    minute, hour, day_of_month, month_of_year, day_of_week = fields
    return crontab(
        minute=minute,
        hour=hour,
        day_of_month=day_of_month,
        month_of_year=month_of_year,
        day_of_week=day_of_week,
    )


def beat_schedule(expression: str) -> dict[str, dict[str, Any]]:
    return {
        "backup": {
            "task": BACKUP_TASK,
            "schedule": parse_crontab(expression),
            "options": {"queue": BACKUP_QUEUE},
        }
    }


TASK_ROUTES: Final = {BACKUP_TASK: {"queue": BACKUP_QUEUE}}
