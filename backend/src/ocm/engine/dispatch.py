"""Dispatch Migration_Items to workers, reset stale leases, and settle finished transfers.

:func:`dispatch_job` is the body of the ``dispatch`` Celery task (design: Migration_Engine).
Before every claim it reads the job status from PostgreSQL and the job flag from the
:class:`~ocm.engine.control_store.ControlStore`, so pause and cancel stop new claims at the
next claim (Req 9.4). A claim is one transaction:

1. ``SELECT`` the next claimable item ``FOR UPDATE SKIP LOCKED`` (PostgreSQL; SQLite has no
   row locks and ignores the clause, the conditional update below still keeps claims
   exclusive). Claimable means ``pending``, past its retry backoff, and with no parent item
   in the job still ``pending`` or ``in_progress``, so folders go before their children;
2. take a concurrency slot for ``(item, attempt + 1)`` in the job and in the shared budget
   of each provider account it uses; at either limit the transaction rolls back and the
   item stays ``pending`` (Req 2.14, 10.4);
3. ``UPDATE ... SET status='in_progress', attempt=attempt+1, claimed_at=now`` and commit;
4. enqueue ``transfer_item(item_id, attempt)``.

The slot is released when the item leaves ``in_progress`` at that attempt: by
:func:`settle_transfer` after ``transfer_into`` applied its update (done, skipped, failed,
or re-queued), or by :func:`reset_stale_items`. When no item is ``pending`` or
``in_progress`` any more, a running job is marked ``completed``.

Worker crashes (Req 2.13): tasks are acknowledged late, so a lost ``transfer_item`` is
redelivered and re-runs the same claim. An item still ``in_progress`` after the lease
timeout is reset by :func:`reset_stale_items`, which counts the lost attempt as a
``LEASE_EXPIRED`` failure: back to ``pending`` with backoff, or ``failed`` once retries are
exhausted. Completed items are never claimed again.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any, Final, Literal, cast

import structlog
from sqlalchemy import CursorResult, exists, func, or_, select, update
from sqlalchemy.orm import Session, aliased

from ocm.db.models import (
    ConnectorInstance,
    ItemStatus,
    JobStatus,
    MigrationItem,
    MigrationJob,
    Tenant,
)
from ocm.engine.control_store import (
    AccountBudget,
    ControlStore,
    JobFlag,
    parse_slot,
    slot_token,
)
from ocm.engine.delta import commit_pass
from ocm.engine.retry import (
    LEASE_EXPIRED,
    FailureHandoff,
    HandoffEvent,
    RetryPolicy,
    log_handoff,
    utcnow,
)
from ocm.engine.transfer import TransferOutcome
from ocm.mapping.gate import (
    evaluate_gate,
    job_mapping_states,
    mappings_required,
    referenced_owners,
)

__all__ = [
    "ACCOUNT_BUDGET_KEY",
    "CLAIMABLE_JOB_STATUSES",
    "DEFAULT_ACCOUNT_BUDGET",
    "DEFAULT_MAX_CLAIMS",
    "DEFAULT_SLOT_GRACE",
    "DispatchResult",
    "Enqueue",
    "JobNotFoundError",
    "LeaseReset",
    "StopReason",
    "account_budgets",
    "active_job_ids",
    "count_in_progress",
    "dispatch_job",
    "effective_limit",
    "reconcile_slots",
    "reset_stale_items",
    "settle_transfer",
]

_log = structlog.get_logger(__name__)

CLAIMABLE_JOB_STATUSES: Final = frozenset({JobStatus.ENUMERATING, JobStatus.RUNNING})
ACTIVE_ITEM_STATUSES: Final = (ItemStatus.PENDING, ItemStatus.IN_PROGRESS)
DEFAULT_MAX_CLAIMS: Final = 500
"""Claims per dispatch call; the next transfer completion or sweep dispatches the rest."""
DEFAULT_SLOT_GRACE: Final = timedelta(seconds=60)
DEFAULT_ACCOUNT_BUDGET: Final = 32
"""In-flight items per provider account across all jobs, unless the connector sets one."""
ACCOUNT_BUDGET_KEY: Final = "account_concurrency"
"""``connector_instances.config_json`` key overriding the account budget (Req 10.4)."""

Enqueue = Callable[[uuid.UUID, int], None]
"""Sends ``transfer_item(item_id, attempt)`` to the workers."""

StopReason = Literal[
    "idle", "limit", "max_claims", "paused", "cancelled", "inactive", "mappings_not_ready"
]
"""``mappings_not_ready``: nothing else is claimable and pending items are held by the
mapping gate."""


class JobNotFoundError(LookupError):
    def __init__(self, job_id: uuid.UUID) -> None:
        super().__init__(f"migration job {job_id} not found")
        self.job_id = job_id


@dataclass(frozen=True, slots=True)
class DispatchResult:
    job_id: uuid.UUID
    claimed: list[tuple[uuid.UUID, int]] = field(default_factory=list)  # (item_id, attempt)
    stopped: StopReason = "idle"
    completed: bool = False  # this call moved the job to ``completed``
    held_owners: int = 0  # owners whose pending items the mapping gate held (Req 5.4)


def effective_limit(store: ControlStore, job_id: uuid.UUID, configured: int) -> int:
    """The Throughput_Controller's override if set, else the job's configured limit."""
    override = store.get_limit(job_id)
    return max(override if override is not None else configured, 0)


def _budget(config: object, default: int) -> int:
    value = config.get(ACCOUNT_BUDGET_KEY) if isinstance(config, dict) else None
    if isinstance(value, int) and not isinstance(value, bool) and value >= 1:
        return value
    return default


def account_budgets(
    session: Session, job_id: uuid.UUID, default: int = DEFAULT_ACCOUNT_BUDGET
) -> list[AccountBudget]:
    """The provider accounts (source and destination ConnectorInstances) a job draws on.

    Every job using an account shares its budget (Req 10.4); a job copying within one
    account counts each item once.
    """
    job = session.execute(
        select(MigrationJob.source_conn, MigrationJob.dest_conn, MigrationJob.tenant_id).where(
            MigrationJob.id == job_id
        )
    ).one_or_none()
    if job is None:
        return []
    ids = list(dict.fromkeys((job.source_conn, job.dest_conn)))
    configs = {
        row.id: row.config_json
        for row in session.execute(
            select(ConnectorInstance.id, ConnectorInstance.config_json).where(
                ConnectorInstance.id.in_(ids)
            )
        )
    }
    budgets = [(str(i), _budget(configs.get(i), default)) for i in ids]
    tenant = session.get(Tenant, job.tenant_id)
    if tenant is not None and tenant.worker_quota is not None:
        budgets.append((f"tenant:{tenant.id}", tenant.worker_quota))
    return budgets


def _stop_reason(status: JobStatus, flag: JobFlag | None) -> StopReason | None:
    if flag is JobFlag.CANCELLED or status is JobStatus.CANCELLED:
        return "cancelled"
    if flag is JobFlag.PAUSED or status is JobStatus.PAUSED:
        return "paused"
    if status not in CLAIMABLE_JOB_STATUSES:
        return "inactive"
    return None


def _held_owners(session: Session, job_id: uuid.UUID) -> list[str]:
    """``owner_source_user`` values whose pending items the mapping gate holds (Req 5.4)."""
    job = session.execute(
        select(MigrationJob.tenant_id, MigrationJob.options_json).where(MigrationJob.id == job_id)
    ).one_or_none()
    if job is None or not mappings_required(job.options_json):
        return []
    owners = referenced_owners(session, job_id, (ItemStatus.PENDING,))
    decision = evaluate_gate(
        job.options_json, job_mapping_states(session, job.tenant_id, job_id), owners
    )
    return [owner for owner in owners if not decision.allows(owner)]


def _next_claimable(session: Session, job_id: uuid.UUID, now: datetime, held: list[str]) -> Any:
    parent = aliased(MigrationItem)
    parent_unfinished = exists().where(
        parent.job_id == MigrationItem.job_id,
        parent.source_id == MigrationItem.source_parent_id,
        parent.status.in_(ACTIVE_ITEM_STATUSES),
    )
    stmt = (
        select(MigrationItem.id, MigrationItem.attempt)
        .where(
            MigrationItem.job_id == job_id,
            MigrationItem.status == ItemStatus.PENDING,
            or_(MigrationItem.next_attempt_at.is_(None), MigrationItem.next_attempt_at <= now),
            ~parent_unfinished,
        )
        .order_by(MigrationItem.created_at, MigrationItem.id)
        .limit(1)
        .with_for_update(skip_locked=True, of=MigrationItem)
    )
    if held:
        stmt = stmt.where(
            or_(
                MigrationItem.owner_source_user.is_(None),
                MigrationItem.owner_source_user.not_in(held),
            )
        )
    return session.execute(stmt).one_or_none()


def _rowcount(result: object) -> int:
    return cast(CursorResult[Any], result).rowcount


def _maybe_complete(session: Session, job_id: uuid.UUID) -> bool:
    remaining = exists().where(
        MigrationItem.job_id == job_id, MigrationItem.status.in_(ACTIVE_ITEM_STATUSES)
    )
    result = session.execute(
        update(MigrationJob)
        .where(
            MigrationJob.id == job_id,
            MigrationJob.status == JobStatus.RUNNING,
            MigrationJob.pending_dispatch.is_(None),
            ~remaining,
        )
        .values(status=JobStatus.COMPLETED, finished_at=func.now())
        .execution_options(synchronize_session=False)
    )
    completed = _rowcount(result) == 1
    if completed:
        # The pass finished: its change-feed cursor and high-water mark become the base
        # of the next Delta_Pass, in the same transaction (Req 7.1, 7.2).
        commit_pass(session, job_id)
    session.commit()
    return completed


def dispatch_job(
    session: Session,
    job_id: uuid.UUID,
    store: ControlStore,
    enqueue: Enqueue,
    *,
    clock: Callable[[], datetime] = utcnow,
    max_claims: int = DEFAULT_MAX_CLAIMS,
    account_budget: int = DEFAULT_ACCOUNT_BUDGET,
) -> DispatchResult:
    """Claim and enqueue items of one job up to its concurrency limit (module docstring)."""
    claimed: list[tuple[uuid.UUID, int]] = []
    stopped: StopReason
    session.rollback()
    # Read once per call; mapping and budget changes apply from the next dispatch.
    held = _held_owners(session, job_id)
    accounts = account_budgets(session, job_id, account_budget)
    while True:
        session.rollback()  # each claim is its own transaction
        state = session.execute(
            select(MigrationJob.status, MigrationJob.concurrency_max).where(
                MigrationJob.id == job_id
            )
        ).one_or_none()
        if state is None:
            session.rollback()
            raise JobNotFoundError(job_id)
        reason = _stop_reason(state.status, store.get_flag(job_id))
        if reason is not None:
            stopped = reason
            break
        if len(claimed) >= max_claims:
            stopped = "max_claims"
            break
        now = clock()
        row = _next_claimable(session, job_id, now, held)
        if row is None:
            stopped = "mappings_not_ready" if held else "idle"
            break
        attempt = row.attempt + 1
        token = slot_token(row.id, attempt)
        limit = effective_limit(store, job_id, state.concurrency_max)
        if not store.try_acquire(job_id, token, limit, now.timestamp(), accounts):
            stopped = "limit"
            break
        try:
            result = session.execute(
                update(MigrationItem)
                .where(
                    MigrationItem.id == row.id,
                    MigrationItem.status == ItemStatus.PENDING,
                    MigrationItem.attempt == row.attempt,
                )
                .values(
                    status=ItemStatus.IN_PROGRESS,
                    attempt=attempt,
                    claimed_at=now,
                    next_attempt_at=None,
                )
                .execution_options(synchronize_session=False)
            )
            won = _rowcount(result) == 1
            session.commit()
        except BaseException:
            session.rollback()
            store.release(job_id, token)
            raise
        if not won:  # another dispatcher claimed it first (SQLite has no SKIP LOCKED)
            store.release(job_id, token)
            continue
        claimed.append((row.id, attempt))
        _log.info("item_claimed", job_id=str(job_id), item_id=str(row.id), attempt=attempt)
        # A failed enqueue leaves the item in_progress; the lease reset recovers it.
        enqueue(row.id, attempt)
    session.rollback()
    if held:
        # Counts only: owner identities are not written to logs.
        _log.warning(
            "items_held_by_mapping_gate",
            job_id=str(job_id),
            held_owners=len(held),
            stopped=stopped,
        )
    completed = stopped == "idle" and _maybe_complete(session, job_id)
    if completed:
        _log.info("job_completed", job_id=str(job_id))
    return DispatchResult(job_id, claimed, stopped, completed, held_owners=len(held))


def _handoff(hook: FailureHandoff, event: HandoffEvent) -> None:
    try:
        hook(event)
    except Exception:  # the item's state is committed; a broken hook must not undo that
        _log.exception("failure_handoff_error", item_id=str(event.item_id))


def settle_transfer(
    store: ControlStore,
    tenant_id: uuid.UUID,
    job_id: uuid.UUID,
    outcome: TransferOutcome,
    handoff: FailureHandoff = log_handoff,
) -> None:
    """After ``transfer_into``: free the claim's slot and hand off a final failure.

    Only when the outcome was applied: otherwise the item had already left ``in_progress``
    at this attempt and whoever moved it released the slot.
    """
    if not outcome.applied:
        return
    store.release(job_id, slot_token(outcome.item_id, outcome.attempt))
    if outcome.status is ItemStatus.FAILED:
        event = HandoffEvent(
            tenant_id, job_id, outcome.item_id, outcome.attempt, outcome.error_code
        )
        _handoff(handoff, event)


@dataclass(frozen=True, slots=True)
class LeaseReset:
    job_id: uuid.UUID
    item_id: uuid.UUID
    attempt: int
    status: ItemStatus  # pending (re-queued) or failed (retries exhausted)


def reset_stale_items(
    session: Session,
    store: ControlStore,
    *,
    lease: timedelta,
    retry: RetryPolicy | None = None,
    handoff: FailureHandoff = log_handoff,
    job_id: uuid.UUID | None = None,
    limit: int = 1000,
) -> list[LeaseReset]:
    """Reset ``in_progress`` items whose claim is older than ``lease`` (Req 2.13).

    Each reset counts as a ``LEASE_EXPIRED`` failure under ``retry``. Items without a
    ``claimed_at`` (claimed before leases existed) count as stale.
    """
    policy = retry or RetryPolicy()
    cutoff = policy.clock() - lease
    stmt = (
        select(
            MigrationItem.id,
            MigrationItem.job_id,
            MigrationItem.tenant_id,
            MigrationItem.attempt,
            MigrationItem.failure_count,
            MigrationJob.max_retries,
        )
        .join(MigrationJob, MigrationJob.id == MigrationItem.job_id)
        .where(
            MigrationItem.status == ItemStatus.IN_PROGRESS,
            or_(MigrationItem.claimed_at.is_(None), MigrationItem.claimed_at < cutoff),
        )
        .limit(limit)
    )
    if job_id is not None:
        stmt = stmt.where(MigrationItem.job_id == job_id)
    rows = session.execute(stmt).all()
    session.rollback()

    resets: list[LeaseReset] = []
    for row in rows:
        decision = policy.decide(LEASE_EXPIRED, row.failure_count, row.max_retries)
        status = ItemStatus.PENDING if decision.requeue else ItemStatus.FAILED
        values: dict[str, Any] = {
            "status": status,
            "error_code": LEASE_EXPIRED,
            "failure_count": decision.failure_count,
            "claimed_at": None,
        }
        if decision.requeue:
            values["next_attempt_at"] = policy.clock() + timedelta(seconds=decision.delay_seconds)
        result = session.execute(
            update(MigrationItem)
            .where(
                MigrationItem.id == row.id,
                MigrationItem.status == ItemStatus.IN_PROGRESS,
                MigrationItem.attempt == row.attempt,
            )
            .values(**values)
            .execution_options(synchronize_session=False)
        )
        session.commit()
        if _rowcount(result) != 1:  # finished meanwhile
            continue
        store.release(row.job_id, slot_token(row.id, row.attempt))
        resets.append(LeaseReset(row.job_id, row.id, row.attempt, status))
        _log.warning(
            "item_lease_expired",
            job_id=str(row.job_id),
            item_id=str(row.id),
            attempt=row.attempt,
            status=status.value,
        )
        if status is ItemStatus.FAILED:
            _handoff(
                handoff, HandoffEvent(row.tenant_id, row.job_id, row.id, row.attempt, LEASE_EXPIRED)
            )
    return resets


def reconcile_slots(
    session: Session,
    store: ControlStore,
    job_ids: Iterable[uuid.UUID],
    *,
    grace: timedelta = DEFAULT_SLOT_GRACE,
    clock: Callable[[], datetime] = utcnow,
) -> int:
    """Free slots older than ``grace`` whose item is no longer ``in_progress`` at that attempt.

    Covers a crash between a committed status change and the slot release. The grace keeps
    slots of claims whose transaction has not committed yet. Returns the number freed.
    """
    cutoff = (clock() - grace).timestamp()
    freed = 0
    for job_id in job_ids:
        stale = {
            token: parsed
            for token, taken in store.holders(job_id).items()
            if taken < cutoff and (parsed := parse_slot(token)) is not None
        }
        malformed = [
            t for t, taken in store.holders(job_id).items() if taken < cutoff and t not in stale
        ]
        live: set[tuple[uuid.UUID, int]] = set()
        if stale:
            live = {
                (r.id, r.attempt)
                for r in session.execute(
                    select(MigrationItem.id, MigrationItem.attempt).where(
                        MigrationItem.id.in_([item for item, _ in stale.values()]),
                        MigrationItem.status == ItemStatus.IN_PROGRESS,
                    )
                )
            }
            session.rollback()
        for token in [t for t, parsed in stale.items() if parsed not in live] + malformed:
            store.release(job_id, token)
            freed += 1
    if freed:
        _log.warning("slots_reconciled", freed=freed)
    return freed


def active_job_ids(session: Session, statuses: Iterable[JobStatus]) -> list[uuid.UUID]:
    ids = list(
        session.scalars(select(MigrationJob.id).where(MigrationJob.status.in_(list(statuses))))
    )
    session.rollback()
    return ids


def count_in_progress(session: Session, job_id: uuid.UUID) -> int:
    count = session.scalar(
        select(func.count())
        .select_from(MigrationItem)
        .where(MigrationItem.job_id == job_id, MigrationItem.status == ItemStatus.IN_PROGRESS)
    )
    return int(count or 0)
