"""Celery tasks of the Migration_Engine (design: Migration_Engine).

Tasks are thin wrappers: they open a session, resolve connectors, and call the testable
functions in the engine modules. Two things are injected so tests run without real
providers or Redis:

- connector resolution (ConnectorInstance plus its Credential to a live
  :class:`~ocm.connectors.client.ConnectorClient`) with :func:`set_connector_resolver`;
- the :class:`EngineRuntime` (control store, task scheduling, retry policy, failure
  hand-off, lease) with :func:`set_engine_runtime`. The default runtime uses Redis at
  ``OCM_REDIS_URL`` and sends follow-up tasks through Celery.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime, timedelta

import structlog
from sqlalchemy import update
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.celery_app import celery_app
from ocm.config import get_settings
from ocm.connectors.client import ConnectorClient
from ocm.db.models import ConnectorInstance, JobStatus, MigrationItem, MigrationJob
from ocm.db.scheduling import RollbackRun, RollbackStatus
from ocm.db.session import get_engine
from ocm.engine import control
from ocm.engine.control_store import ControlStore, RedisControlStore
from ocm.engine.delta import DeltaPlanner, DeltaResult, begin_initial_pass
from ocm.engine.dispatch import (
    CLAIMABLE_JOB_STATUSES,
    DEFAULT_SLOT_GRACE,
    DispatchResult,
    JobNotFoundError,
    LeaseReset,
    active_job_ids,
    dispatch_job,
    reconcile_slots,
    reset_stale_items,
    settle_transfer,
)
from ocm.engine.enumerate import EnumerationResult, ItemSource, enumerate_into
from ocm.engine.providers import provider_session
from ocm.engine.retry import FailureHandoff, HandoffEvent, RetryPolicy, log_handoff, utcnow
from ocm.engine.rollback import RollbackReport, RollbackService
from ocm.engine.transfer import MigrationItemNotFoundError, TransferOutcome, transfer_into

__all__ = [
    "ConnectorResolver",
    "ConnectorResolverNotConfiguredError",
    "CrossWiredConnectorsError",
    "EngineRuntime",
    "JobNotFoundError",
    "cancel",
    "delta_pass",
    "dispatch",
    "dispatch_active_jobs",
    "enumerate_job",
    "get_connector_resolver",
    "pause",
    "reset_stale",
    "resume",
    "rollback_batch",
    "run_delta_pass",
    "run_dispatch",
    "run_enumerate_job",
    "run_reset_stale",
    "run_rollback",
    "run_transfer_item",
    "set_connector_resolver",
    "set_engine_runtime",
    "transfer_item",
]

ConnectorResolver = Callable[[Session, ConnectorInstance], Awaitable[ItemSource]]
"""Builds a ready-to-use source (normally a ConnectorClient) for a ConnectorInstance.

``transfer_item`` needs both read and write operations, so for it the resolver must return
a :class:`ConnectorClient`.
"""

_resolver: ConnectorResolver | None = None
_log = structlog.get_logger(__name__)


@dataclass(frozen=True, slots=True)
class EngineRuntime:
    """Dependencies of the dispatch-related tasks."""

    store: ControlStore
    enqueue_transfer: Callable[[uuid.UUID, int], None]
    schedule_dispatch: Callable[[uuid.UUID], None]
    retry: RetryPolicy = field(default_factory=RetryPolicy)
    handoff: FailureHandoff = log_handoff
    lease: timedelta = timedelta(hours=1)
    slot_grace: timedelta = DEFAULT_SLOT_GRACE


_runtime: EngineRuntime | None = None


class ConnectorResolverNotConfiguredError(RuntimeError):
    def __init__(self) -> None:
        super().__init__("no connector resolver configured; call set_connector_resolver()")


def set_connector_resolver(resolver: ConnectorResolver | None) -> None:
    """Install the resolver the tasks use (``None`` clears it)."""
    global _resolver
    _resolver = resolver


def _get_resolver() -> ConnectorResolver:
    if _resolver is None:
        raise ConnectorResolverNotConfiguredError
    return _resolver


def get_connector_resolver() -> ConnectorResolver:
    """The installed resolver; raises ConnectorResolverNotConfiguredError when none is."""
    return _get_resolver()


def set_engine_runtime(runtime: EngineRuntime | None) -> None:
    """Install the runtime the tasks use (``None`` restores the Redis/Celery default)."""
    global _runtime
    _runtime = runtime


def _get_runtime() -> EngineRuntime:
    global _runtime
    if _runtime is None:
        settings = get_settings()
        _runtime = EngineRuntime(
            store=RedisControlStore.from_url(settings.redis_url),
            enqueue_transfer=_celery_enqueue_transfer,
            schedule_dispatch=_celery_schedule_dispatch,
            handoff=_celery_self_heal,
            lease=timedelta(seconds=settings.item_lease_seconds),
        )
    return _runtime


def _celery_self_heal(event: HandoffEvent) -> None:
    """Logs the failure and hands it to the self-healing loop (Req 23.1), which does
    nothing unless the job has self-healing enabled."""
    log_handoff(event)
    celery_app.send_task(
        "ocm.healing.remediate",
        args=(
            str(event.tenant_id),
            str(event.job_id),
            str(event.item_id),
            event.attempt,
            event.error_code,
        ),
    )


def _celery_enqueue_transfer(item_id: uuid.UUID, attempt: int) -> None:
    transfer_item.apply_async(args=(str(item_id), attempt))


def _celery_schedule_dispatch(job_id: uuid.UUID) -> None:
    dispatch.apply_async(args=(str(job_id),))


def _default_session_factory() -> Session:
    return Session(get_engine(), expire_on_commit=False)


# ----- enumeration --------------------------------------------------------------------


async def run_enumerate_job(
    job_id: uuid.UUID,
    session_factory: Callable[[], Session],
    resolver: ConnectorResolver,
    clock: Callable[[], datetime] = utcnow,
) -> EnumerationResult:
    """Enumerate one job's source scope, committing per batch (body of ``enumerate_job``).

    The first pass records its start (and change-feed cursor) before reading the source,
    so the first Delta_Pass picks up changes made while it runs (Req 7.1).
    """
    async with provider_session(session_factory) as session:
        try:
            job = session.get(MigrationJob, job_id)
            if job is None:
                raise JobNotFoundError(job_id)
            instance = session.get(ConnectorInstance, job.source_conn)
            if (
                instance is None or instance.tenant_id != job.tenant_id
            ):  # FK is RESTRICT, so this means a broken database
                raise LookupError(f"source connector {job.source_conn} not found")
            source = await resolver(session, instance)
            await begin_initial_pass(job, source, clock)
            return await enumerate_into(session, job, source, commit=True)
        except BaseException:
            session.rollback()
            raise


@celery_app.task(name="ocm.engine.enumerate_job")
def enumerate_job(job_id: str) -> dict[str, int]:
    """Stream the job's ItemMeta into ``migration_items`` idempotently (Req 2.2, 2.13).

    ``acks_late`` means a crashed worker's task is redelivered; already-recorded items are
    skipped by ``ON CONFLICT (job_id, source_id) DO NOTHING``. The dispatch sweep starts
    claiming items while enumeration runs.
    """
    result = asyncio.run(
        run_enumerate_job(uuid.UUID(job_id), _default_session_factory, _get_resolver())
    )
    return {"seen": result.seen, "inserted": result.inserted}


# ----- transfer -----------------------------------------------------------------------


async def _resolve_client(
    session: Session, resolver: ConnectorResolver, connector_id: uuid.UUID, tenant_id: uuid.UUID
) -> ConnectorClient:
    instance = session.get(ConnectorInstance, connector_id)
    if (
        instance is None or instance.tenant_id != tenant_id
    ):  # FK is RESTRICT, so this means a broken database
        raise LookupError(f"connector {connector_id} not found")
    client = await resolver(session, instance)
    if not isinstance(client, ConnectorClient):
        raise TypeError(f"resolver returned {type(client).__name__}, expected ConnectorClient")
    return client


class CrossWiredConnectorsError(RuntimeError):
    """Two ConnectorInstances resolved to one client or connector (Req 3.5)."""

    def __init__(self, job_id: uuid.UUID) -> None:
        super().__init__(
            f"job {job_id}: source and destination connector instances resolved to the "
            "same client; each instance must use its own connector and credentials"
        )
        self.job_id = job_id


def _check_not_cross_wired(
    job: MigrationJob, source: ConnectorClient, dest: ConnectorClient
) -> None:
    """Refuse a transfer whose two instances share a client, connector or token set.

    Tenant-to-tenant jobs use two instances of the same type (for example two Microsoft 365
    tenants, Req 3.5). A resolver that cached clients by type would hand the source
    tenant's credentials to the destination side; this catches it before any provider call.
    """
    if job.source_conn == job.dest_conn:
        return  # one instance as both sides (a copy within one account) is allowed
    if (
        source is dest
        or source.connector is dest.connector
        or source.tokens is dest.tokens
        or source.ref.connector_id == dest.ref.connector_id
    ):
        raise CrossWiredConnectorsError(job.id)


async def run_transfer_item(
    item_id: uuid.UUID,
    attempt: int,
    session_factory: Callable[[], Session],
    resolver: ConnectorResolver,
    runtime: EngineRuntime | None = None,
) -> TransferOutcome:
    """Transfer one claimed Migration_Item (body of ``transfer_item``).

    With ``runtime``, failures follow its retry policy, the claim's slot is released, a
    final failure is handed off, and the next dispatch of the job is scheduled.
    """
    async with provider_session(session_factory) as session:
        try:
            item = session.get(MigrationItem, item_id)
            if item is None:
                raise MigrationItemNotFoundError(item_id)
            job = session.get(MigrationJob, item.job_id)
            if job is None:  # FK is CASCADE, so this means a broken database
                raise LookupError(f"migration job {item.job_id} not found")
            job_id, tenant_id = job.id, job.tenant_id
            source = await _resolve_client(session, resolver, job.source_conn, job.tenant_id)
            dest = await _resolve_client(session, resolver, job.dest_conn, job.tenant_id)
            _check_not_cross_wired(job, source, dest)
            retry = runtime.retry if runtime is not None else None
            outcome = await transfer_into(session, item_id, attempt, source, dest, retry=retry)
        except BaseException:
            session.rollback()
            raise
    if runtime is not None:
        settle_transfer(runtime.store, tenant_id, job_id, outcome, runtime.handoff)
        if outcome.applied:
            runtime.schedule_dispatch(job_id)  # fill the freed slot
    return outcome


@celery_app.task(name="ocm.engine.transfer_item")
def transfer_item(item_id: str, attempt: int) -> dict[str, str | bool | None]:
    """Transfer one Migration_Item claimed by the dispatcher at ``attempt``.

    Converts formats, copies version history, verifies size and hash, records a
    WriteRecord, and sets the item's next status only if it is still ``in_progress`` at
    ``attempt`` (Req 2.3-2.5, 2.8, 2.11, 8.1). Retryable failures go back to ``pending``
    with backoff (Req 2.12).
    """
    outcome = asyncio.run(
        run_transfer_item(
            uuid.UUID(item_id),
            attempt,
            _default_session_factory,
            _get_resolver(),
            _get_runtime(),
        )
    )
    return {
        "status": outcome.status.value,
        "error_code": outcome.error_code,
        "dest_id": outcome.dest_id,
        "applied": outcome.applied,
    }


# ----- dispatch and lease reset -------------------------------------------------------


def run_dispatch(
    job_id: uuid.UUID, session_factory: Callable[[], Session], runtime: EngineRuntime
) -> DispatchResult:
    with session_factory() as session:
        return dispatch_job(
            session, job_id, runtime.store, runtime.enqueue_transfer, clock=runtime.retry.clock
        )


@celery_app.task(name="ocm.engine.dispatch")
def dispatch(job_id: str) -> dict[str, object]:
    """Claim pending items of one job up to its concurrency limit (Req 2.14, 9.4)."""
    result = run_dispatch(uuid.UUID(job_id), _default_session_factory, _get_runtime())
    if result.completed:
        # Actuals, notification, and post-migration validation (Req 12.7, 13.1, 25.4).
        celery_app.send_task("ocm.reports.job_finished", args=(job_id,))
    return {
        "claimed": len(result.claimed),
        "stopped": result.stopped,
        "completed": result.completed,
    }


@celery_app.task(name="ocm.engine.dispatch_active_jobs")
def dispatch_active_jobs() -> int:
    """Beat sweep: schedule a dispatch for every enumerating or running job."""
    runtime = _get_runtime()
    with _default_session_factory() as session:
        job_ids = active_job_ids(session, CLAIMABLE_JOB_STATUSES)
    for job_id in job_ids:
        runtime.schedule_dispatch(job_id)
    return len(job_ids)


def run_reset_stale(
    session_factory: Callable[[], Session], runtime: EngineRuntime
) -> list[LeaseReset]:
    """Reset stale leases, reclaim leaked slots, and re-dispatch affected jobs (Req 2.13)."""
    with session_factory() as session:
        resets = reset_stale_items(
            session,
            runtime.store,
            lease=runtime.lease,
            retry=runtime.retry,
            handoff=runtime.handoff,
        )
        jobs = active_job_ids(session, (*CLAIMABLE_JOB_STATUSES, JobStatus.PAUSED))
        reconcile_slots(
            session, runtime.store, jobs, grace=runtime.slot_grace, clock=runtime.retry.clock
        )
    for job_id in {r.job_id for r in resets}:
        runtime.schedule_dispatch(job_id)
    return resets


@celery_app.task(name="ocm.engine.reset_stale")
def reset_stale() -> int:
    """Beat task: move ``in_progress`` items past their lease back to ``pending``."""
    return len(run_reset_stale(_default_session_factory, _get_runtime()))


# ----- delta passes and rollback ------------------------------------------------------


async def run_delta_pass(
    job_id: uuid.UUID,
    session_factory: Callable[[], Session],
    resolver: ConnectorResolver,
    runtime: EngineRuntime | None = None,
    clock: Callable[[], datetime] = utcnow,
) -> DeltaResult:
    """Start one Delta_Pass of a completed job (body of ``delta_pass``, Req 7.1-7.4)."""
    async with provider_session(session_factory) as session:
        try:
            job = session.get(MigrationJob, job_id)
            if job is None:
                raise JobNotFoundError(job_id)
            source = await _resolve_client(session, resolver, job.source_conn, job.tenant_id)
            dest = await _resolve_client(session, resolver, job.dest_conn, job.tenant_id)
            _check_not_cross_wired(job, source, dest)
            session.commit()
            result = await DeltaPlanner(clock=clock).run(session, job_id, source, dest)
        except BaseException:
            session.rollback()
            raise
    if runtime is not None:
        runtime.schedule_dispatch(job_id)
    return result


@celery_app.task(name="ocm.engine.delta_pass")
def delta_pass(job_id: str) -> dict[str, object]:
    """Transfer what changed at the source since the previous successful pass (Req 7)."""
    runtime = _get_runtime()
    result = asyncio.run(
        run_delta_pass(uuid.UUID(job_id), _default_session_factory, _get_resolver(), runtime)
    )
    return {
        "strategy": result.strategy,
        "created": result.created,
        "requeued": result.requeued,
        "skipped": result.skipped,
        "deleted": result.deleted,
    }


async def run_rollback(
    rollback_id: uuid.UUID,
    session_factory: Callable[[], Session],
    resolver: ConnectorResolver,
    clock: Callable[[], datetime] = utcnow,
) -> RollbackReport | None:
    """Execute a requested Batch rollback, store its report, and audit it (Req 8.2-8.6).

    Returns None when the rollback is not ``requested`` (a redelivered task).
    """
    async with provider_session(session_factory) as session:
        claimed = session.execute(
            update(RollbackRun)
            .where(RollbackRun.id == rollback_id, RollbackRun.status == RollbackStatus.REQUESTED)
            .values(status=RollbackStatus.RUNNING)
            .execution_options(synchronize_session=False)
        )
        session.commit()
        if getattr(claimed, "rowcount", 0) != 1:
            return None
        run = session.get(RollbackRun, rollback_id)
        if run is None:  # pragma: no cover - claimed in this transaction
            return None
        tenant_id, batch_id, actor = run.tenant_id, run.batch_id, run.requested_by
        try:
            job = session.get(MigrationJob, run.job_id)
            if job is None:  # FK is CASCADE, so this means a broken database
                raise JobNotFoundError(run.job_id)
            dest = await _resolve_client(session, resolver, job.dest_conn, job.tenant_id)
            report = await RollbackService(clock=clock).execute(session, batch_id, dest)
        except Exception as exc:
            session.rollback()
            session.execute(
                update(RollbackRun)
                .where(RollbackRun.id == rollback_id)
                .values(status=RollbackStatus.FAILED, finished_at=clock(), error=type(exc).__name__)
                .execution_options(synchronize_session=False)
            )
            AuditLog(session).record(
                "batch.rollback_failed",
                actor,
                tenant_id=tenant_id,
                batch_id=str(batch_id),
                rollback_id=str(rollback_id),
                error=type(exc).__name__,
            )
            session.commit()
            raise
        counts = report.counts()
        session.execute(
            update(RollbackRun)
            .where(RollbackRun.id == rollback_id)
            .values(
                status=RollbackStatus.COMPLETED,
                finished_at=clock(),
                reversible=report.reversible,
                irreversible=report.irreversible,
                reversed=counts["reversed"],
                failed=counts["failed"],
                items_json=[i.to_json() for i in report.items],
            )
            .execution_options(synchronize_session=False)
        )
        AuditLog(session).record(
            "batch.rolled_back",
            actor,
            tenant_id=tenant_id,
            job_id=str(job.id),
            batch_id=str(batch_id),
            rollback_id=str(rollback_id),
            outcomes=counts,
            reversible=report.reversible,
            irreversible=report.irreversible,
        )
        session.commit()
    return report


@celery_app.task(name="ocm.engine.rollback_batch")
def rollback_batch(rollback_id: str) -> dict[str, int] | None:
    """Reverse a Batch's destination writes after the Administrator confirmed (Req 8.2)."""
    report = asyncio.run(
        run_rollback(uuid.UUID(rollback_id), _default_session_factory, _get_resolver())
    )
    return report.counts() if report is not None else None


# ----- control commands ---------------------------------------------------------------


def _control(job_id: str, command: control.ControlCommand) -> str:
    runtime = _get_runtime()
    with _default_session_factory() as session:
        status = control.apply_command(session, runtime.store, uuid.UUID(job_id), command)
    if command is control.ControlCommand.RESUME:
        runtime.schedule_dispatch(uuid.UUID(job_id))
    return status.value


@celery_app.task(name="ocm.engine.pause")
def pause(job_id: str) -> str:
    """Pause a job: no new item is claimed after the next claim check (Req 9.4)."""
    return _control(job_id, control.ControlCommand.PAUSE)


@celery_app.task(name="ocm.engine.resume")
def resume(job_id: str) -> str:
    """Resume a paused job and dispatch it at once (Req 9.4)."""
    return _control(job_id, control.ControlCommand.RESUME)


@celery_app.task(name="ocm.engine.cancel")
def cancel(job_id: str) -> str:
    """Cancel a job: no new item is claimed; in-flight transfers finish (Req 9.4)."""
    return _control(job_id, control.ControlCommand.CANCEL)
