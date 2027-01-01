"""AI_Assistant features (Req 20.1, 20.3-20.7, 21.3).

Each feature builds a metadata payload, sends it through the :class:`AIGateway` and returns
a schema-validated result. Output that fails its schema or semantic check is discarded by
the gateway (``422 AI_OUTPUT_INVALID``) and nothing is stored (20.7). Features never change
state themselves: their results are proposals that become PlannedActions of a
Migration_Plan, applied only after a Plan_Approval (20.2).

- :func:`propose_user_mappings`: source users not matched by exact email; every
  proposal names a sent source user and a sent destination user with a confidence in [0, 1].
- :func:`diagnose_failures`: :func:`group_failures` partitions failed items by
  ``(error_code, pattern)``; the AI proposes a diagnosis and an action per group.
- :func:`optimize_schedule`: time windows and concurrency from rate-limit history.
- :func:`draft_job_from_text`: a Migration_Job draft from a description.
- :func:`propose_plan`: Batches, duration and risks; the Batches pass
  :func:`ocm.plans.planner.partition_batches`.
"""

from __future__ import annotations

import posixpath
import re
import uuid
from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from ocm.ai.gateway import Actor, AIGateway, AIResponse, AITask
from ocm.db.models import JobKind
from ocm.db.scheduling import ScheduleKind
from ocm.plans.planner import (
    TARGET_BATCH_BYTES,
    OwnerStats,
    PlanProposal,
    estimate_duration,
    partition_batches,
    rule_risks,
    timeline,
)
from ocm.scheduling.spec import InvalidScheduleError, ScheduleSpec

__all__ = [
    "DirectoryUser",
    "FailedItem",
    "FailureGroup",
    "JobDraft",
    "MappingProposal",
    "ScheduleProposal",
    "diagnose_failures",
    "draft_job_from_text",
    "exact_email_matches",
    "group_failures",
    "normalize_pattern",
    "optimize_schedule",
    "propose_plan",
    "propose_user_mappings",
]

MAX_USERS: Final = 1000
MAX_GROUPS: Final = 200
SAMPLE_PATHS: Final = 3
_HHMM: Final = r"^([01]\d|2[0-3]):[0-5]\d$"


class _Out(BaseModel):
    model_config = ConfigDict(extra="ignore")


# ----- user mappings (20.1) ---------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class DirectoryUser:
    id: str
    email: str | None
    display_name: str | None = None
    attributes: tuple[tuple[str, str], ...] = ()

    def payload(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "email": self.email,
            "display_name": self.display_name,
            "attributes": dict(self.attributes),
        }


class _ProposalOut(_Out):
    source_id: str = Field(min_length=1, max_length=1024)
    dest_id: str = Field(min_length=1, max_length=1024)
    confidence: float = Field(ge=0, le=1)


class _MappingsOut(_Out):
    proposals: list[_ProposalOut] = Field(max_length=MAX_USERS)


@dataclass(frozen=True, slots=True)
class MappingProposal:
    source_id: str
    source_email: str | None
    dest_id: str
    dest_email: str | None
    confidence: float


def _key(email: str | None) -> str | None:
    return email.strip().lower() if email and email.strip() else None


def exact_email_matches(
    source: Sequence[DirectoryUser], dest: Sequence[DirectoryUser]
) -> tuple[dict[str, str], list[DirectoryUser]]:
    """``(source id -> dest id matched by case-insensitive email, unmatched source users)``."""
    by_email: dict[str, str] = {}
    for user in dest:
        key = _key(user.email)
        if key is not None:
            by_email.setdefault(key, user.id)
    matched: dict[str, str] = {}
    unmatched: list[DirectoryUser] = []
    for user in source:
        key = _key(user.email)
        if key is not None and key in by_email:
            matched[user.id] = by_email[key]
        else:
            unmatched.append(user)
    return matched, unmatched


_MAPPING_TASK = AITask(
    name="propose_user_mappings",
    instructions=(
        "You match user accounts between two directories for a migration. For each source "
        "user, propose the destination user that is the same person, using names, emails "
        "and directory attributes. Give a confidence between 0 and 1. Leave out source "
        "users with no plausible match. Use only ids from the input."
    ),
    output_model=_MappingsOut,
)


def propose_user_mappings(
    gateway: AIGateway,
    actor: Actor,
    source: Sequence[DirectoryUser],
    dest: Sequence[DirectoryUser],
) -> tuple[list[MappingProposal], dict[str, str], AIResponse[_MappingsOut] | None]:
    """AI proposals for the source users exact email matching left unmatched.

    Returns ``(proposals, exact matches, gateway response)``; no request is sent when
    every source user matched. Proposals naming a user that was not sent, a duplicate
    source user, or a destination user already matched exactly are dropped.
    """
    matched, unmatched = exact_email_matches(source, dest)
    if not unmatched:
        return [], matched, None
    sent_source = unmatched[:MAX_USERS]
    sent_dest = list(dest)[:MAX_USERS]
    response = gateway.send(
        _MAPPING_TASK,
        {
            "source_users": [u.payload() for u in sent_source],
            "dest_users": [u.payload() for u in sent_dest],
        },
        actor,
    )
    sources = {u.id: u for u in sent_source}
    dests = {u.id: u for u in sent_dest}
    proposals: list[MappingProposal] = []
    seen: set[str] = set()
    for p in response.output.proposals:
        if p.source_id not in sources or p.dest_id not in dests or p.source_id in seen:
            continue
        seen.add(p.source_id)
        proposals.append(
            MappingProposal(
                p.source_id,
                sources[p.source_id].email,
                p.dest_id,
                dests[p.dest_id].email,
                p.confidence,
            )
        )
    return proposals, matched, response


# ----- failure diagnosis (20.4) -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class FailedItem:
    id: uuid.UUID
    error_code: str | None
    path: str
    size: int | None = None


@dataclass
class FailureGroup:
    group_id: str
    error_code: str
    pattern: str
    item_ids: list[uuid.UUID]
    total_size: int
    sample_paths: list[str]
    diagnosis: str | None = None
    action: str = "manual"


_DIGITS: Final = re.compile(r"\d+")


def normalize_pattern(path: str) -> str:
    """The item's pattern: its file extension (lowercase, digits as ``#``) or ``(none)``."""
    name = posixpath.basename(path.rstrip("/"))
    ext = posixpath.splitext(name)[1].lower()
    return f"*{_DIGITS.sub('#', ext)}" if ext else "(none)"


def group_failures(items: Iterable[FailedItem]) -> list[FailureGroup]:
    """Disjoint groups covering every item; each group shares one error code (Property 41)."""
    buckets: dict[tuple[str, str], list[FailedItem]] = defaultdict(list)
    for item in items:
        buckets[(item.error_code or "UNKNOWN", normalize_pattern(item.path))].append(item)
    groups = []
    for n, (key, members) in enumerate(sorted(buckets.items()), start=1):
        groups.append(
            FailureGroup(
                group_id=f"g{n}",
                error_code=key[0],
                pattern=key[1],
                item_ids=[m.id for m in members],
                total_size=sum(m.size or 0 for m in members),
                sample_paths=[m.path for m in members[:SAMPLE_PATHS]],
            )
        )
    return groups


FailureAction = Literal["retry", "retry_later", "rename", "skip", "manual"]


class _DiagnosisOut(_Out):
    group_id: str = Field(min_length=1, max_length=32)
    diagnosis: str = Field(min_length=1, max_length=1000)
    action: FailureAction


class _DiagnosesOut(_Out):
    groups: list[_DiagnosisOut] = Field(max_length=MAX_GROUPS)


def _diagnosis_task(known: set[str]) -> AITask[_DiagnosesOut]:
    def check(out: _DiagnosesOut) -> list[str]:
        ids = [g.group_id for g in out.groups]
        problems = [f"unknown group_id {g}" for g in ids if g not in known]
        if len(set(ids)) != len(ids):
            problems.append("a group_id appears more than once")
        return problems

    return AITask(
        name="diagnose_failures",
        instructions=(
            "You diagnose failed items of a cloud migration. Each group shares an error code "
            "and a file pattern. For each group give a short diagnosis and one action: retry, "
            "retry_later, rename, skip or manual."
        ),
        output_model=_DiagnosesOut,
        check=check,
    )


def diagnose_failures(
    gateway: AIGateway, actor: Actor, items: Iterable[FailedItem]
) -> tuple[list[FailureGroup], AIResponse[_DiagnosesOut] | None]:
    groups = group_failures(items)
    if not groups:
        return [], None
    sent = groups[:MAX_GROUPS]
    response = gateway.send(
        _diagnosis_task({g.group_id for g in sent}),
        {
            "groups": [
                {
                    "group_id": g.group_id,
                    "error_code": g.error_code,
                    "pattern": g.pattern,
                    "count": len(g.item_ids),
                    "total_size": g.total_size,
                    "sample_paths": g.sample_paths,
                }
                for g in sent
            ]
        },
        actor,
    )
    by_id = {d.group_id: d for d in response.output.groups}
    for group in groups:
        found = by_id.get(group.group_id)
        if found is not None:
            group.diagnosis, group.action = found.diagnosis, found.action
    return groups, response


# ----- schedule optimization (20.5) -------------------------------------------------------


class _WindowOut(_Out):
    start: str = Field(pattern=_HHMM)
    end: str = Field(pattern=_HHMM)
    days: str = Field(default="*", max_length=20)


class ScheduleProposal(_Out):
    windows: list[_WindowOut] = Field(min_length=1, max_length=7)
    concurrency_min: int = Field(ge=1, le=256)
    concurrency_max: int = Field(ge=1, le=256)
    rationale: str = Field(default="", max_length=1000)


def _check_schedule(tz: str) -> Any:
    def check(out: ScheduleProposal) -> list[str]:
        problems = []
        if out.concurrency_min > out.concurrency_max:
            problems.append("concurrency_min exceeds concurrency_max")
        for w in out.windows:
            try:
                ScheduleSpec(ScheduleKind.WINDOW, w.days, tz, w.start, w.end).validate()
            except InvalidScheduleError as exc:
                problems.append(f"window {w.start}-{w.end}: {exc}")
        return problems

    return check


def optimize_schedule(
    gateway: AIGateway,
    actor: Actor,
    *,
    tz: str,
    concurrency: tuple[int, int],
    rate_limits_by_hour: dict[int, int],
    quiet_by_hour: dict[int, int],
) -> AIResponse[ScheduleProposal]:
    task: AITask[ScheduleProposal] = AITask(
        name="optimize_schedule",
        instructions=(
            "You plan when a cloud migration should run. From the hourly counts of rate-limit "
            "events (the provider throttled) and quiet events (concurrency could grow), "
            "propose daily time windows (HH:MM, local time, days as a cron day-of-week field) "
            "and a concurrency range that avoids throttling."
        ),
        output_model=ScheduleProposal,
        check=_check_schedule(tz),
    )
    return gateway.send(
        task,
        {
            "tz": tz,
            "concurrency": {"min": concurrency[0], "max": concurrency[1]},
            "rate_limit_events": [
                {"hour": h, "count": c} for h, c in sorted(rate_limits_by_hour.items())
            ],
            "quiet_events": [{"hour": h, "count": c} for h, c in sorted(quiet_by_hour.items())],
        },
        actor,
    )


# ----- job drafts (20.6) ------------------------------------------------------------------


class _DraftMapping(_Out):
    source_identity: str = Field(min_length=1, max_length=320)
    dest_identity: str = Field(min_length=1, max_length=320)


class _DraftSchedule(_Out):
    kind: ScheduleKind
    expr: str = Field(min_length=1, max_length=200)
    tz: str = Field(default="UTC", max_length=64)
    window_start: str | None = None
    window_end: str | None = None


class JobDraft(_Out):
    kind: JobKind = JobKind.STORAGE
    source_conn: uuid.UUID
    dest_conn: uuid.UUID
    scope: dict[str, Any] = Field(default_factory=dict)
    mappings: list[_DraftMapping] = Field(default_factory=list, max_length=MAX_USERS)
    options: dict[str, Any] = Field(default_factory=dict)
    schedule: _DraftSchedule | None = None


def draft_job_from_text(
    gateway: AIGateway,
    actor: Actor,
    description: str,
    connectors: Sequence[tuple[uuid.UUID, str, str]],
) -> AIResponse[JobDraft]:
    known = {c[0] for c in connectors}

    def check(out: JobDraft) -> list[str]:
        problems = []
        for name in ("source_conn", "dest_conn"):
            if getattr(out, name) not in known:
                problems.append(f"{name} is not one of the connectors")
        if out.source_conn == out.dest_conn:
            problems.append("source_conn and dest_conn must differ")
        if out.schedule is not None:
            s = out.schedule
            try:
                ScheduleSpec(s.kind, s.expr, s.tz, s.window_start, s.window_end).validate()
            except InvalidScheduleError as exc:
                problems.append(f"schedule.{exc.field}: {exc}")
        return problems

    task: AITask[JobDraft] = AITask(
        name="draft_job_from_text",
        instructions=(
            "You turn an Administrator's description of a migration into a job draft. Pick "
            "source_conn and dest_conn from the listed connector ids, the kind (storage, mail, "
            "chat or database), a scope object, user mappings named in the description, "
            "options, and an optional schedule (kind at, cron or window)."
        ),
        output_model=JobDraft,
        check=check,
    )
    return gateway.send(
        task,
        {
            "description": description,
            "connectors": [{"id": str(i), "name": n, "type": t} for i, n, t in connectors],
        },
        actor,
    )


# ----- plans (20.3) -----------------------------------------------------------------------


class _BatchOut(_Out):
    name: str = Field(min_length=1, max_length=200)
    owners: list[str] = Field(max_length=20_000)


class _RiskOut(_Out):
    code: str = Field(min_length=1, max_length=64)
    message: str = Field(min_length=1, max_length=1000)
    owners: list[str] = Field(default_factory=list, max_length=200)


class _PlanOut(_Out):
    batches: list[_BatchOut] = Field(max_length=1000)
    estimated_duration_s: float | None = Field(default=None, ge=0)
    risks: list[_RiskOut] = Field(default_factory=list, max_length=100)


_PLAN_TASK = AITask(
    name="propose_plan",
    instructions=(
        "You split a migration into Batches. Each input owner has an item count, total_bytes, "
        "item types and path statistics. Group owners into Batches of about "
        "target_batch_bytes each (related owners together, very large owners alone), "
        "estimate the duration in seconds and list risks (code, message, owners)."
    ),
    output_model=_PlanOut,
)


def propose_plan(
    gateway: AIGateway,
    actor: Actor,
    scope: Sequence[OwnerStats],
    *,
    start: datetime,
    tz: str,
    workers: int = 8,
) -> tuple[PlanProposal, AIResponse[_PlanOut]]:
    response = gateway.send(
        _PLAN_TASK,
        {
            "target_batch_bytes": TARGET_BATCH_BYTES,
            "owners": [
                {
                    "owner": s.owner,
                    "item_count": s.item_count,
                    "total_bytes": s.bytes,
                    "types": list(s.types),
                    "max_path_depth": s.max_path_depth,
                    "max_path_length": s.max_path_length,
                }
                for s in scope
            ],
        },
        actor,
    )
    out = response.output
    risks = [r.model_dump() for r in out.risks] or rule_risks(scope)
    proposal = PlanProposal(
        batches=partition_batches(((b.name, b.owners) for b in out.batches), scope),
        timeline=timeline(start, tz),
        duration_s=(
            out.estimated_duration_s
            if out.estimated_duration_s is not None
            else estimate_duration(scope, workers)
        ),
        risks=risks,
        planner="ai",
    )
    return proposal, response
