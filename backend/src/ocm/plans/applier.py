"""PlanApplier: the only code that turns a Migration_Plan into jobs and schedules.

``apply`` runs only when the plan has a Plan_Approval whose hash equals
``sha256(canonical_json(plan.actions))`` now (Req 20.2, 21.7, 21.8, 29.7). It re-validates the
actions against the current database, carries them out in the caller's transaction, marks
the plan ``applied`` and writes one ``plan.applied`` Audit_Log entry with the approved
version and hash (plus the entries of the services it calls, such as ``user_mapping.set``).
The initial pass, Delta_Passes and Cutover become Schedules that the Scheduler runs.
``retry_items`` resets failed items to ``pending`` (a finished job runs again) and lists the
job in :attr:`ApplyResult.dispatch_jobs`, which the caller dispatches after committing.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field
from typing import Any

from pydantic import TypeAdapter
from sqlalchemy import select, update
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.db.models import Batch, ItemStatus, JobStatus, MigrationItem, MigrationJob
from ocm.db.plans import MigrationPlan, PlanStatus
from ocm.db.scheduling import Schedule, ScheduleAction, ScheduleKind
from ocm.engine.retry import utcnow
from ocm.errors import AppError
from ocm.mapping.users import UserMapper
from ocm.plans.actions import (
    CreateBatchAction,
    CreateJobAction,
    CutoverAction,
    DatabaseOverwriteAction,
    MapUserAction,
    PlannedAction,
    RetryItemsAction,
    ScheduleStepAction,
    validate_actions,
)
from ocm.plans.service import current_approval, plan_invalid
from ocm.scheduling.spec import ScheduleSpec, next_run

__all__ = ["ApplyResult", "PlanApplier"]

_ADAPTER = TypeAdapter(PlannedAction)


@dataclass
class ApplyResult:
    plan_id: uuid.UUID
    version: int
    plan_hash: str
    approval_id: uuid.UUID
    jobs: dict[str, uuid.UUID] = field(default_factory=dict)  # ref -> created job id
    batches: list[uuid.UUID] = field(default_factory=list)
    schedules: list[uuid.UUID] = field(default_factory=list)
    mappings: int = 0
    retried_items: int = 0
    # Jobs with items reset by retry_items that the dispatcher should claim now.
    dispatch_jobs: list[uuid.UUID] = field(default_factory=list)


class PlanApplier:
    def __init__(self, session: Session) -> None:
        self._session = session

    def apply(self, plan: MigrationPlan, actor: str) -> ApplyResult:
        details: dict[str, Any] = {"plan_id": str(plan.id), "status": plan.status.value}
        if plan.status is PlanStatus.APPLIED:
            raise AppError("PLAN_APPLIED", "errors.plan.applied", status_code=409, details=details)
        if plan.status is PlanStatus.SUPERSEDED:
            raise AppError(
                "PLAN_SUPERSEDED", "errors.plan.superseded", status_code=409, details=details
            )
        approval = current_approval(self._session, plan)
        if approval is None:
            raise AppError(
                "APPROVAL_REQUIRED",
                "errors.plan.approval_required",
                status_code=409,
                details={**details, "plan_hash": plan.plan_hash},
            )
        normalized, problems = validate_actions(
            plan.actions_json or [], session=self._session, tenant_id=plan.tenant_id
        )
        if problems:
            raise plan_invalid(problems)

        result = ApplyResult(plan.id, plan.version, plan.plan_hash, approval.id)
        for raw in normalized:
            self._run(plan, actor, _ADAPTER.validate_python(raw), result)
        plan.status = PlanStatus.APPLIED
        plan.applied_by = actor
        plan.applied_at = utcnow()
        self._session.flush()
        AuditLog(self._session).record(
            "plan.applied",
            actor,
            tenant_id=plan.tenant_id,
            plan_id=str(plan.id),
            version=plan.version,
            plan_hash=plan.plan_hash,
            approval_id=str(approval.id),
            approved_by=approval.approved_by,
            jobs=sorted(str(j) for j in result.jobs.values()),
            batches=len(result.batches),
            schedules=len(result.schedules),
            mappings=result.mappings,
            retried_items=result.retried_items,
        )
        return result

    # ----- actions ------------------------------------------------------------------------

    def _job(self, plan: MigrationPlan, ref: str, result: ApplyResult) -> MigrationJob:
        job_id = result.jobs.get(ref) or uuid.UUID(ref)
        job = self._session.get(MigrationJob, job_id)
        if job is None or job.tenant_id != plan.tenant_id:  # validated just before
            raise AppError("JOB_NOT_FOUND", "errors.job_not_found", status_code=404)
        return job

    def _schedule(
        self,
        plan: MigrationPlan,
        job: MigrationJob,
        actor: str,
        spec: ScheduleSpec,
        action: ScheduleAction,
        result: ApplyResult,
    ) -> None:
        schedule = Schedule(
            tenant_id=plan.tenant_id,
            job_id=job.id,
            kind=spec.kind,
            action=action,
            expr=spec.expr,
            tz=spec.tz,
            window_start=spec.window_start,
            window_end=spec.window_end,
            enabled=True,
            next_run_at=next_run(spec, utcnow()),
            created_by=actor,
        )
        self._session.add(schedule)
        self._session.flush()
        result.schedules.append(schedule.id)

    def _run(self, plan: MigrationPlan, actor: str, action: Any, result: ApplyResult) -> None:
        if isinstance(action, CreateJobAction):
            job = MigrationJob(
                tenant_id=plan.tenant_id,
                plan_id=plan.id,
                kind=action.kind,
                source_conn=action.source_conn,
                dest_conn=action.dest_conn,
                scope_json=action.scope,
                options_json=action.options,
                status=JobStatus.PENDING,
                concurrency_min=action.concurrency_min,
                concurrency_max=action.concurrency_max,
                adaptive=action.adaptive,
                self_healing=action.self_healing,
            )
            self._session.add(job)
            self._session.flush()
            result.jobs[action.ref] = job.id
            return
        job = self._job(plan, action.job, result)
        if isinstance(action, CreateBatchAction):
            batch = Batch(tenant_id=plan.tenant_id, job_id=job.id, name=action.name)
            self._session.add(batch)
            self._session.flush()
            owners = [o for o in action.owners if o]
            clauses = []
            if owners:
                clauses.append(MigrationItem.owner_source_user.in_(owners))
            if "" in action.owners:
                clauses.append(MigrationItem.owner_source_user.is_(None))
            for clause in clauses:
                self._session.execute(
                    update(MigrationItem)
                    .where(MigrationItem.job_id == job.id, clause)
                    .values(batch_id=batch.id)
                )
            result.batches.append(batch.id)
        elif isinstance(action, ScheduleStepAction):
            spec = ScheduleSpec(
                action.kind, action.expr, action.tz, action.window_start, action.window_end
            )
            self._schedule(plan, job, actor, spec, action.action, result)
        elif isinstance(action, CutoverAction):
            spec = ScheduleSpec(ScheduleKind.AT, action.at, action.tz)
            self._schedule(plan, job, actor, spec, ScheduleAction.DELTA, result)
            job.options_json = {
                **(job.options_json or {}),
                "cutover_at": action.at,
                "cutover_tz": action.tz,
            }
        elif isinstance(action, MapUserAction):
            UserMapper(self._session).set(
                job, action.source_identity, action.dest_identity, actor=actor
            )
            result.mappings += 1
        elif isinstance(action, RetryItemsAction):
            ids = set(action.item_ids)
            rows = self._session.scalars(
                select(MigrationItem).where(
                    MigrationItem.job_id == job.id,
                    MigrationItem.id.in_(list(ids)),
                    MigrationItem.status == ItemStatus.FAILED,
                )
            ).all()
            for item in rows:
                item.status = ItemStatus.PENDING
                item.error_code = None
                item.next_attempt_at = None
                item.claimed_at = None
            result.retried_items += len(rows)
            if rows:
                # A finished job runs again for the reset items; a paused, cancelled or
                # not yet started job keeps its status and claims them when it runs.
                if job.status in (JobStatus.COMPLETED, JobStatus.FAILED):
                    job.status = JobStatus.RUNNING
                    job.finished_at = None
                if job.status is JobStatus.RUNNING and job.id not in result.dispatch_jobs:
                    result.dispatch_jobs.append(job.id)
        elif isinstance(action, DatabaseOverwriteAction):
            job.options_json = {
                **(job.options_json or {}),
                "overwrite_existing_objects": sorted(set(action.objects)),
            }
        self._session.flush()
