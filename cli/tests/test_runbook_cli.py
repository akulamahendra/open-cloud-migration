"""`ocm runbook ...` and YAML plan files against an in-process HTTP transport (Req 22.2-22.6)."""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from ocm_cli.main import app
from ocm_cli.plans import load_plan_file
from ocm_cli.runbook import format_operations, format_problems
from tests.test_api_commands import envelope, serve

runner = CliRunner()
BASE = "https://ocm.example.com/api/v1"
PLAN = str(uuid.UUID(int=7))
RUNBOOK = "apiVersion: ocm/v1\nkind: Runbook\nmetadata: {name: wave}\nspec: {}\n"
PLAN_BODY: dict[str, Any] = {
    "id": PLAN,
    "version": 1,
    "name": "wave",
    "status": "pending_approval",
    "plan_hash": "b" * 64,
    "approved": False,
    "actions": [{"id": "job", "type": "create_job", "ref": "job"}],
    "destructive_actions": 0,
    "ai_proposed_actions": 0,
}
OPS = [{"op": "change", "path": "/spec/schedule/deltas", "value": "0 2 * * *",
        "before": "0 1 * * *"}]  # fmt: skip


@pytest.fixture
def runbook_file(tmp_path: Path) -> Path:
    path = tmp_path / "wave.yaml"
    path.write_text(RUNBOOK, encoding="utf-8")
    return path


def _body(request: httpx.Request) -> Any:
    return json.loads(request.content) if request.content else None


def test_format_helpers() -> None:
    assert format_operations([]) == "No changes."
    assert format_operations(OPS) == "~ /spec/schedule/deltas: '0 1 * * *' -> '0 2 * * *'"
    assert format_operations([{"op": "add", "path": "/a", "value": 1}]) == "+ /a: 1"
    assert format_problems([{"path": "/metadata/name", "message": "bad", "line": 3}]) == (
        "  /metadata/name (line 3): bad"
    )


def test_validate_prints_paths_and_exits_1(
    monkeypatch: pytest.MonkeyPatch, runbook_file: Path
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{BASE}/runbooks/validate"
        assert _body(request) == {"yaml": RUNBOOK}
        return httpx.Response(
            200,
            json={"valid": False, "name": None, "actions": [],
                  "errors": [{"path": "/spec/source", "message": "Field required", "line": 4}]},
        )  # fmt: skip

    serve(monkeypatch, handle)
    result = runner.invoke(app, ["runbook", "validate", str(runbook_file)])
    assert result.exit_code == 1
    assert "/spec/source (line 4): Field required" in result.stdout


def test_apply_shows_the_diff_then_imports(
    monkeypatch: pytest.MonkeyPatch, runbook_file: Path
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == f"{BASE}/runbooks/diff":
            return httpx.Response(200, json={"name": "wave", "from_version": 1, "operations": OPS})
        if url == f"{BASE}/runbooks" and request.method == "POST":
            return httpx.Response(
                201,
                json={"runbook": {"name": "wave", "version": 2}, "plan": PLAN_BODY,
                      "operations": OPS},
            )  # fmt: skip
        return envelope(404, "NOT_FOUND", url)

    seen = serve(monkeypatch, handle)
    declined = runner.invoke(app, ["runbook", "apply", str(runbook_file)], input="n\n")
    assert declined.exit_code == 0 and "Apply cancelled." in declined.stdout
    assert [r.url.path for r in seen] == ["/api/v1/runbooks/diff"]
    applied = runner.invoke(app, ["runbook", "apply", str(runbook_file)], input="y\n")
    assert applied.exit_code == 0, applied.output
    assert "~ /spec/schedule/deltas" in applied.stdout
    assert "Stored Runbook wave version 2." in applied.stdout
    assert f"ocm plan apply {PLAN}" in applied.stdout
    assert (
        "--json needs --yes"
        in runner.invoke(app, ["runbook", "apply", str(runbook_file), "--json"]).stderr
    )


def test_apply_with_approve_approves_the_shown_hash(
    monkeypatch: pytest.MonkeyPatch, runbook_file: Path
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1/")
        if path == "runbooks/diff":
            return httpx.Response(
                200, json={"name": "wave", "from_version": None, "operations": []}
            )
        if path == "runbooks":
            return httpx.Response(
                201, json={"runbook": {"name": "wave", "version": 1}, "plan": PLAN_BODY,
                           "operations": []},
            )  # fmt: skip
        if path == f"plans/{PLAN}/approve":
            assert _body(request) == {"plan_hash": "b" * 64}
            return httpx.Response(200, json={**PLAN_BODY, "approved": True})
        if path == f"plans/{PLAN}/apply":
            return httpx.Response(200, json={"plan": {**PLAN_BODY, "status": "applied"}})
        return envelope(404, "NOT_FOUND", path)

    serve(monkeypatch, handle)
    result = runner.invoke(app, ["runbook", "apply", str(runbook_file), "--yes", "--approve"])
    assert result.exit_code == 0, result.output
    assert "applied" in result.stdout


def test_export_list_and_builtin(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/api/v1/")
        if path == f"plans/{PLAN}/runbook":
            return httpx.Response(200, json={"plan_id": PLAN, "name": "wave", "yaml": RUNBOOK})
        if path == "runbooks":
            return httpx.Response(
                200,
                json={"items": [{"name": "wave", "version": 2, "source": "api", "id": PLAN}],
                      "total": 1, "limit": 200, "offset": 0},
            )  # fmt: skip
        if path == "runbooks/builtin":
            return httpx.Response(
                200, json=[{"name": "box-to-sharepoint", "description": "Box", "yaml": RUNBOOK}]
            )
        return envelope(404, "NOT_FOUND", path)

    serve(monkeypatch, handle)
    out = tmp_path / "out.yaml"
    assert runner.invoke(app, ["runbook", "export", PLAN, "-o", str(out)]).exit_code == 0
    assert out.read_text("utf-8") == RUNBOOK
    assert runner.invoke(app, ["runbook", "export", PLAN]).stdout == RUNBOOK
    assert "wave  v2  api" in runner.invoke(app, ["runbook", "list"]).stdout
    assert "box-to-sharepoint  Box" in runner.invoke(app, ["runbook", "builtin"]).stdout
    assert runner.invoke(app, ["runbook", "builtin", "box-to-sharepoint"]).stdout == RUNBOOK
    assert runner.invoke(app, ["runbook", "builtin", "nope"]).exit_code == 2


def test_plan_files_accept_yaml_and_runbooks(tmp_path: Path) -> None:
    plan = tmp_path / "plan.yml"
    plan.write_text("actions:\n  - {type: schedule, job: j, kind: cron, expr: '0 1 * * *'}\n")
    assert load_plan_file(str(plan)) == {
        "actions": [{"type": "schedule", "job": "j", "kind": "cron", "expr": "0 1 * * *"}],
        "name": "plan",
    }
    runbook = tmp_path / "wave.yaml"
    runbook.write_text(RUNBOOK, encoding="utf-8")
    assert load_plan_file(str(runbook)) == {"runbook": RUNBOOK, "name": "wave", "actions": []}
    as_json = tmp_path / "list.json"
    as_json.write_text('[{"type": "cutover"}]')
    assert load_plan_file(str(as_json))["actions"] == [{"type": "cutover"}]


def test_plan_create_imports_a_runbook_file(
    monkeypatch: pytest.MonkeyPatch, runbook_file: Path
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == f"{BASE}/runbooks"
        assert _body(request) == {"yaml": RUNBOOK}
        return httpx.Response(201, json={"runbook": {}, "plan": PLAN_BODY, "operations": []})

    serve(monkeypatch, handle)
    result = runner.invoke(app, ["plan", "create", str(runbook_file)])
    assert result.exit_code == 0, result.output
    assert PLAN in result.stdout
    refused = runner.invoke(app, ["plan", "diff", PLAN, "--file", str(runbook_file)])
    assert refused.exit_code == 2 and "ocm runbook diff" in refused.stderr
