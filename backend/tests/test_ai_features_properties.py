"""AI feature properties (tasks 31.4-31.6, 31.8): mapping proposals, plan partitions,
failure grouping, and discarding schema-invalid output."""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime
from typing import Any

import pytest
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from ocm.ai.features import (
    DirectoryUser,
    FailedItem,
    JobDraft,
    ScheduleProposal,
    _DiagnosesOut,
    _MappingsOut,
    _PlanOut,
    diagnose_failures,
    draft_job_from_text,
    exact_email_matches,
    group_failures,
    normalize_pattern,
    optimize_schedule,
    propose_plan,
    propose_user_mappings,
)
from ocm.ai.gateway import AIGateway, AIOutputInvalidError
from ocm.ai.router import LLMRouter
from ocm.db import DEFAULT_TENANT_ID, AuditEntry, Base
from ocm.plans.planner import (
    TARGET_BATCH_BYTES,
    OwnerStats,
    RuleBasedPlanner,
    partition_batches,
    plan_actions,
    timeline,
)
from tests.api_harness import FakeLLM
from tests.engine_harness import memory_engine

START = datetime(2027, 3, 26, 22, 0)  # the night before the EU DST change


class _Actor:
    email = "op@example.com"
    tenant_id = DEFAULT_TENANT_ID


def _gateway(session: Session, llm: FakeLLM) -> AIGateway:
    return AIGateway(session, LLMRouter(session, None, llm.factory))


# ----- Property 38 ------------------------------------------------------------------------

LOCALS = st.sampled_from(["ann", "bob", "cy", "dee", "eve"])
DOMAINS = st.sampled_from(["src.example", "dst.example", "Src.Example"])


@st.composite
def _directory(draw: st.DrawFn, prefix: str) -> list[DirectoryUser]:
    users = draw(
        st.lists(
            st.tuples(st.none() | st.builds("{}@{}".format, LOCALS, DOMAINS), st.text(max_size=10)),
            max_size=8,
        )
    )
    return [DirectoryUser(f"{prefix}{n}", email, name) for n, (email, name) in enumerate(users)]


# Feature: open-cloud-migration, Property 38: AI user-mapping proposals
@settings(max_examples=100, deadline=None)
@given(
    source=_directory("s"),
    dest=_directory("d"),
    picks=st.lists(st.tuples(st.integers(0, 9), st.integers(0, 9), st.floats(0, 1)), max_size=12),
)
def test_ai_proposals_cover_only_users_unmatched_by_email(
    source: list[DirectoryUser],
    dest: list[DirectoryUser],
    picks: list[tuple[int, int, float]],
) -> None:
    matched, unmatched = exact_email_matches(source, dest)
    # The fake LLM proposes any source user, matched or not, and unknown ids.
    reply = {
        "proposals": [
            {"source_id": f"s{a}", "dest_id": f"d{b}", "confidence": c} for a, b, c in picks
        ]
    }
    engine = memory_engine()
    with Session(engine) as session:
        llm = FakeLLM(replies=[reply])
        proposals, exact, _ = propose_user_mappings(_gateway(session, llm), _Actor(), source, dest)
    engine.dispose()
    unmatched_ids = {u.id for u in unmatched}
    assert exact == matched
    assert set(matched) | unmatched_ids == {u.id for u in source}
    assert not set(matched) & unmatched_ids
    if llm.calls:
        sent = {u["id"] for u in llm.calls[0][1]["source_users"]}
        assert sent == unmatched_ids  # only unmatched users reach the LLM
    else:
        assert not unmatched_ids
    assert {p.source_id for p in proposals} <= unmatched_ids
    assert len({p.source_id for p in proposals}) == len(proposals)
    assert {p.dest_id for p in proposals} <= {u.id for u in dest}
    assert all(0 <= p.confidence <= 1 for p in proposals)


# ----- Property 40 ------------------------------------------------------------------------

OWNER_STATS = st.lists(
    st.builds(
        OwnerStats,
        owner=st.sampled_from(["", "a@x", "b@x", "c@x", "d@x", "e@x", "f@x", "g@x"]),
        item_count=st.integers(0, 10**6),
        bytes=st.integers(0, 3 * TARGET_BATCH_BYTES),
    ),
    max_size=8,
    unique_by=lambda s: s.owner,
)
PROPOSED = st.lists(
    st.tuples(
        st.text("Bt 1", min_size=1, max_size=8),
        st.lists(st.sampled_from(["a@x", "b@x", "zz@x", "", "c@x", "h@x"]), max_size=6),
    ),
    max_size=4,
)


def _assert_partition(batches: list[Any], scope: list[OwnerStats]) -> None:
    owners = [o for b in batches for o in b.owners]
    assert len(owners) == len(set(owners))  # disjoint
    assert set(owners) == {s.owner for s in scope}  # union is the scope
    assert all(b.owners for b in batches)
    assert len({b.name for b in batches}) == len(batches)


def _assert_schedule(actions: list[dict[str, Any]]) -> None:
    kinds = [(a["type"], a.get("action")) for a in actions]
    assert kinds.count(("schedule", "run")) == 1  # initial pass
    assert kinds.count(("schedule", "delta")) == 3  # Delta_Pass schedule
    assert kinds.count(("cutover", None)) == 1
    initial = next(a["expr"] for a in actions if a.get("id") == "initial-pass")
    deltas = [a["expr"] for a in actions if str(a.get("id", "")).startswith("delta-")]
    cutover = next(a["at"] for a in actions if a["type"] == "cutover")
    times = [datetime.fromisoformat(v) for v in (initial, *deltas, cutover)]
    assert times == sorted(times) and len(set(times)) == len(times)


# Feature: open-cloud-migration, Property 40: Plans partition scope
@settings(max_examples=150, deadline=None)
@given(scope=OWNER_STATS, proposed=PROPOSED, tz=st.sampled_from(["UTC", "Europe/Berlin"]))
def test_rule_and_ai_plans_partition_the_scope(
    scope: list[OwnerStats], proposed: list[tuple[str, list[str]]], tz: str
) -> None:
    rules = RuleBasedPlanner().propose(scope, START, tz)
    _assert_partition(rules.batches, scope)
    by_owner = {s.owner: s for s in scope}
    for batch in rules.batches:
        size = sum(by_owner[o].bytes for o in batch.owners)
        assert size <= TARGET_BATCH_BYTES or len(batch.owners) == 1
    _assert_schedule(plan_actions(uuid.uuid4(), rules))

    _assert_partition(partition_batches(proposed, scope), scope)
    engine = memory_engine()
    with Session(engine) as session:
        llm = FakeLLM(replies=[{"batches": [{"name": n, "owners": o} for n, o in proposed]}])
        ai, _ = propose_plan(_gateway(session, llm), _Actor(), scope, start=START, tz=tz)
    engine.dispose()
    _assert_partition(ai.batches, scope)
    assert ai.planner == "ai"
    _assert_schedule(plan_actions(uuid.uuid4(), ai, ai=True))


def test_timeline_puts_three_nightly_deltas_before_the_cutover() -> None:
    plan = timeline(START, "Europe/Berlin")
    assert [d.isoformat() for d in plan.deltas] == [
        "2027-03-27T01:00:00",
        "2027-03-28T01:00:00",
        "2027-03-29T01:00:00",
    ]
    assert plan.cutover_at.isoformat() == "2027-03-29T07:00:00"


# ----- Property 41 ------------------------------------------------------------------------

FAILED = st.lists(
    st.builds(
        FailedItem,
        id=st.uuids(),
        error_code=st.none() | st.sampled_from(["PATH_TOO_LONG", "RATE_LIMITED", "QUOTA"]),
        path=st.builds(
            "/{}/{}{}".format,
            st.sampled_from(["Docs", "a/b"]),
            st.text("ab1", min_size=1, max_size=4),
            st.sampled_from(["", ".PDF", ".pdf", ".tar.gz", ".v2"]),
        ),
        size=st.none() | st.integers(0, 10**9),
    ),
    max_size=30,
    unique_by=lambda i: i.id,
)


# Feature: open-cloud-migration, Property 41: Failure grouping partition
@settings(max_examples=200, deadline=None)
@given(items=FAILED)
def test_failure_groups_partition_failed_items_by_error_code(items: list[FailedItem]) -> None:
    groups = group_failures(items)
    ids = [i for g in groups for i in g.item_ids]
    assert len(ids) == len(set(ids)) and set(ids) == {i.id for i in items}
    by_id = {i.id: i for i in items}
    for group in groups:
        codes = {by_id[i].error_code or "UNKNOWN" for i in group.item_ids}
        assert codes == {group.error_code}
        assert {normalize_pattern(by_id[i].path) for i in group.item_ids} == {group.pattern}
    assert len({(g.error_code, g.pattern) for g in groups}) == len(groups)


def test_diagnosis_attaches_ai_actions_to_groups() -> None:
    items = [
        FailedItem(uuid.uuid4(), "PATH_TOO_LONG", "/a/x.pdf", 5),
        FailedItem(uuid.uuid4(), "PATH_TOO_LONG", "/a/y.PDF", 7),
        FailedItem(uuid.uuid4(), None, "/a/z", None),
    ]
    reply = {"groups": [{"group_id": "g1", "diagnosis": "Path too deep.", "action": "rename"}]}
    engine = memory_engine()
    with Session(engine) as session:
        groups, _ = diagnose_failures(_gateway(session, FakeLLM(replies=[reply])), _Actor(), items)
    engine.dispose()
    assert [(g.error_code, g.pattern, len(g.item_ids)) for g in groups] == [
        ("PATH_TOO_LONG", "*.pdf", 2),
        ("UNKNOWN", "(none)", 1),
    ]
    assert (groups[0].action, groups[0].diagnosis) == ("rename", "Path too deep.")
    assert (groups[1].action, groups[1].diagnosis) == ("manual", None)


# ----- Property 42 ------------------------------------------------------------------------

JSON = st.recursive(
    st.none() | st.booleans() | st.integers() | st.floats(allow_nan=False) | st.text(max_size=5),
    lambda c: st.lists(c, max_size=3) | st.dictionaries(st.text(max_size=8), c, max_size=3),
    max_leaves=10,
)
CONNS = [(uuid.UUID(int=1), "src", "google_drive"), (uuid.UUID(int=2), "dst", "onedrive")]
OWNERS = [OwnerStats("a@x", 1, 10)]
FEATURES: dict[str, tuple[type[Any], Callable[[AIGateway], Any]]] = {
    "mappings": (
        _MappingsOut,
        lambda g: propose_user_mappings(
            g, _Actor(), [DirectoryUser("s1", "a@src.example")], [DirectoryUser("d1", "b@dst")]
        ),
    ),
    "diagnosis": (
        _DiagnosesOut,
        lambda g: diagnose_failures(g, _Actor(), [FailedItem(uuid.uuid4(), "X", "/f.txt")]),
    ),
    "schedule": (
        ScheduleProposal,
        lambda g: optimize_schedule(
            g, _Actor(), tz="UTC", concurrency=(1, 8), rate_limits_by_hour={}, quiet_by_hour={}
        ),
    ),
    "draft": (JobDraft, lambda g: draft_job_from_text(g, _Actor(), "move it", CONNS)),
    "plan": (_PlanOut, lambda g: propose_plan(g, _Actor(), OWNERS, start=START, tz="UTC")),
}
INVALID_EXAMPLES: dict[str, list[dict[str, Any]]] = {
    "mappings": [{"proposals": [{"source_id": "s1", "dest_id": "d1", "confidence": 1.5}]}],
    "diagnosis": [{"groups": [{"group_id": "g9", "diagnosis": "x", "action": "retry"}]}],
    "schedule": [
        {
            "windows": [{"start": "25:00", "end": "06:00"}],
            "concurrency_min": 1,
            "concurrency_max": 2,
        },
        {
            "windows": [{"start": "22:00", "end": "06:00"}],
            "concurrency_min": 9,
            "concurrency_max": 2,
        },
    ],
    "draft": [
        {"source_conn": str(uuid.UUID(int=1)), "dest_conn": str(uuid.UUID(int=1))},
        {"source_conn": str(uuid.UUID(int=1)), "dest_conn": str(uuid.UUID(int=7))},
        {
            "source_conn": str(uuid.UUID(int=1)),
            "dest_conn": str(uuid.UUID(int=2)),
            "schedule": {"kind": "cron", "expr": "not cron"},
        },
    ],
    "plan": [{"batches": [{"name": "", "owners": []}]}, {"risks": "none"}],
}


def _state(engine: Engine) -> dict[str, int]:
    """Row counts of every table except the Audit_Log."""
    with Session(engine) as session:
        return {
            t.name: session.scalar(select(func.count()).select_from(t)) or 0
            for t in Base.metadata.sorted_tables
            if t.name != "audit_log"
        }


def _check_discarded(engine: Engine, feature: str, output: Any) -> None:
    before = _state(engine)
    with Session(engine) as session:
        with pytest.raises(AIOutputInvalidError) as invalid:
            FEATURES[feature][1](_gateway(session, FakeLLM(replies=[output])))
        assert invalid.value.status_code == 422 and invalid.value.details["errors"]
        last = session.scalars(select(AuditEntry.action).order_by(AuditEntry.id.desc())).first()
        assert last == "ai.output_rejected"
    assert _state(engine) == before  # no state change


def _schema_valid(feature: str, output: Any) -> bool:
    try:
        FEATURES[feature][0].model_validate(output)
    except ValidationError:
        return False
    return True


# Feature: open-cloud-migration, Property 42: Schema-invalid AI output is discarded
@settings(max_examples=150, deadline=None)
@given(
    feature=st.sampled_from(sorted(FEATURES)),
    output=st.dictionaries(st.text(max_size=12), JSON, max_size=4) | JSON,
)
def test_schema_invalid_ai_output_is_discarded(feature: str, output: Any) -> None:
    assume(not _schema_valid(feature, output))
    engine = memory_engine()
    try:
        _check_discarded(engine, feature, output)
    finally:
        engine.dispose()


@pytest.mark.parametrize(
    ("feature", "output"),
    [(f, o) for f, outputs in INVALID_EXAMPLES.items() for o in outputs],
)
def test_semantically_invalid_ai_output_is_discarded(feature: str, output: dict[str, Any]) -> None:
    engine = memory_engine()
    try:
        _check_discarded(engine, feature, output)
    finally:
        engine.dispose()
