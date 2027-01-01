"""Approval gate bound to the plan hash (task 31.2)."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, initialize, invariant, rule
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ocm.audit import verify_chain
from ocm.db import DEFAULT_TENANT_ID, AuditEntry
from ocm.db.mapping import UserMapping
from ocm.db.models import ConnectorInstance, JobKind, MigrationJob
from ocm.db.plans import MigrationPlan, PlanOrigin, PlanStatus
from ocm.db.scheduling import Schedule
from ocm.errors import AppError
from ocm.plans.actions import plan_hash
from ocm.plans.applier import PlanApplier
from ocm.plans.service import PlanService
from tests.engine_harness import memory_engine

ADMIN = "admin@example.com"
EXPRS = st.sampled_from(["0 1 * * *", "30 2 * * 1-5", "0 22 * * *"])


def _job(session: Session) -> MigrationJob:
    conns = [
        ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=n, type="fake") for n in ("s", "d")
    ]
    session.add_all(conns)
    session.flush()
    job = MigrationJob(
        tenant_id=DEFAULT_TENANT_ID,
        kind=JobKind.DATABASE,
        source_conn=conns[0].id,
        dest_conn=conns[1].id,
    )
    session.add(job)
    session.flush()
    return job


def _actions(job_id: uuid.UUID, expr: str, user: int) -> list[dict[str, Any]]:
    job = str(job_id)
    return [
        {"type": "schedule", "job": job, "kind": "cron", "action": "delta", "expr": expr},
        {
            "type": "map_user",
            "job": job,
            "source_identity": f"u{user}@src.example",
            "dest_identity": f"u{user}@dst.example",
            "confidence": 0.7,
            "ai_proposed": True,
        },
        {"type": "database_overwrite", "job": job, "objects": ["public.orders"]},
    ]


# Feature: open-cloud-migration, Property 39: Approval gate bound to plan hash
class ApprovalGate(RuleBasedStateMachine):
    @initialize()
    def setup(self) -> None:
        self.engine = memory_engine()
        self.session = Session(self.engine)
        self.job = _job(self.session)
        self.plan: MigrationPlan | None = None
        self.versions: list[MigrationPlan] = []
        self.approved_hash: str | None = None  # approval of the current version
        self.applied = False

    def teardown(self) -> None:
        self.session.close()
        self.engine.dispose()

    @rule(expr=EXPRS, user=st.integers(0, 3))
    def create_or_edit(self, expr: str, user: int) -> None:
        actions = _actions(self.job.id, expr, user)
        service = PlanService(self.session)
        if self.plan is None:
            self.plan = service.create(
                DEFAULT_TENANT_ID, ADMIN, name="p", origin=PlanOrigin.AI, actions=actions
            )
        elif self.applied:
            with pytest.raises(AppError) as refused:
                service.edit(self.plan, ADMIN, actions=actions)
            assert refused.value.code == "PLAN_APPLIED"
            return
        else:
            self.plan = service.edit(self.plan, ADMIN, actions=actions)
        self.versions.append(self.plan)
        self.approved_hash = None

    @rule()
    def approve_current(self) -> None:
        if self.plan is None:
            return
        service = PlanService(self.session)
        if self.applied:
            with pytest.raises(AppError):
                service.approve(self.plan, ADMIN, reviewed_hash=self.plan.plan_hash)
            return
        service.approve(self.plan, ADMIN, reviewed_hash=self.plan.plan_hash)
        self.approved_hash = self.plan.plan_hash

    @rule(data=st.data())
    def approve_stale_version_or_hash(self, data: st.DataObject) -> None:
        if not self.versions or self.applied:
            return
        old = data.draw(st.sampled_from(self.versions))
        service = PlanService(self.session)
        if old is not self.plan:
            with pytest.raises(AppError) as refused:
                service.approve(old, ADMIN, reviewed_hash=old.plan_hash)
            assert refused.value.code == "PLAN_SUPERSEDED"
        else:
            with pytest.raises(AppError) as mismatch:
                service.approve(self.plan, ADMIN, reviewed_hash="0" * 64)
            assert mismatch.value.code == "PLAN_HASH_MISMATCH"

    @rule(data=st.data())
    def apply(self, data: st.DataObject) -> None:
        if not self.versions:
            return
        target = data.draw(st.sampled_from(self.versions))
        before = self._applied_effects()
        try:
            result = PlanApplier(self.session).apply(target, ADMIN)
        except AppError as exc:
            assert not (target is self.plan and self.approved_hash and not self.applied), exc.code
            assert self._applied_effects() == before  # nothing changed
            return
        assert target is self.plan and self.approved_hash == target.plan_hash
        assert not self.applied
        self.applied = True
        entry = self.session.scalar(
            select(AuditEntry)
            .where(AuditEntry.action == "plan.applied")
            .order_by(AuditEntry.id.desc())
        )
        assert entry is not None
        assert entry.details_json["version"] == target.version == result.version
        assert entry.details_json["plan_hash"] == self.approved_hash
        job = self.session.get(MigrationJob, self.job.id)
        assert job is not None and job.options_json["overwrite_existing_objects"] == [
            "public.orders"
        ]

    @rule()
    def tamper_with_actions(self) -> None:
        """Changing stored actions without a new version voids the approval."""
        if self.plan is None or self.applied or self.approved_hash is None:
            return
        self.plan.actions_json = [*self.plan.actions_json[:-1]]
        self.session.flush()
        assert plan_hash(self.plan.actions_json) != self.approved_hash
        self.approved_hash = None
        # Restore a consistent plan for the next steps by editing it properly.
        self.plan = PlanService(self.session).edit(
            self.plan, ADMIN, actions=_actions(self.job.id, "0 1 * * *", 0)
        )
        self.versions.append(self.plan)

    def _applied_effects(self) -> tuple[int, int]:
        schedules = self.session.scalar(select(func.count()).select_from(Schedule)) or 0
        mappings = self.session.scalar(select(func.count()).select_from(UserMapping)) or 0
        return schedules, mappings

    @invariant()
    def one_current_version(self) -> None:
        if self.plan is None:
            return
        live = [v for v in self.versions if v.status is not PlanStatus.SUPERSEDED]
        assert live == [self.plan]
        assert verify_chain(self.session, DEFAULT_TENANT_ID).ok


ApprovalGate.TestCase.settings = settings(max_examples=60, stateful_step_count=12, deadline=None)
TestApprovalGate = ApprovalGate.TestCase
