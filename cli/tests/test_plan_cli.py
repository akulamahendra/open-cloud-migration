"""`ocm plan create|validate|diff|apply` against an in-process HTTP transport (Req 22.2)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from ocm_cli.main import app
from ocm_cli.plans import diff_actions, format_diff
from tests.test_api_commands import JOB, envelope, serve

runner = CliRunner()
PLAN = uuid.UUID("77777777-6666-5555-4444-333333333333")
BASE = "https://ocm.example.com/api/v1"
HASH = "a" * 64
ACTIONS: list[dict[str, Any]] = [
    {"id": "a1", "type": "schedule", "job": str(JOB), "kind": "cron", "expr": "0 1 * * *"},
    {"id": "a2", "type": "database_overwrite", "job": str(JOB), "objects": ["t"]},
]


def plan_body(*, approved: bool = False, status: str = "pending_approval") -> dict[str, Any]:
    return {
        "id": str(PLAN),
        "version": 2,
        "name": "Wave 1",
        "status": status,
        "plan_hash": HASH,
        "approved": approved,
        "actions": ACTIONS,
        "destructive_actions": 1,
        "ai_proposed_actions": 0,
    }


@pytest.fixture
def plan_file(tmp_path: Path) -> Path:
    path = tmp_path / "wave1.json"
    path.write_text(json.dumps({"actions": ACTIONS}), encoding="utf-8")
    return path


def _ok(request: httpx.Request, path: str, method: str = "GET") -> bool:
    return request.method == method and str(request.url) == f"{BASE}/{path}"


def test_create_posts_the_file_and_names_it_after_the_file(
    monkeypatch: pytest.MonkeyPatch, plan_file: Path
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if _ok(request, "plans", "POST"):
            return httpx.Response(201, json=plan_body())
        return envelope(404, "NOT_FOUND", str(request.url))

    seen = serve(monkeypatch, handle)
    result = runner.invoke(app, ["plan", "create", str(plan_file)])
    assert result.exit_code == 0, result.output
    assert json.loads(seen[0].content) == {"name": "wave1", "actions": ACTIONS}
    assert f"Hash:     {HASH}" in result.stdout
    assert "a2: database_overwrite" in result.stdout and "[destructive]" in result.stdout


def test_validate_lists_problems_with_paths_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, plan_file: Path
) -> None:
    errors = [{"path": "/actions/0/expr", "message": "expr must be a five-field cron expression"}]

    def handle(request: httpx.Request) -> httpx.Response:
        assert _ok(request, "plans/validate", "POST")
        return httpx.Response(
            200, json={"valid": False, "plan_hash": None, "actions": [], "errors": errors}
        )

    serve(monkeypatch, handle)
    result = runner.invoke(app, ["plan", "validate", str(plan_file)])
    assert result.exit_code == 1
    assert "/actions/0/expr: expr must be a five-field cron expression" in result.stdout


def test_validate_reports_a_valid_plan(monkeypatch: pytest.MonkeyPatch, plan_file: Path) -> None:
    serve(
        monkeypatch,
        lambda r: httpx.Response(
            200, json={"valid": True, "plan_hash": HASH, "actions": ACTIONS, "errors": []}
        ),
    )
    result = runner.invoke(app, ["plan", "validate", str(plan_file)])
    assert result.exit_code == 0 and f"Valid: 2 actions, hash {HASH}" in result.stdout


def test_bad_plan_file_is_a_usage_error(tmp_path: Path) -> None:
    broken = tmp_path / "broken.json"
    broken.write_text("{not json", encoding="utf-8")
    assert runner.invoke(app, ["plan", "validate", str(broken)]).exit_code == 2
    no_actions = tmp_path / "empty.json"
    no_actions.write_text('{"name": "x"}', encoding="utf-8")
    assert runner.invoke(app, ["plan", "create", str(no_actions)]).exit_code == 2
    assert runner.invoke(app, ["plan", "create", str(tmp_path / "missing.json")]).exit_code == 2


def test_diff_uses_the_server_or_a_local_file(
    monkeypatch: pytest.MonkeyPatch, plan_file: Path
) -> None:
    server_diff = {"added": [], "removed": [ACTIONS[1]], "changed": []}
    edited = [{**ACTIONS[0], "expr": "30 1 * * *"}, {"id": "a3", "type": "cutover"}]

    def handle(request: httpx.Request) -> httpx.Response:
        if _ok(request, f"plans/{PLAN}/diff"):
            return httpx.Response(200, json=server_diff)
        if _ok(request, f"plans/{PLAN}"):
            return httpx.Response(200, json=plan_body())
        if _ok(request, "plans/validate", "POST"):
            return httpx.Response(
                200, json={"valid": True, "plan_hash": HASH, "actions": edited, "errors": []}
            )
        return envelope(404, "NOT_FOUND", str(request.url))

    serve(monkeypatch, handle)
    remote = runner.invoke(app, ["plan", "diff", str(PLAN)])
    assert remote.exit_code == 0 and remote.stdout.strip() == "- a2: database_overwrite"
    local = runner.invoke(app, ["plan", "diff", str(PLAN), "--file", str(plan_file)])
    assert local.exit_code == 0, local.output
    assert local.stdout.splitlines() == ["+ a3: cutover", "- a2: database_overwrite", "~ a1: expr"]
    both = runner.invoke(
        app, ["plan", "diff", str(PLAN), "--file", str(plan_file), "--against", str(PLAN)]
    )
    assert both.exit_code == 2


def test_apply_confirms_approves_the_shown_hash_and_applies(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if _ok(request, f"plans/{PLAN}"):
            return httpx.Response(200, json=plan_body())
        if _ok(request, f"plans/{PLAN}/approve", "POST"):
            assert json.loads(request.content) == {"plan_hash": HASH}
            return httpx.Response(200, json=plan_body(approved=True, status="approved"))
        if _ok(request, f"plans/{PLAN}/apply", "POST"):
            return httpx.Response(
                200,
                json={
                    "plan": plan_body(approved=True, status="applied"),
                    "jobs": {"copy": str(JOB)},
                    "batches": [],
                    "schedules": [str(uuid.uuid4())],
                    "mappings": 0,
                    "retried_items": 0,
                },
            )
        return envelope(404, "NOT_FOUND", str(request.url))

    seen = serve(monkeypatch, handle)
    declined = runner.invoke(app, ["plan", "apply", str(PLAN)], input="n\n")
    assert declined.exit_code == 0 and "Apply cancelled." in declined.stdout
    assert [r.method for r in seen] == ["GET"]

    seen.clear()
    applied = runner.invoke(app, ["plan", "apply", str(PLAN), "--approve"], input="y\n")
    assert applied.exit_code == 0, applied.output
    assert [(r.method, r.url.path.rsplit("/", 1)[-1]) for r in seen] == [
        ("GET", str(PLAN)),
        ("POST", "approve"),
        ("POST", "apply"),
    ]
    assert "1 jobs, 0 batches, 1 schedules, 0 mappings" in applied.stdout
    assert f"job copy: {JOB}" in applied.stdout
    assert runner.invoke(app, ["plan", "apply", str(PLAN), "--json"]).exit_code == 2


def test_apply_without_approval_reports_the_server_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=plan_body())
        return envelope(409, "APPROVAL_REQUIRED", "errors.plan.approval_required")

    serve(monkeypatch, handle)
    result = runner.invoke(app, ["plan", "apply", str(PLAN), "--yes", "--json"])
    assert result.exit_code == 1
    assert json.loads(result.stderr)["code"] == "APPROVAL_REQUIRED"


def test_local_diff_matches_the_server_rule() -> None:
    before: list[dict[str, Any]] = [{"id": "x", "type": "a", "v": 1}, {"id": "y", "type": "b"}]
    after: list[dict[str, Any]] = [{"id": "x", "type": "a", "v": 2}, {"id": "z", "type": "c"}]
    diff = diff_actions(before, after)
    assert [a["id"] for a in diff["added"]] == ["z"]
    assert [a["id"] for a in diff["removed"]] == ["y"]
    assert format_diff(diff_actions(before, before)) == "No changes."
