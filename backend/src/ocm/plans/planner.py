"""Migration_Plan building: RuleBasedPlanner and the Batch partition post-processor.

The scope of a plan is the job's items grouped by owner (:class:`OwnerStats`). A Batch is a
list of owners, and every plan (rule-based or AI) passes :func:`partition_batches`, so the
Batches are disjoint and together cover the scope exactly (Req 20.3, 21.4).

:class:`RuleBasedPlanner` (Req 21.9) packs owners into Batches of at most 50 GB
(``TARGET_BATCH_BYTES``, first fit by decreasing size; an owner larger than the target
gets a Batch of its own), schedules the initial pass, a Delta_Pass on each of the next three
nights at 01:00, and the Cutover after the third Delta_Pass. :func:`plan_actions` turns a
proposal into the PlannedActions of an existing job.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from datetime import datetime, time, timedelta
from typing import Any, Final
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ocm.cost import CostEstimator, EstimateInputs
from ocm.db.models import MigrationItem, MigrationJob

__all__ = [
    "DELTA_COUNT",
    "DELTA_TIME",
    "TARGET_BATCH_BYTES",
    "OwnerStats",
    "PlanProposal",
    "ProposedBatch",
    "RuleBasedPlanner",
    "Timeline",
    "owner_stats",
    "partition_batches",
    "plan_actions",
    "timeline",
]

GB: Final = 10**9
TARGET_BATCH_BYTES: Final = 50 * GB
DELTA_COUNT: Final = 3
DELTA_TIME: Final = time(1, 0)
INITIAL_TIME: Final = time(22, 0)
CUTOVER_DELAY: Final = timedelta(hours=6)
LONG_PATH: Final = 400
MANY_ITEMS: Final = 100_000


@dataclass(frozen=True, slots=True)
class OwnerStats:
    owner: str  # "" for items with no owner
    item_count: int
    bytes: int
    types: tuple[str, ...] = ()
    max_path_depth: int = 0
    max_path_length: int = 0


@dataclass
class ProposedBatch:
    name: str
    owners: list[str]
    bytes: int = 0
    item_count: int = 0


@dataclass(frozen=True, slots=True)
class Timeline:
    initial_at: datetime  # local, naive, in tz
    deltas: tuple[datetime, ...]
    cutover_at: datetime
    tz: str


@dataclass
class PlanProposal:
    batches: list[ProposedBatch]
    timeline: Timeline
    duration_s: float
    risks: list[dict[str, Any]] = field(default_factory=list)
    planner: str = "rules"

    def summary(self) -> dict[str, Any]:
        return {
            "planner": self.planner,
            "batches": [
                {"name": b.name, "owners": b.owners, "bytes": b.bytes, "item_count": b.item_count}
                for b in self.batches
            ],
            "duration_s": self.duration_s,
            "risks": self.risks,
            "initial_at": self.timeline.initial_at.isoformat(),
            "deltas": [d.isoformat() for d in self.timeline.deltas],
            "cutover_at": self.timeline.cutover_at.isoformat(),
            "tz": self.timeline.tz,
        }


def owner_stats(session: Session, job: MigrationJob) -> list[OwnerStats]:
    """The job's items grouped by owner (metadata only)."""
    rows = session.execute(
        select(
            MigrationItem.owner_source_user,
            func.count(),
            func.coalesce(func.sum(MigrationItem.size), 0),
            func.max(func.length(MigrationItem.source_path)),
        )
        .where(MigrationItem.job_id == job.id)
        .group_by(MigrationItem.owner_source_user)
    ).all()
    types: dict[str, set[str]] = {}
    depth: dict[str, int] = {}
    for owner, kind, path in session.execute(
        select(MigrationItem.owner_source_user, MigrationItem.type, MigrationItem.source_path)
        .where(MigrationItem.job_id == job.id)
        .limit(200_000)
    ):
        key = owner or ""
        types.setdefault(key, set()).add(kind)
        depth[key] = max(depth.get(key, 0), path.count("/"))
    return sorted(
        (
            OwnerStats(
                owner=owner or "",
                item_count=int(count),
                bytes=int(size),
                types=tuple(sorted(types.get(owner or "", set())))[:20],
                max_path_depth=depth.get(owner or "", 0),
                max_path_length=int(length or 0),
            )
            for owner, count, size, length in rows
        ),
        key=lambda s: s.owner,
    )


def _pack(
    owners: Sequence[OwnerStats], target: int, prefix: str, start: int
) -> list[ProposedBatch]:
    batches: list[ProposedBatch] = []
    for stat in sorted(owners, key=lambda s: (-s.bytes, s.owner)):
        home = next((b for b in batches if b.bytes + stat.bytes <= target), None)
        if home is None or stat.bytes > target:
            home = ProposedBatch(f"{prefix} {start + len(batches)}", [])
            batches.append(home)
        home.owners.append(stat.owner)
        home.bytes += stat.bytes
        home.item_count += stat.item_count
    return batches


def partition_batches(
    proposed: Iterable[tuple[str, Sequence[str]]],
    scope: Sequence[OwnerStats],
    *,
    target: int = TARGET_BATCH_BYTES,
) -> list[ProposedBatch]:
    """Disjoint Batches covering exactly the scope's owners.

    Unknown owners are dropped, an owner listed twice stays in its first Batch, empty
    Batches are dropped, and owners left out are packed into extra Batches.
    """
    by_owner = {s.owner: s for s in scope}
    taken: set[str] = set()
    result: list[ProposedBatch] = []
    names: set[str] = set()
    for name, owners in proposed:
        batch = ProposedBatch(name.strip()[:200] or f"Batch {len(result) + 1}", [])
        for owner in owners:
            if owner in by_owner and owner not in taken:
                taken.add(owner)
                batch.owners.append(owner)
                batch.bytes += by_owner[owner].bytes
                batch.item_count += by_owner[owner].item_count
        if batch.owners:
            if batch.name in names:
                batch.name = f"{batch.name} ({len(result) + 1})"[:200]
            names.add(batch.name)
            result.append(batch)
    rest = [s for s in scope if s.owner not in taken]
    for extra in _pack(rest, target, "Batch", len(result) + 1):
        while extra.name in names:
            extra.name = f"{extra.name}+"
        names.add(extra.name)
        result.append(extra)
    return result


def timeline(start: datetime, tz: str) -> Timeline:
    """Initial pass at ``start`` (local), Delta_Passes on the next three nights at 01:00,
    Cutover six hours after the third."""
    zone = ZoneInfo(tz)
    local = start.astimezone(zone).replace(tzinfo=None) if start.tzinfo else start
    local = local.replace(second=0, microsecond=0)
    first = datetime.combine(local.date() + timedelta(days=1), DELTA_TIME)
    if first - local < timedelta(hours=1):
        first += timedelta(days=1)
    deltas = tuple(first + timedelta(days=n) for n in range(DELTA_COUNT))
    return Timeline(local, deltas, deltas[-1] + CUTOVER_DELAY, tz)


def default_start(now: datetime, tz: str) -> datetime:
    """The next 22:00 local after ``now`` (UTC-aware)."""
    local = now.astimezone(ZoneInfo(tz)).replace(tzinfo=None)
    candidate = datetime.combine(local.date(), INITIAL_TIME)
    return candidate if candidate > local else candidate + timedelta(days=1)


def estimate_duration(scope: Sequence[OwnerStats], workers: int) -> float:
    inputs = EstimateInputs(
        total_bytes=sum(s.bytes for s in scope),
        total_items=sum(s.item_count for s in scope),
        workers=max(1, workers),
        throughput_max=max(1, workers),
    )
    return CostEstimator().estimate(inputs).duration_s


def rule_risks(
    scope: Sequence[OwnerStats], target: int = TARGET_BATCH_BYTES
) -> list[dict[str, Any]]:
    risks: list[dict[str, Any]] = []
    checks: tuple[tuple[str, Callable[[OwnerStats], bool], str], ...] = (
        ("LARGE_OWNER", lambda s: s.bytes > target, "owner holds more than one Batch target"),
        ("LONG_PATHS", lambda s: s.max_path_length > LONG_PATH, "paths longer than 400"),
        ("MANY_ITEMS", lambda s: s.item_count > MANY_ITEMS, "more than 100,000 items"),
    )
    for code, test, message in checks:
        owners = [s.owner for s in scope if test(s)]
        if owners:
            risks.append({"code": code, "message": message, "owners": owners[:50]})
    return risks


class RuleBasedPlanner:
    """Plans without an LLM_Provider (module docstring)."""

    def __init__(self, target: int = TARGET_BATCH_BYTES) -> None:
        self.target = target

    def propose(
        self, scope: Sequence[OwnerStats], start: datetime, tz: str, *, workers: int = 8
    ) -> PlanProposal:
        return PlanProposal(
            batches=partition_batches([], scope, target=self.target),
            timeline=timeline(start, tz),
            duration_s=estimate_duration(scope, workers),
            risks=rule_risks(scope, self.target),
            planner="rules",
        )


def plan_actions(
    job_id: uuid.UUID, proposal: PlanProposal, *, ai: bool = False
) -> list[dict[str, Any]]:
    """PlannedActions for an existing job: Batches, initial pass, deltas, Cutover."""
    job = str(job_id)
    tz = proposal.timeline.tz
    actions: list[dict[str, Any]] = [
        {
            "id": f"batch-{n}",
            "type": "create_batch",
            "job": job,
            "name": b.name,
            "owners": b.owners,
            "ai_proposed": ai,
        }
        for n, b in enumerate(proposal.batches, start=1)
    ]
    actions.append(
        {
            "id": "initial-pass",
            "type": "schedule",
            "job": job,
            "kind": "at",
            "action": "run",
            "expr": proposal.timeline.initial_at.isoformat(),
            "tz": tz,
            "ai_proposed": ai,
        }
    )
    actions += [
        {
            "id": f"delta-{n}",
            "type": "schedule",
            "job": job,
            "kind": "at",
            "action": "delta",
            "expr": at.isoformat(),
            "tz": tz,
            "ai_proposed": ai,
        }
        for n, at in enumerate(proposal.timeline.deltas, start=1)
    ]
    actions.append(
        {
            "id": "cutover",
            "type": "cutover",
            "job": job,
            "at": proposal.timeline.cutover_at.isoformat(),
            "tz": tz,
            "ai_proposed": ai,
        }
    )
    return actions
