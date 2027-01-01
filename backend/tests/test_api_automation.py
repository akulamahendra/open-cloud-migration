"""Phase 10 automation routes: Migration_Wizard, Runbooks and GitOps, self-healing, and the
Chat_Assistant (tasks 32.2, 33.1, 33.5, 34.1, 35.1, Req 21-24).

The LLM_Provider is the harness's :class:`FakeLLM` and the Git transport a fake, so nothing
leaves the process.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.api.runbooks import get_git_client
from ocm.db import DEFAULT_TENANT_ID, AuditEntry
from ocm.db.automation import Remediation, RemediationStatus
from ocm.db.mapping import DirectoryKind, DirectoryRecord
from ocm.db.models import ItemStatus, JobStatus, MigrationItem, MigrationJob, Role
from ocm.db.plans import MigrationPlan
from ocm.runbooks.builtin import load_builtin
from ocm.runbooks.format import json_schema
from ocm.wizard.service import MAX_SCREENS, SCREENS
from tests.api_harness import API, Env, add_items, build_env, create_connector, create_job

SHA1 = "1" * 40
SHA2 = "2" * 40


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    with build_env(tmp_path) as built:
        yield built


def _audit(env: Env, action: str) -> list[AuditEntry]:
    with Session(env.engine) as session:
        return list(
            session.scalars(
                select(AuditEntry).where(AuditEntry.action == action).order_by(AuditEntry.id)
            )
        )


def _directory(
    env: Env, connector_id: str, users: list[tuple[str, str | None, str | None]]
) -> None:
    with Session(env.engine) as session:
        for principal_id, email, name in users:
            session.add(
                DirectoryRecord(
                    tenant_id=DEFAULT_TENANT_ID,
                    connector_id=uuid.UUID(connector_id),
                    kind=DirectoryKind.USER,
                    principal_id=principal_id,
                    email=email,
                    email_key=email.lower() if email else None,
                    display_name=name,
                )
            )
        session.commit()


def _disable_llm(env: Env, admin: dict[str, str]) -> None:
    response = env.client.put(
        f"{API}/ai/providers", json={"provider": "ollama", "enabled": False}, headers=admin
    )
    assert response.status_code == 200, response.text


# ----- Migration_Wizard (Req 21) ----------------------------------------------------------


def test_wizard_without_llm_builds_an_approvable_plan(env: Env) -> None:
    """Task 32.2: with no LLM_Provider the wizard matches by rules and plans by the
    RuleBasedPlanner, and the default plan reaches approval within six screens."""
    c = env.client
    op, admin = env.headers(), env.headers(Role.ADMIN)
    _disable_llm(env, admin)
    job = create_job(env, op)
    _directory(
        env,
        job["source_conn"],
        [("s1", "ann@src.example", "Ann Lee"), ("s2", "bob.k@old.example", "Bob Kumar")],
    )
    _directory(
        env,
        job["dest_conn"],
        [("d1", "ann@src.example", "Ann Lee"), ("d2", "bkumar@new.example", "Bob Kumar")],
    )
    add_items(env, job["id"], [ItemStatus.PENDING] * 3, owner_source_user="ann@src.example")

    before = len(env.llm.calls)
    proposed = c.post(f"{API}/jobs/{job['id']}/wizard/mappings", headers=op)
    assert proposed.status_code == 200, proposed.text
    body = proposed.json()
    assert body["provider"] is None and body["exact_matches"] == 1
    by_method = {p["method"]: p for p in body["proposals"]}
    assert by_method["email"]["dest_identity"] == "ann@src.example"
    assert by_method["rules"]["source_identity"] == "bob.k@old.example"
    assert by_method["rules"]["dest_identity"] == "bkumar@new.example"
    assert 0.8 <= by_method["rules"]["confidence"] <= 1
    assert len(env.llm.calls) == before  # no provider was asked

    # The Administrator edits a proposal before building the plan (Req 21.6).
    mappings = [
        {**by_method["email"], "method": "email"},
        {"source_identity": "bob.k@old.example", "dest_identity": "bob@new.example"},
    ]
    for m in mappings:
        m.pop("confidence", None)
    created = c.post(
        f"{API}/jobs/{job['id']}/wizard/plan",
        json={"mappings": mappings, "tz": "Europe/Berlin", "overwrite_objects": ["t1"]},
        headers=op,
    )
    assert created.status_code == 201, created.text
    plan = created.json()
    assert plan["origin"] == "wizard" and plan["status"] == "pending_approval"
    assert plan["summary"]["planner"] == "rules"
    assert plan["summary"]["wizard"]["screens"] == list(SCREENS)
    assert len(SCREENS) <= MAX_SCREENS
    types = [a["type"] for a in plan["actions"]]
    assert types.count("create_batch") >= 1 and types.count("map_user") == 2
    assert types.count("schedule") == 4 and types.count("cutover") == 1
    assert plan["destructive_actions"] == 1 and plan["ai_proposed_actions"] == 0
    assert plan["estimate"]["duration_s"] > 0 and plan["estimate"]["total_items"] == 3
    mapped = {
        a["source_identity"]: a["dest_identity"] for a in plan["actions"] if a["type"] == "map_user"
    }
    assert mapped["bob.k@old.example"] == "bob@new.example"

    # Approve screen: one approval of the hash shown, then apply (Req 21.7).
    url = f"{API}/plans/{plan['id']}"
    assert (
        c.post(f"{url}/approve", json={"plan_hash": plan["plan_hash"]}, headers=admin).status_code
        == 200
    )
    applied = c.post(f"{url}/apply", headers=op)
    assert applied.status_code == 200, applied.text
    assert applied.json()["mappings"] == 2 and len(applied.json()["schedules"]) == 5
    assert _audit(env, "plan.applied")[-1].details_json["plan_hash"] == plan["plan_hash"]


def test_wizard_uses_ai_proposals_when_a_provider_answers(env: Env) -> None:
    c = env.client
    op = env.headers()
    job = create_job(env, op)
    _directory(env, job["source_conn"], [("s1", "x@old.example", "Xi")])
    _directory(env, job["dest_conn"], [("d1", "xi@new.example", "Xi Wang")])
    env.llm.replies.append({"proposals": [{"source_id": "s1", "dest_id": "d1", "confidence": 0.7}]})
    body = c.post(f"{API}/jobs/{job['id']}/wizard/mappings", headers=op).json()
    assert body["provider"] == "ollama"
    assert body["proposals"] == [
        {
            "source_identity": "x@old.example",
            "dest_identity": "xi@new.example",
            "method": "ai",
            "confidence": 0.7,
        }
    ]
    # Edited Batches are kept (partitioned against the scope); AI mappings are flagged.
    add_items(env, job["id"], [ItemStatus.PENDING], owner_source_user="x@old.example")
    plan = c.post(
        f"{API}/jobs/{job['id']}/wizard/plan",
        json={
            "batches": [{"name": "Pilot", "owners": ["x@old.example", "ghost"]}],
            "mappings": [
                {"source_identity": "x@old.example", "dest_identity": "xi@new.example",
                 "method": "ai"}
            ],
        },
        headers=op,
    ).json()  # fmt: skip
    batches = [a for a in plan["actions"] if a["type"] == "create_batch"]
    assert [(b["name"], b["owners"]) for b in batches] == [("Pilot", ["x@old.example"])]
    assert plan["ai_proposed_actions"] == 1 and plan["summary"]["planner"] == "manual"


# ----- plans: retry_items dispatches (task 31 gap) ----------------------------------------


def test_plan_retry_items_resets_and_dispatches_the_items(env: Env) -> None:
    c = env.client
    op, admin = env.headers(), env.headers(Role.ADMIN)
    job = create_job(env, op)
    failed, done = add_items(env, job["id"], [ItemStatus.FAILED, ItemStatus.DONE])
    with Session(env.engine) as session:
        row = session.get(MigrationJob, uuid.UUID(job["id"]))
        assert row is not None
        row.status = JobStatus.COMPLETED
        session.commit()
    plan = c.post(
        f"{API}/plans",
        json={
            "name": "retry",
            "actions": [
                {"type": "retry_items", "job": job["id"], "item_ids": [str(failed), str(done)]}
            ],
        },
        headers=op,
    ).json()
    c.post(
        f"{API}/plans/{plan['id']}/approve", json={"plan_hash": plan["plan_hash"]}, headers=admin
    )
    result = c.post(f"{API}/plans/{plan['id']}/apply", headers=op).json()
    assert result["retried_items"] == 1
    assert env.dispatcher.dispatched == [uuid.UUID(job["id"])]
    with Session(env.engine) as session:
        refreshed = session.get(MigrationJob, uuid.UUID(job["id"]))
        item = session.get(MigrationItem, failed)
        assert refreshed is not None and refreshed.status is JobStatus.RUNNING
        assert item is not None and item.status is ItemStatus.PENDING


# ----- Runbooks (Req 22.3-22.6, 22.8) -----------------------------------------------------


def _runbook(src: str, dst: str, **spec: Any) -> str:
    doc = {
        "apiVersion": "ocm/v1",
        "kind": "Runbook",
        "metadata": {"name": "wave-1", "version": 1},
        "spec": {
            "source": {"connectorRef": src, "scope": {"users": "all"}},
            "destination": {"connectorRef": dst},
            "schedule": {"tz": "UTC", "initial": "2099-03-01T22:00", "deltas": "0 22 * * *",
                         "cutover": "2099-03-08T22:00"},
            **spec,
        },
    }  # fmt: skip
    return yaml.safe_dump(doc, sort_keys=False)


def test_runbook_import_diff_and_export(env: Env) -> None:
    c = env.client
    op = env.headers()
    viewer = env.headers(Role.VIEWER)
    create_connector(env, op, "gws-prod")
    create_connector(env, op, "m365-prod")

    assert c.get(f"{API}/runbooks/schema", headers=viewer).json() == json_schema()
    builtin = c.get(f"{API}/runbooks/builtin", headers=viewer).json()
    assert {b["name"] for b in builtin} == {b.name for b in load_builtin()}
    assert len(builtin) >= 5

    bad_text = _runbook("gws-prod", "nope", batches={"targetSizeGB": -1}, options={"token": "x"})
    bad = c.post(f"{API}/runbooks/validate", json={"yaml": bad_text}, headers=op).json()
    assert bad["valid"] is False
    paths = {e["path"] for e in bad["errors"]}
    assert {"/spec/batches/targetSizeGB", "/spec/options/token"} <= paths
    assert all(e["line"] for e in bad["errors"])
    unknown = c.post(
        f"{API}/runbooks/validate", json={"yaml": _runbook("gws-prod", "nope")}, headers=op
    ).json()
    assert [e["path"] for e in unknown["errors"]] == ["/spec/destination/connectorRef"]
    refused = c.post(f"{API}/runbooks", json={"yaml": bad_text}, headers=op)
    assert refused.status_code == 422 and refused.json()["code"] == "RUNBOOK_INVALID"

    text = _runbook("gws-prod", "m365-prod", options={"selfHealing": True, "versions": True})
    ok = c.post(f"{API}/runbooks/validate", json={"yaml": text}, headers=op).json()
    assert ok["valid"] is True and ok["name"] == "wave-1"
    first_diff = c.post(f"{API}/runbooks/diff", json={"yaml": text}, headers=op).json()
    assert first_diff["from_version"] is None
    assert {o["op"] for o in first_diff["operations"]} == {"add"}

    imported = c.post(f"{API}/runbooks", json={"yaml": text}, headers=op)
    assert imported.status_code == 201, imported.text
    body = imported.json()
    assert body["runbook"]["version"] == 1 and body["runbook"]["source"] == "api"
    plan = body["plan"]
    assert plan["origin"] == "runbook" and plan["status"] == "pending_approval"
    job_action = plan["actions"][0]
    assert job_action["type"] == "create_job" and job_action["self_healing"] is True
    detail = c.get(f"{API}/runbooks/{body['runbook']['id']}", headers=viewer).json()
    assert "connectorRef: gws-prod" in detail["yaml"]

    # Diff against the stored version: only the changed value (Req 22.6).
    changed = text.replace("0 22 * * *", "30 23 * * *")
    ops = c.post(f"{API}/runbooks/diff", json={"yaml": changed}, headers=op).json()
    assert ops["from_version"] == 1
    assert ops["operations"] == [
        {"op": "change", "path": "/spec/schedule/deltas", "value": "30 23 * * *",
         "before": "0 22 * * *"}
    ]  # fmt: skip
    same = c.post(f"{API}/runbooks/diff", json={"yaml": text}, headers=op).json()
    assert same["operations"] == []
    second = c.post(f"{API}/runbooks", json={"yaml": changed}, headers=op).json()
    assert second["runbook"]["version"] == 2
    listed = c.get(f"{API}/runbooks", headers=viewer).json()
    assert listed["total"] == 2

    # Export: connectors by name, nothing secret (Req 22.3, 22.5).
    exported = c.get(f"{API}/plans/{plan['id']}/runbook", headers=viewer)
    assert exported.status_code == 200, exported.text
    out = exported.json()
    assert out["name"] == "wave-1"
    reimported = c.post(f"{API}/runbooks/validate", json={"yaml": out["yaml"]}, headers=op).json()
    assert reimported["valid"] is True
    with Session(env.engine) as session:
        row = session.get(MigrationPlan, uuid.UUID(plan["id"]))
        assert row is not None and str(row.runbook_id) == body["runbook"]["id"]


# ----- GitOps (Req 22.7) ------------------------------------------------------------------


class FakeGit:
    def __init__(self) -> None:
        self.commit = SHA1
        self.tree: dict[str, str] = {}
        self.keys: list[str | None] = []

    def head(self, url: str, branch: str, deploy_key: str | None) -> str:
        self.keys.append(deploy_key)
        return self.commit

    def files(
        self, url: str, branch: str, commit: str, directory: str, deploy_key: str | None
    ) -> dict[str, str]:
        return {p: t for p, t in self.tree.items() if p.startswith(directory)}


def test_gitops_poll_creates_a_pending_plan_per_changed_runbook(env: Env) -> None:
    c = env.client
    admin = env.headers(Role.ADMIN)
    create_connector(env, admin, "gws-prod")
    create_connector(env, admin, "m365-prod")
    git = FakeGit()
    env.app.dependency_overrides[get_git_client] = lambda: git
    assert c.get(f"{API}/runbooks/gitops", headers=admin).json()["configured"] is False
    assert c.post(f"{API}/runbooks/gitops/poll", headers=admin).status_code == 404
    bad = c.put(f"{API}/runbooks/gitops", json={"url": "-u evil"}, headers=admin)
    assert bad.status_code == 422
    file_url = c.put(f"{API}/runbooks/gitops", json={"url": "file:///srv/repo"}, headers=admin)
    assert file_url.status_code == 422  # file:// is off by default

    saved = c.put(
        f"{API}/runbooks/gitops",
        json={
            "url": "git@git.example.com:ops/runbooks.git",
            "branch": "main",
            "path": "runbooks",
            "deploy_key": "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n",
        },
        headers=admin,
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["has_deploy_key"] is True and "deploy_key" not in saved.json()

    git.tree = {
        "runbooks/wave-1.yaml": _runbook("gws-prod", "m365-prod"),
        "runbooks/broken.yaml": "apiVersion: ocm/v1\nkind: Runbook\n",
        "other/ignored.yaml": "x: 1\n",
    }
    first = c.post(f"{API}/runbooks/gitops/poll", headers=admin).json()
    assert first["commit"] == SHA1 and first["changed"] is True
    assert [i["name"] for i in first["imported"]] == ["wave-1"]
    assert [i["file"] for i in first["invalid"]] == ["runbooks/broken.yaml"]
    assert git.keys[-1] == "-----BEGIN OPENSSH PRIVATE KEY-----\nabc\n"
    plan = c.get(f"{API}/plans/{first['imported'][0]['plan_id']}", headers=admin).json()
    assert plan["origin"] == "gitops" and plan["status"] == "pending_approval"
    assert plan["git_commit"] == SHA1 and plan["approved"] is False

    again = c.post(f"{API}/runbooks/gitops/poll", headers=admin).json()
    assert again["changed"] is False and again["imported"] == []

    git.commit = SHA2
    git.tree["runbooks/wave-1.yaml"] = git.tree["runbooks/wave-1.yaml"].replace(
        "0 22 * * *", "0 23 * * *"
    )
    del git.tree["runbooks/broken.yaml"]
    third = c.post(f"{API}/runbooks/gitops/poll", headers=admin).json()
    assert [i["version"] for i in third["imported"]] == [2]
    status = c.get(f"{API}/runbooks/gitops", headers=admin).json()
    assert status["last_commit"] == SHA2 and status["last_error"] is None
    invalid = _audit(env, "gitops.runbook_invalid")
    assert len(invalid) == 1 and invalid[0].details_json["file"] == "runbooks/broken.yaml"


# ----- self-healing (Req 23) --------------------------------------------------------------


def test_remediation_allowlist_versions_and_refuses_unsafe_actions(env: Env) -> None:
    c = env.client
    admin = env.headers(Role.ADMIN)
    url = f"{API}/self-healing/allowlist"
    assert c.get(url, headers=env.headers()).status_code == 403
    default = c.get(url, headers=admin).json()
    assert default["version"] == 0
    assert {e["action"] for e in default["entries"]} == {
        "rename_invalid_chars",
        "shorten_path",
        "requeue_with_backoff",
        "refresh_token",
        "retry_transient",
    }
    assert default["forbidden_effects"] == ["delete", "permission_change"]
    unsafe = c.put(
        url,
        json={"entries": [{"error_class": "conflict", "action": "retry_transient",
                           "effects": ["requeue", "delete"]}]},
        headers=admin,
    )  # fmt: skip
    assert unsafe.status_code == 422 and unsafe.json()["code"] == "ALLOWLIST_INVALID"
    saved = c.put(
        url,
        json={"entries": [{"error_class": "throttled", "action": "requeue_with_backoff"}]},
        headers=admin,
    ).json()
    assert saved["version"] == 1 and len(saved["entries"]) == 1
    again = c.put(url, json={"entries": default["entries"]}, headers=admin).json()
    assert again["version"] == 2
    versions = [e.details_json["version"] for e in _audit(env, "self_healing.allowlist_updated")]
    assert versions == [1, 2]


def test_held_remediation_runs_only_after_confirmation(env: Env) -> None:
    c = env.client
    op, admin = env.headers(), env.headers(Role.ADMIN)
    job = create_job(env, op)
    (item_id,) = add_items(env, job["id"], [ItemStatus.FAILED], error_codes=["WEIRD"])
    with Session(env.engine) as session:
        row = Remediation(
            tenant_id=DEFAULT_TENANT_ID,
            job_id=uuid.UUID(job["id"]),
            item_id=item_id,
            error_code="WEIRD",
            error_class="unclassified",
            classified_by="none",
            action="retry_transient",
            allowlist_version=0,
            status=RemediationStatus.HELD,
            attempts=0,
        )
        session.add(row)
        session.commit()
        remediation_id = row.id
    listed = c.get(f"{API}/jobs/{job['id']}/remediations?status=held", headers=op).json()
    assert [r["id"] for r in listed["items"]] == [str(remediation_id)]
    confirm = f"{API}/jobs/{job['id']}/remediations/{remediation_id}/confirm"
    assert c.post(confirm, json={"approve": True}, headers=op).status_code == 403
    done = c.post(confirm, json={"approve": True}, headers=admin)
    assert done.status_code == 200, done.text
    assert done.json()["status"] == "executed" and done.json()["decided_by"]
    assert env.dispatcher.dispatched == [uuid.UUID(job["id"])]
    with Session(env.engine) as session:
        item = session.get(MigrationItem, item_id)
        assert item is not None and item.status is ItemStatus.PENDING
    again = c.post(confirm, json={"approve": False}, headers=admin)
    assert again.status_code == 409 and again.json()["code"] == "REMEDIATION_NOT_HELD"
    entry = _audit(env, "remediation.confirmed")[-1].details_json
    assert entry["action"] == "retry_transient" and entry["item_id"] == str(item_id)


# ----- Chat_Assistant (Req 24) ------------------------------------------------------------


def test_chat_assistant_runs_actions_with_the_callers_role(env: Env) -> None:
    c = env.client
    op = env.headers()
    job = create_job(env, op)
    url = f"{API}/assistant/chat"

    actions = c.get(f"{API}/assistant/actions", headers=env.headers(Role.VIEWER)).json()
    allowed = {a["name"]: a["allowed"] for a in actions}
    assert allowed["list_jobs"] is True and allowed["pause_job"] is False

    env.llm.replies.append({"action": "list_jobs", "params": {"limit": 5}})
    listed = c.post(url, json={"message": "which jobs exist?"}, headers=op).json()
    assert listed["status"] == "executed" and listed["http_status"] == 200
    assert listed["result"]["total"] == 1
    sent = env.llm.calls[-1][1]
    assert sent["message"] == "which jobs exist?" and {a["name"] for a in sent["actions"]} >= {
        "list_jobs",
        "cancel_job",
    }
    assert env.caller is not None and env.caller.calls[-1][1] == f"{API}/jobs"

    # Cancel needs a confirmation: nothing runs until the action is sent back (Req 24.3).
    env.llm.replies.append({"action": "cancel_job", "params": {"job_id": job["id"]}})
    held = c.post(url, json={"message": "cancel it"}, headers=op).json()
    assert held["status"] == "confirmation_required" and held["params"] == {"job_id": job["id"]}
    with Session(env.engine) as session:
        row = session.get(MigrationJob, uuid.UUID(job["id"]))
        assert row is not None and row.status is JobStatus.PENDING
    confirmed = c.post(
        url, json={"confirm": {"action": "cancel_job", "params": {"job_id": job["id"]}}}, headers=op
    ).json()
    assert confirmed["status"] == "executed", confirmed
    with Session(env.engine) as session:
        row = session.get(MigrationJob, uuid.UUID(job["id"]))
        assert row is not None and row.status is JobStatus.CANCELLED

    # Unknown actions and missing permissions are declined with the reason (Req 24.4).
    env.llm.replies.append({"action": "delete_everything", "params": {}})
    unknown = c.post(url, json={"message": "delete everything"}, headers=op).json()
    assert unknown["status"] == "declined" and unknown["reason"] == "unknown_action"
    env.llm.replies.append({"action": None, "reply": "I cannot do that."})
    none = c.post(url, json={"message": "make coffee"}, headers=op).json()
    assert none["reason"] == "no_matching_action" and none["message"] == "I cannot do that."

    outcomes = [e.details_json["outcome"] for e in _audit(env, "assistant.action")]
    assert outcomes == ["executed", "confirmation_required", "executed", "declined", "declined"]
    assert _audit(env, "assistant.action")[0].actor.endswith("@example.com")
    assert c.post(url, json={}, headers=op).status_code == 422
    # Without a reachable provider a message is 503; confirmations still work.
    assert c.post(url, json={"message": "hi"}, headers=op).json()["code"] == "AI_UNAVAILABLE"
