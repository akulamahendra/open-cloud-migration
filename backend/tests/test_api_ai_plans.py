"""``/api/v1/plans`` and the AI_Assistant routes (tasks 30.5, 31.1, 31.3, 31.7).

The LLM_Provider is the harness's :class:`FakeLLM` (queued replies, recorded payloads), so
no request reaches a real provider.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.db import DEFAULT_TENANT_ID, AuditEntry
from ocm.db.mapping import DirectoryKind, DirectoryRecord, UserMapping
from ocm.db.models import ItemStatus, MigrationItem, MigrationJob, Role
from ocm.db.plans import MigrationPlan
from ocm.db.scheduling import ConcurrencyEvent, Schedule
from ocm.engine.retry import utcnow
from ocm.mapping.formats import identity_key
from tests.api_harness import API, Env, add_items, build_env, create_job

KEY = "sk-test-0123456789"


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    with build_env(tmp_path) as built:
        yield built


def _audit(env: Env, action: str) -> list[dict[str, Any]]:
    with Session(env.engine) as session:
        return [
            e.details_json
            for e in session.scalars(
                select(AuditEntry).where(AuditEntry.action == action).order_by(AuditEntry.id)
            )
        ]


def _plan_actions(job: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "type": "create_job",
            "ref": "copy",
            "source_conn": job["source_conn"],
            "dest_conn": job["dest_conn"],
            "scope": {"users": ["a@src.example"]},
        },
        {"type": "schedule", "job": "copy", "kind": "cron", "action": "delta", "expr": "0 1 * * *"},
        {"type": "cutover", "job": "copy", "at": "2099-01-05T07:00:00", "tz": "Europe/Berlin"},
        {
            "type": "map_user",
            "job": job["id"],
            "source_identity": "a@src.example",
            "dest_identity": "a@dst.example",
            "ai_proposed": True,
        },
    ]


def test_plan_lifecycle_requires_approval_of_the_current_hash(env: Env) -> None:
    c = env.client
    op, admin = env.headers(), env.headers(Role.ADMIN)
    job = create_job(env, op)
    actions = _plan_actions(job)

    bad = c.post(
        f"{API}/plans/validate",
        json={"actions": [{"type": "schedule", "job": "nope", "kind": "cron", "expr": "x"}]},
        headers=op,
    ).json()
    assert bad["valid"] is False and bad["plan_hash"] is None
    assert {e["path"] for e in bad["errors"]} == {"/actions/0/job", "/actions/0/expr"}
    ok = c.post(f"{API}/plans/validate", json={"actions": actions}, headers=op).json()
    assert ok["valid"] is True and [a["id"] for a in ok["actions"]] == ["a1", "a2", "a3", "a4"]

    refused = c.post(f"{API}/plans", json={"name": "p", "actions": actions[1:2]}, headers=op)
    assert refused.status_code == 422 and refused.json()["code"] == "PLAN_INVALID"
    created = c.post(f"{API}/plans", json={"name": "Wave 1", "actions": actions}, headers=op)
    assert created.status_code == 201, created.text
    v1 = created.json()
    assert v1["status"] == "pending_approval" and v1["version"] == 1
    assert v1["plan_hash"] == ok["plan_hash"] and v1["ai_proposed_actions"] == 1

    apply_url = f"{API}/plans/{v1['id']}/apply"
    unapproved = c.post(apply_url, headers=op)
    assert unapproved.status_code == 409 and unapproved.json()["code"] == "APPROVAL_REQUIRED"
    assert (
        c.post(
            f"{API}/plans/{v1['id']}/approve", json={"plan_hash": v1["plan_hash"]}, headers=op
        ).status_code
        == 403
    )  # Operators cannot approve
    stale = c.post(f"{API}/plans/{v1['id']}/approve", json={"plan_hash": "f" * 64}, headers=admin)
    assert stale.status_code == 409 and stale.json()["code"] == "PLAN_HASH_MISMATCH"
    approved = c.post(
        f"{API}/plans/{v1['id']}/approve", json={"plan_hash": v1["plan_hash"]}, headers=admin
    ).json()
    assert approved["status"] == "approved" and approved["approved"] is True

    # Editing after approval: a new version that needs its own approval (Req 21.8).
    edited_actions = [*actions[:1], {**actions[1], "expr": "30 1 * * *"}, *actions[2:]]
    v2 = c.put(f"{API}/plans/{v1['id']}", json={"actions": edited_actions}, headers=op).json()
    assert v2["version"] == 2 and v2["lineage_id"] == v1["id"] and v2["approved"] is False
    assert v2["plan_hash"] != v1["plan_hash"]
    old = c.get(f"{API}/plans/{v1['id']}", headers=op).json()
    assert old["status"] == "superseded"
    assert c.post(apply_url, headers=op).json()["code"] == "PLAN_SUPERSEDED"
    assert c.post(f"{API}/plans/{v2['id']}/apply", headers=op).json()["code"] == "APPROVAL_REQUIRED"

    diff = c.get(f"{API}/plans/{v2['id']}/diff", headers=op).json()
    assert diff["from_version"] == 1 and diff["to_version"] == 2
    assert diff["added"] == diff["removed"] == []
    assert [d["id"] for d in diff["changed"]] == ["a2"]
    assert diff["changed"][0]["after"]["expr"] == "30 1 * * *"
    against = c.get(f"{API}/plans/{v1['id']}/diff?against={v2['id']}", headers=op).json()
    assert against["from_version"] == 2

    c.post(f"{API}/plans/{v2['id']}/approve", json={"plan_hash": v2["plan_hash"]}, headers=admin)
    applied = c.post(f"{API}/plans/{v2['id']}/apply", headers=op)
    assert applied.status_code == 200, applied.text
    result = applied.json()
    assert result["plan"]["status"] == "applied" and result["mappings"] == 1
    assert len(result["schedules"]) == 2
    new_job = uuid.UUID(result["jobs"]["copy"])
    with Session(env.engine) as session:
        created_job = session.get(MigrationJob, new_job)
        assert created_job is not None and str(created_job.plan_id) == v2["id"]
        assert created_job.options_json["cutover_at"] == "2099-01-05T07:00:00"
        kinds = sorted(
            (s.kind.value, s.action.value)
            for s in session.scalars(select(Schedule).where(Schedule.job_id == new_job))
        )
        assert kinds == [("at", "delta"), ("cron", "delta")]
        mapping = session.scalar(
            select(UserMapping).where(UserMapping.job_id == uuid.UUID(job["id"]))
        )
        assert mapping is not None and mapping.confirmed
    (entry,) = _audit(env, "plan.applied")
    assert entry["version"] == 2 and entry["plan_hash"] == v2["plan_hash"]
    assert c.post(f"{API}/plans/{v2['id']}/apply", headers=op).json()["code"] == "PLAN_APPLIED"
    assert (
        c.put(f"{API}/plans/{v2['id']}", json={"actions": actions}, headers=op).json()["code"]
        == "PLAN_APPLIED"
    )

    listed = c.get(f"{API}/plans?status=applied", headers=env.headers(Role.VIEWER)).json()
    assert [p["id"] for p in listed["items"]] == [v2["id"]] and listed["total"] == 1
    assert c.get(f"{API}/plans/{uuid.uuid4()}", headers=op).json()["code"] == "PLAN_NOT_FOUND"


def _directory(env: Env, connector: str, users: list[tuple[str, str | None, str]]) -> None:
    with Session(env.engine) as session:
        for principal, email, name in users:
            session.add(
                DirectoryRecord(
                    tenant_id=DEFAULT_TENANT_ID,
                    connector_id=uuid.UUID(connector),
                    kind=DirectoryKind.USER,
                    principal_id=principal,
                    email=email,
                    email_key=identity_key(email) if email else None,
                    display_name=name,
                    extra_json={"department": "Sales"},
                )
            )
        session.commit()


def test_ai_unavailable_leaves_non_ai_routes_and_falls_back_to_rules(env: Env) -> None:
    c = env.client
    op = env.headers()
    job = create_job(env, op)
    status = c.get(f"{API}/ai/status", headers=op).json()
    assert status["available"] is False and status["provider"] == "ollama"
    assert status["reachable"] is False

    add_items(env, job["id"], [ItemStatus.FAILED])
    _directory(env, job["source_conn"], [("s9", "x@src.example", "X")])
    for path in ("user-mappings", "diagnosis", "schedule"):
        response = c.post(f"{API}/jobs/{job['id']}/ai/{path}", json={}, headers=op)
        assert response.status_code == 503 and response.json()["code"] == "AI_UNAVAILABLE", path
    draft = c.post(f"{API}/ai/job-draft", json={"description": "Move Drive"}, headers=op)
    assert draft.status_code == 503

    strict = c.post(f"{API}/jobs/{job['id']}/ai/plan", json={"fallback": False}, headers=op)
    assert strict.status_code == 503
    plan = c.post(
        f"{API}/jobs/{job['id']}/ai/plan",
        json={"tz": "Europe/Berlin", "start_at": "2027-03-26T22:00:00"},
        headers=op,
    )
    assert plan.status_code == 201, plan.text
    body = plan.json()
    assert body["origin"] == "manual" and body["summary"]["planner"] == "rules"
    assert body["summary"]["cutover_at"] == "2027-03-29T07:00:00"
    assert [a["type"] for a in body["actions"]].count("schedule") == 4
    assert c.get(f"{API}/jobs", headers=op).status_code == 200  # non-AI routes unaffected
    bad_tz = c.post(f"{API}/jobs/{job['id']}/ai/plan", json={"tz": "Mars/Base"}, headers=op)
    assert bad_tz.status_code == 422


def test_external_provider_needs_a_key_and_a_confirmation_of_the_allowlist(env: Env) -> None:
    c = env.client
    admin = env.headers(Role.ADMIN)
    url = f"{API}/ai/providers"
    providers = c.get(url, headers=admin).json()
    fields = providers["allowlist_fields"]
    assert [p["provider"] for p in providers["providers"]] == ["openai", "anthropic", "ollama"]
    assert next(p for p in providers["providers"] if p["selected"])["provider"] == "ollama"

    no_key = c.put(url, json={"provider": "openai", "enabled": True}, headers=admin)
    assert no_key.status_code == 422 and no_key.json()["code"] == "API_KEY_REQUIRED"
    unconfirmed = c.put(
        url, json={"provider": "openai", "enabled": True, "api_key": KEY}, headers=admin
    )
    assert unconfirmed.status_code == 409
    assert unconfirmed.json()["code"] == "CONFIRMATION_REQUIRED"
    assert unconfirmed.json()["details"] == {"provider": "openai", "fields": fields}
    partial = c.put(
        url,
        json={"provider": "openai", "enabled": True, "api_key": KEY, "confirm_fields": fields[1:]},
        headers=admin,
    )
    assert partial.status_code == 409

    enabled = c.put(
        url,
        json={
            "provider": "openai",
            "enabled": True,
            "api_key": KEY,
            "confirm_fields": fields,
            "region": "eu",
        },
        headers=admin,
    )
    assert enabled.status_code == 200, enabled.text
    openai = enabled.json()["providers"][0]
    assert openai["selected"] and openai["has_api_key"] and openai["confirmed_fields"] == fields
    assert KEY not in enabled.text
    assert all(KEY not in json.dumps(e) for e in _audit(env, "ai.provider_updated"))

    env.llm.replies.append({"proposals": []})
    job = create_job(env, env.headers())
    _directory(env, job["source_conn"], [("s1", "ann@src.example", "Ann")])
    response = c.post(f"{API}/jobs/{job['id']}/ai/user-mappings", json={}, headers=admin)
    assert response.status_code == 200, response.text
    assert response.json()["provider"] == "openai"
    assert env.llm.configs[-1].api_key == KEY  # the sealed key reached the client
    assert _audit(env, "ai.request")[-1]["provider"] == "openai"

    # A new allowlist field voids the confirmation: requests fall back to Ollama.
    put = c.put(f"{API}/ai/allowlist", json={"fields": [*fields, "extra.field"]}, headers=admin)
    assert put.status_code == 200 and put.json()["version"] == 1
    after = c.get(url, headers=admin).json()["providers"]
    assert after[0]["confirmation_current"] is False and after[2]["selected"] is True

    disabled = c.put(url, json={"provider": "openai", "enabled": False}, headers=admin).json()
    assert disabled["providers"][0]["confirmed_fields"] == []
    ollama = c.put(url, json={"provider": "ollama", "enabled": False}, headers=admin).json()
    assert not any(p["selected"] for p in ollama["providers"])
    assert c.get(f"{API}/ai/status", headers=admin).json()["available"] is False


def test_allowlist_versions_and_content_refusal(env: Env) -> None:
    c = env.client
    admin = env.headers(Role.ADMIN)
    current = c.get(f"{API}/ai/allowlist", headers=admin).json()
    assert current["version"] == 0 and "body" in current["denylist"]
    refused = c.put(f"{API}/ai/allowlist", json={"fields": ["mail.body"]}, headers=admin)
    assert refused.status_code == 422 and refused.json()["code"] == "ALLOWLIST_INVALID"
    saved = c.put(
        f"{API}/ai/allowlist", json={"fields": ["groups.error_code"], "max_len": 64}, headers=admin
    ).json()
    assert saved == {**saved, "version": 1, "fields": ["groups.error_code"], "max_len": 64}
    assert c.get(f"{API}/ai/allowlist", headers=env.headers()).status_code == 403


def test_ai_features_return_validated_proposals(env: Env) -> None:
    c = env.client
    op = env.headers()
    job = create_job(env, op)
    jid = job["id"]
    env.llm.reachable = True
    assert c.get(f"{API}/ai/status", headers=op).json()["available"] is True

    _directory(env, job["source_conn"], [("s1", "Ann@src.example", "Ann"), ("s2", "bob@x", "Bob")])
    _directory(env, job["dest_conn"], [("d1", "ann@src.example", "Ann"), ("d2", "rob@y", "Bob")])
    env.llm.replies.append(
        {
            "proposals": [
                {"source_id": "s2", "dest_id": "d2", "confidence": 0.8},
                {"source_id": "s1", "dest_id": "d2", "confidence": 0.1},  # matched: dropped
            ]
        }
    )
    mappings = c.post(f"{API}/jobs/{jid}/ai/user-mappings", json={}, headers=op).json()
    assert mappings["exact_matches"] == 1 and mappings["unmatched"] == 1
    assert mappings["proposals"] == [
        {"source_id": "s2", "source_email": "bob@x", "dest_id": "d2", "dest_email": "rob@y",
         "confidence": 0.8}
    ]  # fmt: skip
    assert [u["id"] for u in env.llm.calls[-1][1]["source_users"]] == ["s2"]

    add_items(env, jid, [ItemStatus.FAILED, ItemStatus.FAILED, ItemStatus.DONE])
    env.llm.replies.append(
        {"groups": [{"group_id": "g1", "diagnosis": "Path too long.", "action": "rename"}]}
    )
    diagnosis = c.post(f"{API}/jobs/{jid}/ai/diagnosis", json={}, headers=op).json()
    assert diagnosis["failed_items"] == 2
    (group,) = diagnosis["groups"]
    assert (group["error_code"], group["pattern"], group["count"]) == ("PATH_TOO_LONG", "*.txt", 2)
    assert group["action"] == "rename"

    with Session(env.engine) as session:
        session.add(
            ConcurrencyEvent(
                tenant_id=DEFAULT_TENANT_ID,
                ts=utcnow(),
                job_id=uuid.UUID(jid),
                connector_account="a",
                old=8,
                new=4,
                trigger="rate_limit",
            )
        )
        session.commit()
    env.llm.replies.append(
        {"windows": [{"start": "20:00", "end": "06:00"}], "concurrency_min": 2,
         "concurrency_max": 6, "rationale": "Throttled at noon."}
    )  # fmt: skip
    schedule = c.post(f"{API}/jobs/{jid}/ai/schedule", json={"tz": "UTC"}, headers=op).json()
    assert schedule["windows"] == [{"start": "20:00", "end": "06:00", "days": "*"}]
    assert sum(e["count"] for e in env.llm.calls[-1][1]["rate_limit_events"]) == 1

    env.llm.replies.append(
        {"kind": "storage", "source_conn": job["source_conn"], "dest_conn": job["dest_conn"],
         "schedule": {"kind": "cron", "expr": "0 22 * * *"}}
    )  # fmt: skip
    draft = c.post(f"{API}/ai/job-draft", json={"description": "Copy Drive nightly"}, headers=op)
    assert draft.status_code == 200, draft.text
    assert draft.json()["draft"]["source_conn"] == job["source_conn"]
    assert env.llm.calls[-1][1]["description"] == "Copy Drive nightly"
    env.llm.replies.append({"mappings": {"quantity": "integer"}})
    advice = c.post(
        f"{API}/ai/schema-mapping",
        json={
            "target_engine": "postgresql",
            "columns": [{"name": "quantity", "native_type": "int"}],
        },
        headers=op,
    )
    assert advice.status_code == 200, advice.text
    assert env.llm.calls[-1][1]["columns"][0]["name"] == "quantity"

    with Session(env.engine) as session:
        for item in session.scalars(
            select(MigrationItem).where(MigrationItem.job_id == uuid.UUID(jid))
        ):
            item.owner_source_user = "ann@src.example"
        session.commit()
    env.llm.replies.append({"batches": [{"name": "Sales", "owners": ["ann@src.example", "ghost"]}]})
    plan = c.post(f"{API}/jobs/{jid}/ai/plan", json={"name": "AI plan"}, headers=op)
    assert plan.status_code == 201, plan.text
    body = plan.json()
    assert body["origin"] == "ai" and body["summary"]["planner"] == "ai"
    assert body["summary"]["batches"][0]["owners"] == ["ann@src.example"]
    assert body["ai_proposed_actions"] == len(body["actions"])

    # Schema-invalid output is discarded: 422, no plan stored (Req 20.7).
    with Session(env.engine) as session:
        before = len(session.scalars(select(MigrationPlan.id)).all())
    env.llm.replies.append({"batches": "all of them"})
    invalid = c.post(f"{API}/jobs/{jid}/ai/plan", json={}, headers=op)
    assert invalid.status_code == 422 and invalid.json()["code"] == "AI_OUTPUT_INVALID"
    assert invalid.json()["details"]["errors"][0]["path"] == "/batches"
    with Session(env.engine) as session:
        assert len(session.scalars(select(MigrationPlan.id)).all()) == before
    assert _audit(env, "ai.output_rejected")[-1]["task"] == "propose_plan"
    requests = _audit(env, "ai.request")
    assert len(requests) == 7 and all(r["provider"] == "ollama" for r in requests)
