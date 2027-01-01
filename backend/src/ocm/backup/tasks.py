"""Celery task that beat triggers on ``OCM_BACKUP_SCHEDULE`` (Req 14.4, 27.7)."""

from __future__ import annotations

from ocm.backup.schedule import BACKUP_TASK
from ocm.backup.service import create_backup, prune_backups
from ocm.celery_app import celery_app
from ocm.config import get_settings
from ocm.credential_store import load_kek


@celery_app.task(name=BACKUP_TASK, acks_late=False)
def run_backup() -> dict[str, object]:
    """Create an encrypted backup, then prune to the newest ``OCM_BACKUP_RETAIN``.

    Pruning runs only after a successful backup, so a failing ``pg_dump`` never deletes
    older backups. ``acks_late`` is off: a backup interrupted by a crash is not retried
    on redelivery; the next scheduled run takes a fresh one.
    """
    settings = get_settings()
    info = create_backup(settings.backup_dir, load_kek(), settings.database_url)
    pruned = prune_backups(settings.backup_dir, settings.backup_retain)
    return {"id": info.id, "size": info.size, "pruned": [b.id for b in pruned]}
