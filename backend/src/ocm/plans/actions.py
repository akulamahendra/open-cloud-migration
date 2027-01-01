"""PlannedActions: the steps of a Migration_Plan (design: ApprovalGate).

Every automated path produces a list of actions; only :class:`ocm.plans.applier.PlanApplier`
carries them out, after a Plan_Approval bound to the plan hash. Actions name a job either by
the UUID of an existing job of the Tenant or by the ``ref`` of a ``create_job`` action
earlier in the same plan.

``database_overwrite`` (writing into a destination with name-matching objects, Req 29.7) is
destructive; every action of a plan, destructive or not, waits for the approval.

:func:`validate_actions` returns the normalized actions (ids filled in, defaults explicit)
that the plan hash is computed from, and every problem with a JSON-pointer path such as
``/actions/2/expr``.
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Sequence
from datetime import datetime
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, ValidationError
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.audit import canonical_json
from ocm.db.models import ConnectorInstance, JobKind, MigrationJob
from ocm.db.scheduling import ScheduleAction, ScheduleKind
from ocm.mapping.formats import identity_error
from ocm.scheduling.spec import InvalidScheduleError, ScheduleSpec

__all__ = [
    "DESTRUCTIVE_TYPES",
    "MAX_ACTIONS",
    "CreateBatchAction",
    "CreateJobAction",
    "CutoverAction",
    "DatabaseOverwriteAction",
    "MapUserAction",
    "PlanProblem",
    "PlannedAction",
    "RetryItemsAction",
    "ScheduleStepAction",
    "plan_hash",
    "validate_actions",
]

MAX_ACTIONS: Final = 2000
DESTRUCTIVE_TYPES: Final = frozenset({"database_overwrite"})
_KEY: Final = r"^[A-Za-z0-9_.:-]{1,64}$"

Key = Annotated[str, Field(pattern=_KEY)]
JobRef = Annotated[str, Field(min_length=1, max_length=64)]


class _Action(BaseModel):
    model_config = ConfigDict(extra="forbid")

    id: Key
    ai_proposed: bool = False


class CreateJobAction(_Action):
    type: Literal["create_job"]
    ref: Key
    kind: JobKind = JobKind.STORAGE
    source_conn: uuid.UUID
    dest_conn: uuid.UUID
    scope: dict[str, Any] = Field(default_factory=dict)
    options: dict[str, Any] = Field(default_factory=dict)
    concurrency_min: int = Field(default=1, ge=1, le=256)
    concurrency_max: int = Field(default=8, ge=1, le=256)
    adaptive: bool = False
    self_healing: bool = False


class CreateBatchAction(_Action):
    type: Literal["create_batch"]
    job: JobRef
    name: str = Field(min_length=1, max_length=200)
    # Items whose owner_source_user is one of these; "" selects items with no owner.
    owners: list[Annotated[str, Field(max_length=320)]] = Field(
        default_factory=list, max_length=20_000
    )


class ScheduleStepAction(_Action):
    type: Literal["schedule"]
    job: JobRef
    kind: ScheduleKind
    action: ScheduleAction = ScheduleAction.RUN
    expr: str = Field(min_length=1, max_length=200)
    tz: str = Field(default="UTC", max_length=64)
    window_start: str | None = None
    window_end: str | None = None


class CutoverAction(_Action):
    """The final Delta_Pass at ``at`` (local date-time in ``tz``) before users switch."""

    type: Literal["cutover"]
    job: JobRef
    at: str = Field(min_length=1, max_length=40)
    tz: str = Field(default="UTC", max_length=64)


class MapUserAction(_Action):
    type: Literal["map_user"]
    job: JobRef
    source_identity: str = Field(min_length=1, max_length=320)
    dest_identity: str = Field(min_length=1, max_length=320)
    confidence: float | None = Field(default=None, ge=0, le=1)


class RetryItemsAction(_Action):
    type: Literal["retry_items"]
    job: JobRef
    item_ids: list[uuid.UUID] = Field(min_length=1, max_length=10_000)


class DatabaseOverwriteAction(_Action):
    type: Literal["database_overwrite"]
    job: JobRef
    objects: list[Annotated[str, Field(min_length=1, max_length=500)]] = Field(
        min_length=1, max_length=10_000
    )


PlannedAction = Annotated[
    CreateJobAction
    | CreateBatchAction
    | ScheduleStepAction
    | CutoverAction
    | MapUserAction
    | RetryItemsAction
    | DatabaseOverwriteAction,
    Field(discriminator="type"),
]
_ADAPTER: Final = TypeAdapter(PlannedAction)


class PlanProblem(BaseModel):
    path: str
    message: str


def plan_hash(actions: Sequence[dict[str, Any]]) -> str:
    """``sha256(canonical_json(actions))`` of the normalized actions."""
    return hashlib.sha256(canonical_json(list(actions)).encode("utf-8")).hexdigest()


def _with_ids(raw: Sequence[Any]) -> list[Any]:
    out = []
    for n, value in enumerate(raw):
        if isinstance(value, dict) and "id" not in value:
            value = {"id": f"a{n + 1}", **value}
        out.append(value)
    return out


def _schedule_problem(spec: ScheduleSpec, base: str) -> PlanProblem | None:
    try:
        spec.validate()
    except InvalidScheduleError as exc:
        return PlanProblem(path=f"{base}/{exc.field}", message=str(exc))
    return None


def validate_actions(
    raw: Sequence[Any],
    *,
    session: Session | None = None,
    tenant_id: uuid.UUID | None = None,
) -> tuple[list[dict[str, Any]], list[PlanProblem]]:
    """Normalized actions and problems (module docstring). With a session, job and
    connector references are checked against the Tenant's rows."""
    problems: list[PlanProblem] = []
    if len(raw) > MAX_ACTIONS:
        return [], [PlanProblem(path="/actions", message=f"at most {MAX_ACTIONS} actions")]
    parsed: list[tuple[int, Any]] = []
    for n, value in enumerate(_with_ids(raw)):
        try:
            parsed.append((n, _ADAPTER.validate_python(value)))
        except ValidationError as exc:
            for err in exc.errors():
                loc = [str(p) for p in err.get("loc", ())]
                # Drop the discriminator tag pydantic puts first in union errors.
                if loc and loc[0] in _TYPES:
                    loc = loc[1:]
                path = "/".join([f"/actions/{n}", *loc])
                problems.append(PlanProblem(path=path, message=err.get("msg", "")))

    seen_ids: set[str] = set()
    refs: set[str] = set()
    jobs_needed: dict[uuid.UUID, str] = {}
    connectors_needed: dict[uuid.UUID, str] = {}
    for n, action in parsed:
        base = f"/actions/{n}"
        if action.id in seen_ids:
            problems.append(PlanProblem(path=f"{base}/id", message="duplicate action id"))
        seen_ids.add(action.id)
        if isinstance(action, CreateJobAction):
            if action.ref in refs:
                problems.append(PlanProblem(path=f"{base}/ref", message="duplicate job ref"))
            refs.add(action.ref)
            if action.concurrency_min > action.concurrency_max:
                problems.append(
                    PlanProblem(
                        path=f"{base}/concurrency_min",
                        message="concurrency_min must not exceed concurrency_max",
                    )
                )
            if action.source_conn == action.dest_conn:
                problems.append(
                    PlanProblem(path=f"{base}/dest_conn", message="source and destination differ")
                )
            connectors_needed.setdefault(action.source_conn, f"{base}/source_conn")
            connectors_needed.setdefault(action.dest_conn, f"{base}/dest_conn")
            continue
        job_ref: str = action.job
        if job_ref not in refs:
            try:
                jobs_needed.setdefault(uuid.UUID(job_ref), f"{base}/job")
            except ValueError:
                problems.append(
                    PlanProblem(
                        path=f"{base}/job",
                        message="job must be a job id or the ref of an earlier create_job",
                    )
                )
        if isinstance(action, ScheduleStepAction):
            spec = ScheduleSpec(
                action.kind, action.expr, action.tz, action.window_start, action.window_end
            )
            problem = _schedule_problem(spec, base)
            if problem is not None:
                problems.append(problem)
        elif isinstance(action, CutoverAction):
            problem = _schedule_problem(ScheduleSpec(ScheduleKind.AT, action.at, action.tz), base)
            if problem is not None:
                problems.append(PlanProblem(path=f"{base}/at", message=problem.message))
        elif isinstance(action, MapUserAction):
            for name in ("source_identity", "dest_identity"):
                issue = identity_error(getattr(action, name).strip())
                if issue is not None:
                    problems.append(PlanProblem(path=f"{base}/{name}", message=issue))

    if session is not None and tenant_id is not None:
        if jobs_needed:
            found = set(
                session.scalars(
                    select(MigrationJob.id).where(
                        MigrationJob.id.in_(list(jobs_needed)), MigrationJob.tenant_id == tenant_id
                    )
                )
            )
            problems += [
                PlanProblem(path=path, message="job not found")
                for job_id, path in jobs_needed.items()
                if job_id not in found
            ]
        if connectors_needed:
            found = set(
                session.scalars(
                    select(ConnectorInstance.id).where(
                        ConnectorInstance.id.in_(list(connectors_needed)),
                        ConnectorInstance.tenant_id == tenant_id,
                    )
                )
            )
            problems += [
                PlanProblem(path=path, message="connector not found")
                for conn_id, path in connectors_needed.items()
                if conn_id not in found
            ]
    if problems:
        return [], problems
    return [a.model_dump(mode="json") for _, a in parsed], []


_TYPES: Final = frozenset(
    {
        "create_job",
        "create_batch",
        "schedule",
        "cutover",
        "map_user",
        "retry_items",
        "database_overwrite",
    }
)


def cutover_instant(action: CutoverAction) -> datetime:
    return datetime.fromisoformat(action.at)
