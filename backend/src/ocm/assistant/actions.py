"""Assistant_Action registry of the Chat_Assistant (Req 24.1-24.3).

Each :class:`AssistantAction` names one REST API operation (method and path template), the
schema of its parameters, the permission the route requires and whether the action waits
for the Administrator's confirmation. The Chat_Assistant can do nothing that is not listed
here; ``apply_plan``, ``cancel_job`` and ``rollback_batch`` always need a confirmation.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from ocm.auth.rbac import Permission
from ocm.db.models import JobStatus

__all__ = ["ACTIONS", "CONFIRM_REQUIRED", "AssistantAction", "action_catalog"]


class _Params(BaseModel):
    model_config = ConfigDict(extra="forbid")


class _NoParams(_Params):
    pass


class _ListJobs(_Params):
    status: JobStatus | None = None
    limit: int = Field(default=20, ge=1, le=100)


class _Job(_Params):
    job_id: uuid.UUID


class _PlanDraft(_Params):
    job_id: uuid.UUID
    name: str | None = Field(default=None, min_length=1, max_length=200)
    tz: str = Field(default="UTC", min_length=1, max_length=64)


class _Plan(_Params):
    plan_id: uuid.UUID


class _Rollback(_Params):
    job_id: uuid.UUID
    batch_id: uuid.UUID


@dataclass(frozen=True, slots=True)
class AssistantAction:
    name: str
    description: str
    http_method: Literal["GET", "POST"]
    path: str  # below /api/v1, with {param} placeholders
    params_schema: type[BaseModel]
    required_permission: Permission
    requires_confirmation: bool = False
    query: tuple[str, ...] = ()  # params sent as query parameters
    body: Mapping[str, Any] | None = None  # fixed JSON body
    body_params: tuple[str, ...] = ()  # params sent in the JSON body

    def params_json_schema(self) -> dict[str, Any]:
        return self.params_schema.model_json_schema()


_REGISTRY: Final = (
    AssistantAction(
        "create_plan_draft",
        "Draft a Migration_Plan (Batches, passes, Cutover) for a job; it waits for approval.",
        "POST",
        "/jobs/{job_id}/ai/plan",
        _PlanDraft,
        Permission.PLANS_WRITE,
        body_params=("name", "tz"),
    ),
    AssistantAction(
        "list_jobs",
        "List migration jobs, optionally by status.",
        "GET",
        "/jobs",
        _ListJobs,
        Permission.JOBS_READ,
        query=("status", "limit"),
    ),
    AssistantAction(
        "get_job_status",
        "Status, counts and settings of one job.",
        "GET",
        "/jobs/{job_id}",
        _Job,
        Permission.JOBS_READ,
    ),
    AssistantAction(
        "pause_job",
        "Pause a running job.",
        "POST",
        "/jobs/{job_id}/pause",
        _Job,
        Permission.JOBS_WRITE,
    ),
    AssistantAction(
        "resume_job",
        "Resume a paused job.",
        "POST",
        "/jobs/{job_id}/resume",
        _Job,
        Permission.JOBS_WRITE,
    ),
    AssistantAction(
        "generate_report",
        "Summary report of a job: items, bytes and failures by error code.",
        "GET",
        "/jobs/{job_id}/report",
        _Job,
        Permission.REPORTS_READ,
    ),
    AssistantAction(
        "run_assessment",
        "Request an Assessment_Report of a job's source scope.",
        "POST",
        "/jobs/{job_id}/assessment",
        _Job,
        Permission.JOBS_WRITE,
    ),
    AssistantAction(
        "apply_plan",
        "Apply an approved Migration_Plan.",
        "POST",
        "/plans/{plan_id}/apply",
        _Plan,
        Permission.PLANS_WRITE,
        requires_confirmation=True,
    ),
    AssistantAction(
        "cancel_job",
        "Cancel a job.",
        "POST",
        "/jobs/{job_id}/cancel",
        _Job,
        Permission.JOBS_WRITE,
        requires_confirmation=True,
    ),
    AssistantAction(
        "rollback_batch",
        "Roll back the writes of one Batch.",
        "POST",
        "/jobs/{job_id}/batches/{batch_id}/rollback",
        _Rollback,
        Permission.JOBS_WRITE,
        requires_confirmation=True,
        body={"confirm": True},
    ),
)

ACTIONS: Final[Mapping[str, AssistantAction]] = {a.name: a for a in _REGISTRY}
CONFIRM_REQUIRED: Final = frozenset(a.name for a in _REGISTRY if a.requires_confirmation)


def action_catalog() -> list[dict[str, Any]]:
    """The registry as sent to the LLM_Provider (names, descriptions, parameter schemas)."""
    return [
        {"name": a.name, "description": a.description, "params": a.params_json_schema()}
        for a in _REGISTRY
    ]
