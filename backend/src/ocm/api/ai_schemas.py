"""Request and response bodies of the AI_Assistant routes (Req 18-20)."""

from __future__ import annotations

import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, SecretStr

from ocm.ai.allowlist import DEFAULT_MAX_LEN, MAX_FIELDS
from ocm.db.ai import LLMProviderName

__all__ = [
    "AIStatusOut",
    "AllowlistOut",
    "AllowlistPut",
    "DiagnosisGroupOut",
    "DiagnosisOut",
    "JobDraftIn",
    "JobDraftOut",
    "MappingProposalOut",
    "MappingProposalsOut",
    "PlanProposeIn",
    "ProviderOut",
    "ProviderPut",
    "ProvidersOut",
    "ScheduleOptimizeIn",
    "ScheduleProposalOut",
]

_REGION = r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$"


class _In(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AIStatusOut(BaseModel):
    enabled: bool
    available: bool
    provider: LLMProviderName | None
    external: bool
    model: str | None
    region: str | None
    reachable: bool | None


class AllowlistOut(BaseModel):
    version: int
    fields: list[str]
    max_len: int
    denylist: list[str]


class AllowlistPut(_In):
    fields: list[str] = Field(max_length=MAX_FIELDS)
    max_len: int = Field(default=DEFAULT_MAX_LEN, ge=1, le=100_000)


class ProviderOut(BaseModel):
    provider: LLMProviderName
    enabled: bool
    external: bool
    model: str
    base_url: str
    region: str | None
    has_api_key: bool
    confirmed_fields: list[str]
    # True when the confirmed fields cover the active allowlist (external providers).
    confirmation_current: bool
    selected: bool


class ProvidersOut(BaseModel):
    allowlist_version: int
    allowlist_fields: list[str]
    providers: list[ProviderOut]


class ProviderPut(_In):
    provider: LLMProviderName
    enabled: bool
    model: str | None = Field(default=None, min_length=1, max_length=200)
    base_url: str | None = Field(default=None, pattern=r"^https?://\S{1,480}$")
    region: str | None = Field(default=None, pattern=_REGION)
    api_key: SecretStr | None = Field(default=None, min_length=1, max_length=500)
    # Enabling an external provider: the allowlist fields shown to and confirmed by the
    # Administrator (Req 19.3).
    confirm_fields: list[str] | None = Field(default=None, max_length=MAX_FIELDS)


class MappingProposalOut(BaseModel):
    source_id: str
    source_email: str | None
    dest_id: str
    dest_email: str | None
    confidence: float


class MappingProposalsOut(BaseModel):
    provider: str | None
    exact_matches: int
    unmatched: int
    proposals: list[MappingProposalOut]


class DiagnosisGroupOut(BaseModel):
    group_id: str
    error_code: str
    pattern: str
    count: int
    item_ids: list[uuid.UUID]  # at most 100
    total_size: int
    sample_paths: list[str]
    diagnosis: str | None
    action: str


class DiagnosisOut(BaseModel):
    provider: str | None
    failed_items: int
    groups: list[DiagnosisGroupOut]


class ScheduleOptimizeIn(_In):
    tz: str = Field(default="UTC", max_length=64)


class ScheduleWindowOut(BaseModel):
    start: str
    end: str
    days: str


class ScheduleProposalOut(BaseModel):
    provider: str
    tz: str
    windows: list[ScheduleWindowOut]
    concurrency_min: int
    concurrency_max: int
    rationale: str


class JobDraftIn(_In):
    description: str = Field(min_length=1, max_length=4000)


class JobDraftOut(BaseModel):
    provider: str
    draft: dict[str, Any]


class PlanProposeIn(_In):
    name: str | None = Field(default=None, min_length=1, max_length=200)
    tz: str = Field(default="UTC", max_length=64)
    # Local start of the initial pass; default the next 22:00 in ``tz``.
    start_at: datetime | None = None
    # Use the RuleBasedPlanner when no LLM_Provider is available (Req 21.9).
    fallback: bool = True
    workers: int = Field(default=8, ge=1, le=256)
