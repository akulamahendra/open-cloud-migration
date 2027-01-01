"""Celery tasks of Phase 6: assessment, validation, job-finished hooks, retention.

Like :mod:`ocm.engine.tasks`, each task is a thin wrapper over a testable ``run_*`` function
that takes its session factory and collaborators explicitly.

- ``ocm.reports.assess_job``: build an Assessment_Report from source metadata (Req 11).
- ``ocm.engine.validate_job``: run a validation against the destination (Req 13).
- ``ocm.reports.job_finished``: sent by the dispatcher when a job completes. Records the
  finish time and the actual duration, compute hours, and egress next to the latest cost
  estimate (Req 25.4), sends the notification (Req 12.7), and starts the post-migration
  validation unless ``options_json.validation.on_complete`` is false (Req 13.1).
- ``ocm.reports.notify_job``: send a notification for another event (e.g. residency block).
- ``ocm.compliance.retention_purge``: daily purge of old item-level metadata (Req 14.7).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any, Final

import structlog
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.celery_app import celery_app
from ocm.compliance.retention import run_retention
from ocm.config import get_settings
from ocm.cost import record_actuals
from ocm.db.compliance import Report, ReportStatus, ValidationRun
from ocm.db.models import ConnectorInstance, JobKind, JobStatus, MigrationJob, Tenant
from ocm.db.session import get_engine
from ocm.engine.providers import provider_session
from ocm.engine.tasks import ConnectorResolver, get_connector_resolver
from ocm.engine.transfer import TransferOptions
from ocm.engine.validation import ValidationOptions, run_validation
from ocm.mapping.permissions import PermissionTranslator
from ocm.reports.assessment import assess, destination_quota
from ocm.reports.notifier import JobEvent, Notifier, NotifierConfig, summarize
from ocm.reports.service import job_summary, report_digest

__all__ = [
    "ASSESSMENT_ACTOR",
    "NotifierFactory",
    "assess_job",
    "job_finished",
    "load_notifier_config",
    "notify_job",
    "retention_purge",
    "run_assessment",
    "run_job_finished",
    "run_validate_job",
    "validate_job",
]

_log = structlog.get_logger(__name__)

ASSESSMENT_ACTOR: Final = "assessment"
SYSTEM_ACTOR: Final = "system"
NotifierFactory = Callable[[Session, uuid.UUID], Notifier | None]
StartValidation = Callable[[uuid.UUID], None]


def _session() -> Session:
    return Session(get_engine(), expire_on_commit=False)


def _connectors(session: Session, job: MigrationJob) -> tuple[ConnectorInstance, ConnectorInstance]:
    source = session.get(ConnectorInstance, job.source_conn)
    dest = session.get(ConnectorInstance, job.dest_conn)
    if (
        source is None
        or dest is None
        or source.tenant_id != job.tenant_id
        or dest.tenant_id != job.tenant_id
    ):
        raise LookupError(f"connectors of job {job.id} not found")
    return source, dest


def _store_database_report(
    session: Session, report: Report, job: MigrationJob, data: dict[str, Any]
) -> Report:
    report.data_json = data
    report.digest = report_digest(data)
    report.status = ReportStatus.COMPLETED
    report.finished_at = datetime.now(UTC)
    AuditLog(session).record(
        "assessment.completed",
        ASSESSMENT_ACTOR,
        tenant_id=job.tenant_id,
        job_id=str(job.id),
        report_id=str(report.id),
        total_items=data["total_items"],
        total_bytes=0,
        risks=len(data["risks"]),
    )
    session.commit()
    return report


# ----- assessment ---------------------------------------------------------------------


async def run_assessment(
    report_id: uuid.UUID,
    session_factory: Callable[[], Session],
    resolver: ConnectorResolver,
) -> Report:
    """Assess the job of ``report_id`` and store the result on the Report row."""
    from ocm.engine.enumerate import scope_from_json

    async with provider_session(session_factory) as session:
        report = session.get(Report, report_id)
        if report is None:
            raise LookupError(f"report {report_id} not found")
        job = session.get(MigrationJob, report.job_id)
        if job is None:
            raise LookupError(f"migration job {report.job_id} not found")
        report.status = ReportStatus.RUNNING
        session.commit()
        try:
            if job.kind is JobKind.DATABASE:
                from ocm.engine.database import assess_database

                _connectors(session, job)
                data = assess_database(session, job)
                session.rollback()
                return _store_database_report(session, report, job, data)
            source_row, dest_row = _connectors(session, job)
            source = await resolver(session, source_row)
            dest = await resolver(session, dest_row)
            translator = PermissionTranslator.for_job(session, job)
            options = TransferOptions.from_json(job.options_json)
            session.commit()
            result = await assess(
                source,  # type: ignore[arg-type]
                scope_from_json(job.scope_json),
                dest,  # type: ignore[arg-type]
                options=options,
                translator=translator,
                dest_quota_free=await destination_quota(dest),
            )
        except Exception as exc:
            session.rollback()
            report.status = ReportStatus.FAILED
            report.error = type(exc).__name__[:64]
            report.finished_at = datetime.now(UTC)
            session.commit()
            _log.error("assessment_failed", report_id=str(report_id), error=type(exc).__name__)
            raise
        data = result.to_json()
        report.data_json = data
        report.digest = report_digest(data)
        report.status = ReportStatus.COMPLETED
        report.finished_at = datetime.now(UTC)
        AuditLog(session).record(
            "assessment.completed",
            ASSESSMENT_ACTOR,
            tenant_id=job.tenant_id,
            job_id=str(job.id),
            report_id=str(report.id),
            total_items=result.total_items,
            total_bytes=result.total_bytes,
            risks=len(result.risks),
        )
        session.commit()
        return report


@celery_app.task(name="ocm.reports.assess_job")
def assess_job(report_id: str) -> dict[str, Any]:
    report = asyncio.run(run_assessment(uuid.UUID(report_id), _session, get_connector_resolver()))
    return {"report_id": str(report.id), "status": report.status.value}


# ----- validation ---------------------------------------------------------------------


async def run_validate_job(
    run_id: uuid.UUID,
    session_factory: Callable[[], Session],
    resolver: ConnectorResolver,
) -> ValidationRun:
    async with provider_session(session_factory) as session:
        run = session.get(ValidationRun, run_id)
        if run is None:
            raise LookupError(f"validation run {run_id} not found")
        job = session.get(MigrationJob, run.job_id)
        if job is None:
            raise LookupError(f"migration job {run.job_id} not found")
        try:
            _, dest_row = _connectors(session, job)
            dest = await resolver(session, dest_row)
            if not hasattr(dest, "read_permissions"):
                raise TypeError("the destination resolver must return a full connector")
            return await run_validation(session, run_id, dest)  # type: ignore[arg-type]
        except Exception as exc:
            session.rollback()
            session.execute(
                update(ValidationRun)
                .where(ValidationRun.id == run_id)
                .values(
                    status=ReportStatus.FAILED,
                    error=type(exc).__name__[:64],
                    finished_at=datetime.now(UTC),
                )
            )
            session.commit()
            _log.error("validation_failed", run_id=str(run_id), error=type(exc).__name__)
            raise


@celery_app.task(name="ocm.engine.validate_job")
def validate_job(run_id: str) -> dict[str, Any]:
    run = asyncio.run(run_validate_job(uuid.UUID(run_id), _session, get_connector_resolver()))
    return {
        "matched": run.matched,
        "mismatched": run.mismatched,
        "missing": run.missing,
        "requeued": run.requeued,
    }


# ----- job finished -------------------------------------------------------------------


def load_notifier_config(session: Session, tenant_id: uuid.UUID) -> NotifierConfig | None:
    """The Tenant's notification settings, opened with the Credential_Store KEK."""
    from ocm.api.setup import settings_credential_id
    from ocm.credential_store import CredentialStore
    from ocm.db.models import Credential

    tenant = session.get(Tenant, tenant_id)
    subject = settings_credential_id(tenant_id)
    row = session.scalar(
        select(Credential).where(Credential.id == subject, Credential.tenant_id == tenant_id)
    )
    if tenant is None or row is None:
        return None
    plaintext = CredentialStore.from_environment().open(tenant, subject, row)
    return NotifierConfig.from_settings(json.loads(plaintext))


def _default_notifier(session: Session, tenant_id: uuid.UUID) -> Notifier | None:
    config = load_notifier_config(session, tenant_id)
    return None if config is None else Notifier(config)


def job_event(session: Session, job: MigrationJob, event: str) -> JobEvent:
    summary = job_summary(session, job)
    return JobEvent(
        event=event,
        tenant_id=str(job.tenant_id),
        job_id=str(job.id),
        status=job.status.value,
        counts=summary["counts"],
        bytes_done=summary["bytes_transferred"],
        bytes_total=summary["bytes_total"],
        occurred_at=datetime.now(UTC).isoformat(),
    )


def send_notification(
    session: Session, job: MigrationJob, event: str, notifier_factory: NotifierFactory
) -> dict[str, bool]:
    try:
        notifier = notifier_factory(session, job.tenant_id)
    except Exception as exc:  # unreadable settings must not fail the job hook
        _log.warning("notifier_unavailable", job_id=str(job.id), error=type(exc).__name__)
        return {}
    if notifier is None:
        return {}
    result = summarize(notifier.notify(job_event(session, job, event)))
    if result:
        AuditLog(session).record(
            "notification.sent",
            SYSTEM_ACTOR,
            tenant_id=job.tenant_id,
            job_id=str(job.id),
            event=event,
            channels=result,
        )
    return result


def run_job_finished(
    job_id: uuid.UUID,
    session_factory: Callable[[], Session],
    *,
    notifier_factory: NotifierFactory = _default_notifier,
    start_validation: StartValidation | None = None,
) -> dict[str, Any]:
    """The completion hook (module docstring). Returns what it did."""
    with session_factory() as session:
        job = session.get(MigrationJob, job_id)
        if job is None:
            raise LookupError(f"migration job {job_id} not found")
        if job.status not in (JobStatus.COMPLETED, JobStatus.FAILED):
            return {"skipped": job.status.value}
        if job.finished_at is None:
            job.finished_at = datetime.now(UTC)
        estimate = record_actuals(session, job)
        session.commit()
        event = "job.completed" if job.status is JobStatus.COMPLETED else "job.failed"
        channels = send_notification(session, job, event, notifier_factory)
        run_id: uuid.UUID | None = None
        validate = (job.options_json or {}).get("validation", {}).get("on_complete", True)
        if job.status is JobStatus.COMPLETED and validate is not False:
            ValidationOptions.from_json(job.options_json)  # reject bad options early
            run = ValidationRun(
                tenant_id=job.tenant_id,
                job_id=job.id,
                status=ReportStatus.REQUESTED,
                requested_by=SYSTEM_ACTOR,
                summary_json={},
            )
            session.add(run)
            session.flush()
            AuditLog(session).record(
                "validation.requested",
                SYSTEM_ACTOR,
                tenant_id=job.tenant_id,
                job_id=str(job.id),
                validation_id=str(run.id),
            )
            run_id = run.id
        session.commit()
        if run_id is not None and start_validation is not None:
            start_validation(run_id)
        return {
            "event": event,
            "channels": channels,
            "actuals": estimate is not None,
            "validation_id": None if run_id is None else str(run_id),
        }


def _send_validate(run_id: uuid.UUID) -> None:
    celery_app.send_task("ocm.engine.validate_job", args=(str(run_id),))


@celery_app.task(name="ocm.reports.job_finished")
def job_finished(job_id: str) -> dict[str, Any]:
    return run_job_finished(uuid.UUID(job_id), _session, start_validation=_send_validate)


@celery_app.task(name="ocm.reports.notify_job")
def notify_job(job_id: str, event: str) -> dict[str, bool]:
    with _session() as session:
        job = session.get(MigrationJob, uuid.UUID(job_id))
        if job is None:
            return {}
        result = send_notification(session, job, event, _default_notifier)
        session.commit()
        return result


# ----- retention ----------------------------------------------------------------------


@celery_app.task(name="ocm.compliance.retention_purge")
def retention_purge() -> dict[str, int]:
    with _session() as session:
        result = run_retention(session, get_settings().item_retention_days)
    return {} if result is None else result.deleted
