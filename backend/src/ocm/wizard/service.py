"""Migration_Wizard backend (Req 21; design: Migration_Wizard).

The six screens are Connect, Discover, Map, Plan, Estimate and Approve. Connect and
Discover use the connector, job and assessment routes; this module serves Map and Plan:

- :func:`propose_mappings` proposes User_Mappings: exact (case-insensitive) email matches
  first, then the AI_Assistant for the rest. Without an LLM_Provider, or when its output is
  discarded, :func:`fuzzy_matches` matches display names and email local parts (21.3, 21.9).
- :func:`build_plan` turns the reviewed (possibly edited) mappings, Batches, schedule and
  destructive options into one ``pending_approval`` Migration_Plan with origin ``wizard``
  and a Cost_Estimator estimate (21.4, 21.5). Batches come from the request, the AI
  planner or the RuleBasedPlanner, and always pass the partition post-processor.

Nothing runs until the plan has a Plan_Approval of its hash (21.7, 21.8).
"""

from __future__ import annotations

import difflib
import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.ai.features import DirectoryUser, exact_email_matches, propose_plan, propose_user_mappings
from ocm.ai.gateway import Actor, AIGateway, AIOutputInvalidError, AIUnavailableError
from ocm.cost import CostEstimator, EstimateInputs, historical_throughput
from ocm.db.models import ConnectorInstance, MigrationJob
from ocm.db.plans import MigrationPlan, PlanOrigin
from ocm.plans.planner import (
    OwnerStats,
    PlanProposal,
    RuleBasedPlanner,
    estimate_duration,
    owner_stats,
    partition_batches,
    plan_actions,
    rule_risks,
    timeline,
)
from ocm.plans.service import PlanService

__all__ = [
    "FUZZY_THRESHOLD",
    "MAX_SCREENS",
    "SCREENS",
    "WizardMapping",
    "WizardPlanRequest",
    "build_plan",
    "fuzzy_matches",
    "propose_mappings",
]

SCREENS: Final = ("connect", "discover", "map", "plan", "estimate", "approve")
MAX_SCREENS: Final = 6
FUZZY_THRESHOLD: Final = 0.8


@dataclass(frozen=True, slots=True)
class WizardMapping:
    source_identity: str
    dest_identity: str
    method: Literal["email", "ai", "rules", "manual"]
    confidence: float


def _identity(user: DirectoryUser) -> str:
    return (user.email or user.id).strip()


def _name_key(user: DirectoryUser) -> str:
    raw = user.display_name or (user.email or "").split("@", 1)[0] or user.id
    return re.sub(r"[^a-z0-9]", "", raw.lower())


def fuzzy_matches(
    source: Sequence[DirectoryUser],
    dest: Sequence[DirectoryUser],
    *,
    threshold: float = FUZZY_THRESHOLD,
) -> list[WizardMapping]:
    """Rule-based matching of normalized names; each destination user is used once and a
    proposal's confidence is the name similarity in [threshold, 1]."""
    candidates = [(d, _name_key(d)) for d in dest]
    taken: set[str] = set()
    out: list[WizardMapping] = []
    for user in source:
        key = _name_key(user)
        if not key:
            continue
        best: tuple[float, DirectoryUser] | None = None
        for d, d_key in candidates:
            if d.id in taken or not d_key:
                continue
            ratio = difflib.SequenceMatcher(None, key, d_key).ratio()
            if ratio >= threshold and (best is None or ratio > best[0]):
                best = (ratio, d)
        if best is not None:
            taken.add(best[1].id)
            out.append(
                WizardMapping(_identity(user), _identity(best[1]), "rules", round(best[0], 3))
            )
    return out


def propose_mappings(
    gateway: AIGateway | None,
    actor: Actor,
    source: Sequence[DirectoryUser],
    dest: Sequence[DirectoryUser],
) -> tuple[list[WizardMapping], str | None]:
    """``(proposals, provider)``: exact email matches, then AI or rule-based matches."""
    by_id = {u.id: u for u in dest}
    matched, unmatched = exact_email_matches(source, dest)
    src_by_id = {u.id: u for u in source}
    proposals = [
        WizardMapping(_identity(src_by_id[s]), _identity(by_id[d]), "email", 1.0)
        for s, d in matched.items()
    ]
    if not unmatched:
        return proposals, None
    used = set(matched.values())
    free = [u for u in dest if u.id not in used]
    if gateway is not None:
        try:
            ai, _, response = propose_user_mappings(gateway, actor, source, dest)
            taken: set[str] = set()
            for p in ai:
                if p.dest_id in used or p.dest_id in taken:
                    continue
                taken.add(p.dest_id)
                proposals.append(
                    WizardMapping(
                        _identity(src_by_id[p.source_id]),
                        _identity(by_id[p.dest_id]),
                        "ai",
                        p.confidence,
                    )
                )
            return proposals, response.provider if response else None
        except (AIUnavailableError, AIOutputInvalidError):
            pass  # rule-based matching below (Req 21.9)
    return proposals + fuzzy_matches(unmatched, free), None


@dataclass
class WizardPlanRequest:
    name: str
    tz: str
    start: datetime
    mappings: list[tuple[str, str, bool]]  # source, dest, ai-proposed
    batches: list[tuple[str, list[str]]] | None = None
    overwrite_objects: list[str] = field(default_factory=list)
    workers: int = 8
    use_ai: bool = True
    compute_price: float | None = None
    egress_price: float | None = None
    currency: str | None = None


def _estimate(
    session: Session, job: MigrationJob, scope: Sequence[OwnerStats], req: WizardPlanRequest
) -> dict[str, Any]:
    source_type = session.scalar(
        select(ConnectorInstance.type).where(ConnectorInstance.id == job.source_conn)
    )
    throughput = historical_throughput(session, source_type or "")
    inputs = EstimateInputs(
        total_bytes=sum(s.bytes for s in scope),
        total_items=sum(s.item_count for s in scope),
        workers=max(1, req.workers),
        throughput_max=max(1, req.workers),
        throughput=throughput,
        compute_price=req.compute_price,
        egress_price=req.egress_price,
        currency=req.currency,
    )
    estimate = CostEstimator().estimate(inputs)
    return {
        "duration_s": estimate.duration_s,
        "compute_hours": estimate.compute_hours,
        "egress_bytes": estimate.egress_bytes,
        "effective_workers": estimate.effective_workers,
        "cost": estimate.cost,
        "currency": estimate.currency,
        "total_bytes": inputs.total_bytes,
        "total_items": inputs.total_items,
        "throughput_source": throughput.source,
    }


def build_plan(
    session: Session,
    gateway: AIGateway | None,
    actor: Actor,
    job: MigrationJob,
    req: WizardPlanRequest,
) -> MigrationPlan:
    """The wizard's Migration_Plan for ``job`` (module docstring). Not committed."""
    scope = owner_stats(session, job)
    proposal: PlanProposal | None = None
    if req.batches is not None:
        proposal = PlanProposal(
            batches=partition_batches(req.batches, scope),
            timeline=timeline(req.start, req.tz),
            duration_s=estimate_duration(scope, req.workers),
            risks=rule_risks(scope),
            planner="manual",
        )
    elif gateway is not None and req.use_ai:
        try:
            proposal, _ = propose_plan(
                gateway, actor, scope, start=req.start, tz=req.tz, workers=req.workers
            )
        except (AIUnavailableError, AIOutputInvalidError):
            proposal = None
    if proposal is None:
        proposal = RuleBasedPlanner().propose(scope, req.start, req.tz, workers=req.workers)
    ai_batches = proposal.planner == "ai"
    actions = plan_actions(job.id, proposal, ai=ai_batches)
    for n, (src, dst, ai) in enumerate(req.mappings, start=1):
        actions.append(
            {
                "id": f"map-{n}",
                "type": "map_user",
                "job": str(job.id),
                "source_identity": src,
                "dest_identity": dst,
                "ai_proposed": ai,
            }
        )
    if req.overwrite_objects:
        actions.append(
            {
                "id": "overwrite",
                "type": "database_overwrite",
                "job": str(job.id),
                "objects": sorted(set(req.overwrite_objects)),
            }
        )
    estimate = _estimate(session, job, scope, req)
    summary = {**proposal.summary(), "wizard": {"screens": list(SCREENS)}}
    return PlanService(session).create(
        job.tenant_id,
        actor.email,
        name=req.name,
        origin=PlanOrigin.WIZARD,
        actions=actions,
        source_ref=f"job:{job.id}",
        summary=summary,
        estimate=estimate,
    )
