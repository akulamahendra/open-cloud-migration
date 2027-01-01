"""Request and response schemas of ``/api/v1``.

Request bodies forbid unknown fields. Responses never carry credential material: a
connector reports only whether it has a credential and when that credential expires.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping
from datetime import datetime
from typing import Annotated, Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, StringConstraints, model_validator

from ocm.db.mapping import MappingMethod
from ocm.db.models import BatchStatus, ItemStatus, JobKind, JobStatus
from ocm.db.permissions import PermissionOutcome, PrincipalKind
from ocm.db.scheduling import RollbackStatus, ScheduleAction, ScheduleKind
from ocm.logs import is_sensitive_key

__all__ = [
    "AutoMatchOut",
    "BatchCreate",
    "BatchOut",
    "ConcurrencyEventOut",
    "ConnectorCreate",
    "ConnectorOut",
    "ConnectorUpdate",
    "ControlResult",
    "CredentialPut",
    "DeltaResult",
    "ItemOut",
    "JobCreate",
    "JobOut",
    "JobProgress",
    "JobReport",
    "MappingConfirm",
    "MappingCsvImport",
    "MappingCsvIssue",
    "MappingCsvResult",
    "MappingGate",
    "MappingList",
    "MappingPut",
    "MappingValidation",
    "Page",
    "PermissionResultOut",
    "RollbackItemOut",
    "RollbackPreviewOut",
    "RollbackRequest",
    "RollbackRunOut",
    "ScheduleCreate",
    "ScheduleOut",
    "ThroughputOut",
    "UserMappingOut",
]

MAX_CREDENTIAL_BYTES: Final = 64 * 1024
MAX_DOCUMENT_BYTES: Final = 256 * 1024
MAX_BATCH_ITEMS: Final = 10_000

Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
ConnectorType = Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_.-]{0,99}$")]
JsonObject = dict[str, JsonValue]


def _check_size(value: Mapping[str, Any] | None, limit: int, label: str) -> None:
    if value is not None and len(json.dumps(value).encode("utf-8")) > limit:
        raise ValueError(f"{label} exceeds {limit} bytes")


def _sensitive_paths(value: Any, path: str = "") -> list[str]:
    if isinstance(value, Mapping):
        found: list[str] = []
        for key, item in value.items():
            child = f"{path}.{key}" if path else str(key)
            if is_sensitive_key(key):
                found.append(child)
            found.extend(_sensitive_paths(item, child))
        return found
    if isinstance(value, list):
        return [p for i, item in enumerate(value) for p in _sensitive_paths(item, f"{path}[{i}]")]
    return []


def _check_config(config: Mapping[str, Any] | None) -> None:
    """``config`` is returned by the API, so secrets belong in ``credentials`` instead."""
    if config is None:
        return
    _check_size(config, MAX_DOCUMENT_BYTES, "config")
    paths = _sensitive_paths(config)
    if paths:
        raise ValueError(f"config must not hold secrets; move {paths} to credentials")


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Page[T](BaseModel):
    items: list[T]
    total: int
    limit: int
    offset: int


# ----- connectors -----------------------------------------------------------------------


class ConnectorCreate(_Body):
    name: Name
    type: ConnectorType
    plugin_version: Annotated[str, StringConstraints(max_length=64)] | None = None
    config: JsonObject = Field(default_factory=dict)
    credentials: JsonObject | None = Field(
        default=None, description="Tokens and secrets; encrypted at rest and never returned."
    )
    credentials_expires_at: datetime | None = None

    @model_validator(mode="after")
    def _validate(self) -> ConnectorCreate:
        _check_config(self.config)
        _check_size(self.credentials, MAX_CREDENTIAL_BYTES, "credentials")
        return self


class ConnectorUpdate(_Body):
    name: Name | None = None
    config: JsonObject | None = None

    @model_validator(mode="after")
    def _validate(self) -> ConnectorUpdate:
        _check_config(self.config)
        return self


class CredentialPut(_Body):
    credentials: JsonObject = Field(min_length=1)
    expires_at: datetime | None = None

    @model_validator(mode="after")
    def _validate(self) -> CredentialPut:
        _check_size(self.credentials, MAX_CREDENTIAL_BYTES, "credentials")
        return self


class ConnectorOut(BaseModel):
    id: uuid.UUID
    name: str
    type: str
    plugin_version: str | None
    config: dict[str, Any]
    has_credential: bool
    credential_expires_at: datetime | None
    created_at: datetime | None


# ----- jobs -----------------------------------------------------------------------------


class JobCreate(_Body):
    kind: JobKind = JobKind.STORAGE
    source_conn: uuid.UUID
    dest_conn: uuid.UUID
    scope: JsonObject = Field(default_factory=dict)
    options: JsonObject = Field(default_factory=dict)
    concurrency_min: int = Field(default=1, ge=1, le=1000)
    concurrency_max: int = Field(default=8, ge=1, le=1000)
    max_retries: int = Field(default=3, ge=0, le=20)
    adaptive: bool = False
    self_healing: bool = False

    @model_validator(mode="after")
    def _validate(self) -> JobCreate:
        if self.concurrency_min > self.concurrency_max:
            raise ValueError("concurrency_min must not exceed concurrency_max")
        _check_size(self.scope, MAX_DOCUMENT_BYTES, "scope")
        _check_size(self.options, MAX_DOCUMENT_BYTES, "options")
        if "overwrite_existing_objects" in self.options:
            # Only an approved database_overwrite PlannedAction sets it (Req 29.7).
            raise ValueError("overwrite_existing_objects requires an approved Migration_Plan")
        return self


class JobOut(BaseModel):
    id: uuid.UUID
    plan_id: uuid.UUID | None
    kind: JobKind
    source_conn: uuid.UUID
    dest_conn: uuid.UUID
    scope: dict[str, Any]
    options: dict[str, Any]
    status: JobStatus
    concurrency_min: int
    concurrency_max: int
    max_retries: int
    adaptive: bool
    self_healing: bool
    last_pass_at: datetime | None
    created_at: datetime | None


class ControlResult(BaseModel):
    job_id: uuid.UUID
    command: Literal["run", "pause", "resume", "cancel"]
    status: JobStatus


# ----- items and batches ----------------------------------------------------------------


class ItemOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_id: uuid.UUID
    batch_id: uuid.UUID | None
    source_id: str
    source_path: str
    dest_id: str | None
    dest_path: str | None
    original_name: str | None
    type: str
    size: int | None
    status: ItemStatus
    attempt: int
    failure_count: int
    error_code: str | None
    owner_source_user: str | None
    created_at: datetime | None


class BatchCreate(_Body):
    name: Name
    item_ids: list[uuid.UUID] = Field(default_factory=list, max_length=MAX_BATCH_ITEMS)


class BatchOut(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID
    name: str
    status: BatchStatus
    validated_at: datetime | None
    created_at: datetime | None
    item_count: int


# ----- progress and reports -------------------------------------------------------------


class JobProgress(BaseModel):
    job_id: uuid.UUID
    status: JobStatus
    counts: dict[ItemStatus, int] = Field(description="Item counts for every item status.")
    total_items: int
    bytes_total: int
    bytes_done: int


class JobReport(JobProgress):
    kind: Literal["summary"] = "summary"
    errors_by_code: dict[str, int]
    generated_at: datetime
    # Req 12.1: duration from the first run to the terminal state (or now) and throughput.
    duration_s: float | None = None
    throughput_bytes_per_s: float | None = None
    throughput_items_per_s: float | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None


# ----- user and permission mapping ----------------------------------------------------

MAX_MAPPING_CSV_CHARS: Final = 5 * 1024 * 1024
Identity = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=320)]


class UserMappingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    source_identity: str
    dest_identity: str
    method: MappingMethod
    confirmed: bool
    valid: bool | None = Field(description="None until the destination account is checked.")
    invalid_reason: str | None
    updated_at: datetime | None


class MappingGate(BaseModel):
    """Whether the job may start, given its mappings (Req 5.3, 5.4)."""

    required: bool
    ready: bool
    unconfirmed: int
    invalid: int
    unvalidated: int
    unmapped: int
    blocked_owners: int


class MappingList(BaseModel):
    items: list[UserMappingOut]
    total: int
    gate: MappingGate


class MappingPut(_Body):
    source_identity: Identity
    dest_identity: Identity


class MappingConfirm(_Body):
    source_identities: list[Identity] = Field(default_factory=list, max_length=10_000)
    all: bool = Field(default=False, description="Confirm every mapping of the job.")


class MappingCsvImport(_Body):
    csv: Annotated[str, StringConstraints(max_length=MAX_MAPPING_CSV_CHARS)]


class MappingCsvIssue(BaseModel):
    line: int
    code: str
    message: str
    column: str | None


class MappingCsvResult(BaseModel):
    created: int
    updated: int
    unchanged: int


class MappingValidation(BaseModel):
    valid: int
    invalid: int
    unvalidated: int
    changed: int
    directory_imported: bool


class AutoMatchOut(BaseModel):
    created: int
    updated: int
    unchanged: int
    kept_explicit: int


class PermissionResultOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    item_id: uuid.UUID
    principal: str
    principal_type: PrincipalKind
    dest_principal: str | None
    source_role: str
    dest_role: str | None
    outcome: PermissionOutcome
    reason: str | None
    notification_sent: bool


# ----- delta passes ---------------------------------------------------------------------


class DeltaResult(BaseModel):
    job_id: uuid.UUID
    status: JobStatus


# ----- rollback -------------------------------------------------------------------------


class RollbackItemOut(BaseModel):
    item_id: uuid.UUID
    source_path: str
    reversible: bool
    reasons: list[str] = Field(description="Why the item cannot be fully reversed.")


class RollbackPreviewOut(BaseModel):
    """Counts shown before the Administrator confirms a rollback (Req 8.5)."""

    batch_id: uuid.UUID
    total: int
    reversible: int
    irreversible: int
    reasons: dict[str, int]
    items: list[RollbackItemOut] = Field(description="Irreversible items first, at most 500.")


class RollbackRequest(_Body):
    confirm: Literal[True] = Field(description="Must be true: the rollback cannot be undone.")


class RollbackRunOut(BaseModel):
    id: uuid.UUID
    job_id: uuid.UUID
    batch_id: uuid.UUID
    status: RollbackStatus
    requested_by: str
    requested_at: datetime | None
    finished_at: datetime | None
    reversible: int
    irreversible: int
    reversed: int
    failed: int
    items: list[dict[str, Any]] = Field(
        description="Per-item outcome: reversed, irreversible, failed or nothing, with reasons."
    )


# ----- schedules and throughput ---------------------------------------------------------

HhMm = Annotated[str, StringConstraints(pattern=r"^([01]\d|2[0-3]):[0-5]\d$")]


class ScheduleCreate(_Body):
    kind: ScheduleKind
    action: ScheduleAction = ScheduleAction.RUN
    expr: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=200)]
    tz: Annotated[str, StringConstraints(min_length=1, max_length=64)] = "UTC"
    window_start: HhMm | None = None
    window_end: HhMm | None = None
    enabled: bool = True


class ScheduleOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    job_id: uuid.UUID
    kind: ScheduleKind
    action: ScheduleAction
    expr: str
    tz: str
    window_start: str | None
    window_end: str | None
    enabled: bool
    next_run_at: datetime | None
    last_run_at: datetime | None
    window_ends_at: datetime | None
    last_outcome: str | None
    created_at: datetime | None


class ConcurrencyEventOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    ts: datetime
    connector_account: str
    old: int
    new: int
    trigger: str


class ThroughputOut(BaseModel):
    """Current concurrency and its history for the concurrency chart (Req 10.5)."""

    job_id: uuid.UUID
    adaptive: bool
    concurrency_min: int
    concurrency_max: int
    current_limit: int
    in_progress: int
    events: list[ConcurrencyEventOut]
