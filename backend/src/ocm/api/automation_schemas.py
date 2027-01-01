"""Request and response bodies of the Phase 10 automation routes: Migration_Wizard,
Runbooks and GitOps, self-healing, and the Chat_Assistant (Req 21-24)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from ocm.api.plan_schemas import PlanOut
from ocm.db.automation import RemediationStatus, RunbookSource

__all__ = [
    "AssistantActionOut",
    "BuiltinRunbookOut",
    "ChatConfirm",
    "ChatIn",
    "ChatOut",
    "ChatTurn",
    "DiffOpOut",
    "GitOpsOut",
    "GitOpsPollOut",
    "GitOpsPut",
    "RemediationAllowlistEntry",
    "RemediationAllowlistOut",
    "RemediationAllowlistPut",
    "RemediationConfirm",
    "RemediationOut",
    "RunbookDetailOut",
    "RunbookDiffOut",
    "RunbookExportOut",
    "RunbookImportOut",
    "RunbookOut",
    "RunbookProblemOut",
    "RunbookText",
    "RunbookValidationOut",
    "WizardBatchIn",
    "WizardMappingIn",
    "WizardMappingOut",
    "WizardMappingsOut",
    "WizardPlanIn",
]


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ----- Migration_Wizard -------------------------------------------------------------------


class WizardMappingOut(BaseModel):
    source_identity: str
    dest_identity: str
    method: Literal["email", "ai", "rules", "manual"]
    confidence: float


class WizardMappingsOut(BaseModel):
    provider: str | None
    source_users: int
    dest_users: int
    exact_matches: int
    proposals: list[WizardMappingOut]


class WizardMappingIn(_In):
    source_identity: str = Field(min_length=1, max_length=320)
    dest_identity: str = Field(min_length=1, max_length=320)
    method: Literal["email", "ai", "rules", "manual"] = "manual"


class WizardBatchIn(_In):
    name: str = Field(min_length=1, max_length=200)
    owners: list[str] = Field(default_factory=list, max_length=20_000)


class WizardPlanIn(_In):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    tz: str = Field(default="UTC", min_length=1, max_length=64)
    start_at: datetime | None = None
    mappings: list[WizardMappingIn] = Field(default_factory=list, max_length=20_000)
    # Edited Batches (owners); omitted: the AI planner, or the RuleBasedPlanner.
    batches: list[WizardBatchIn] | None = Field(default=None, max_length=1000)
    # Destructive option: destination objects a database migration may overwrite.
    overwrite_objects: list[str] = Field(default_factory=list, max_length=10_000)
    workers: int = Field(default=8, ge=1, le=256)
    use_ai: bool = True
    compute_price: float | None = Field(default=None, ge=0)
    egress_price: float | None = Field(default=None, ge=0)
    currency: str | None = Field(default=None, pattern=r"^[A-Z]{3}$")


# ----- Runbooks and GitOps ----------------------------------------------------------------


class RunbookText(_In):
    yaml: str = Field(min_length=1, max_length=1_000_000)


class RunbookProblemOut(BaseModel):
    path: str
    message: str
    line: int | None = None


class RunbookValidationOut(BaseModel):
    valid: bool
    name: str | None
    errors: list[RunbookProblemOut]
    actions: list[dict[str, Any]]


class DiffOpOut(BaseModel):
    op: Literal["add", "change", "remove"]
    path: str
    value: Any = None
    before: Any = None


class RunbookDiffOut(BaseModel):
    name: str
    from_version: int | None
    operations: list[DiffOpOut]


class RunbookOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    name: str
    version: int
    schema_version: str
    builtin: bool
    source: RunbookSource
    git_commit: str | None
    created_by: str
    created_at: datetime


class RunbookDetailOut(RunbookOut):
    yaml: str


class RunbookImportOut(BaseModel):
    runbook: RunbookOut
    plan: PlanOut
    operations: list[DiffOpOut]


class BuiltinRunbookOut(BaseModel):
    name: str
    description: str | None
    yaml: str


class RunbookExportOut(BaseModel):
    plan_id: uuid.UUID
    name: str
    yaml: str


class GitOpsOut(BaseModel):
    configured: bool
    url: str | None = None
    branch: str | None = None
    path: str | None = None
    interval_minutes: int | None = None
    enabled: bool = False
    has_deploy_key: bool = False
    last_commit: str | None = None
    last_polled_at: datetime | None = None
    last_error: str | None = None


class GitOpsPut(_In):
    url: str = Field(min_length=1, max_length=1000)
    branch: str = Field(default="main", min_length=1, max_length=200)
    path: str = Field(default="", max_length=500, pattern=r"^[A-Za-z0-9._/-]*$")
    interval_minutes: int = Field(default=5, ge=1, le=1440)
    enabled: bool = True
    # A read-only deploy key (SSH private key); sealed, never returned.
    deploy_key: SecretStr | None = Field(default=None, max_length=20_000)


class GitOpsPollOut(BaseModel):
    commit: str | None
    changed: bool
    imported: list[dict[str, Any]]
    invalid: list[dict[str, Any]]
    unchanged: list[str]
    error: str | None


# ----- self-healing -----------------------------------------------------------------------


class RemediationAllowlistEntry(_In):
    error_class: str = Field(min_length=1, max_length=64)
    action: str = Field(min_length=1, max_length=64)
    effects: list[str] | None = Field(default=None, max_length=10)


class RemediationAllowlistOut(BaseModel):
    version: int
    entries: list[RemediationAllowlistEntry]
    actions: dict[str, list[str]]
    forbidden_effects: list[str]


class RemediationAllowlistPut(_In):
    entries: list[RemediationAllowlistEntry] = Field(max_length=100)


class RemediationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_id: uuid.UUID
    item_id: uuid.UUID
    error_code: str | None
    error_class: str
    classified_by: str
    action: str
    allowlist_version: int
    status: RemediationStatus
    attempts: int
    decided_by: str | None
    created_at: datetime
    updated_at: datetime


class RemediationConfirm(_In):
    approve: bool


# ----- Chat_Assistant ---------------------------------------------------------------------


class AssistantActionOut(BaseModel):
    name: str
    description: str
    http_method: str
    path: str
    required_permission: str
    requires_confirmation: bool
    allowed: bool
    params_schema: dict[str, Any]


class ChatTurn(_In):
    role: Literal["user", "assistant"]
    message: str = Field(min_length=1, max_length=4000)


class ChatConfirm(_In):
    action: str = Field(min_length=1, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict, max_length=20)


class ChatIn(_In):
    message: str | None = Field(default=None, min_length=1, max_length=4000)
    history: list[ChatTurn] = Field(default_factory=list, max_length=50)
    # Sent back to run an action that needed confirmation (Req 24.3); no LLM is asked.
    confirm: ChatConfirm | None = None


class ChatOut(BaseModel):
    status: Literal["reply", "declined", "confirmation_required", "executed", "failed"]
    message: str | None
    action: str | None
    params: dict[str, Any]
    reason: str | None
    http_status: int | None
    result: Any = None
    provider: str | None
    requires_confirmation: bool
