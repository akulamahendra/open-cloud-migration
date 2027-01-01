"""`ocm batch rollback` and `ocm job delta` against an in-process HTTP transport (Req 8, 22.2)."""

from __future__ import annotations

import json
import uuid
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from ocm_cli import batch as batch_module
from ocm_cli.main import app
from tests.test_api_commands import JOB, envelope, serve

runner = CliRunner()
BATCH = uuid.UUID("99999999-8888-7777-6666-555555555555")
BASE = f"https://ocm.example.com/api/v1/jobs/{JOB}/batches/{BATCH}/rollback"

PREVIEW: dict[str, Any] = {
    "batch_id": str(BATCH),
    "total": 3,
    "reversible": 2,
    "irreversible": 1,
    "reasons": {"NO_PRIOR_VERSION": 1},
    "items": [
        {"item_id": str(uuid.uuid4()), "source_path": "/Docs/c.txt", "reversible": False,
         "reasons": ["NO_PRIOR_VERSION"]},
        {"item_id": str(uuid.uuid4()), "source_path": "/Docs/a.txt", "reversible": True,
         "reasons": []},
    ],
}  # fmt: skip


def run(status: str, *, failed: int = 0) -> dict[str, Any]:
    return {
        "id": str(uuid.uuid4()),
        "job_id": str(JOB),
        "batch_id": str(BATCH),
        "status": status,
        "requested_by": "op@example.com",
        "requested_at": None,
        "finished_at": None,
        "reversible": 2,
        "irreversible": 1,
        "reversed": 2 if status == "completed" else 0,
        "failed": failed,
        "items": [],
    }


def handler(reports: list[dict[str, Any]]) -> Any:
    def handle(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "GET" and url == BASE:
            return httpx.Response(200, json=PREVIEW)
        if request.method == "POST" and url == BASE:
            assert json.loads(request.content) == {"confirm": True}
            return httpx.Response(202, json=run("requested"))
        if request.method == "GET" and url == f"{BASE}/report":
            return httpx.Response(200, json=reports.pop(0))
        return envelope(404, "NOT_FOUND", url)

    return handle


def test_rollback_shows_the_preview_and_asks_before_rolling_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen = serve(monkeypatch, handler([]))
    declined = runner.invoke(app, ["batch", "rollback", str(JOB), str(BATCH)], input="n\n")
    assert declined.exit_code == 0, declined.output
    assert (
        "Irreversible: 1" in declined.stdout
        and "/Docs/c.txt  (NO_PRIOR_VERSION)" in declined.stdout
    )
    assert "Rollback cancelled." in declined.stdout
    assert [r.method for r in seen] == ["GET"]

    accepted = runner.invoke(app, ["batch", "rollback", str(JOB), str(BATCH)], input="y\n")
    assert accepted.exit_code == 0, accepted.output
    assert "requested, 0 reversed, 1 irreversible, 0 failed" in accepted.stdout
    assert [r.method for r in seen] == ["GET", "GET", "POST"]


def test_rollback_yes_wait_follows_the_report(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(batch_module, "POLL_SECONDS", 0.0)
    monkeypatch.setattr("ocm_cli.batch.time.sleep", lambda _s: None)
    serve(monkeypatch, handler([run("running"), run("completed")]))
    result = runner.invoke(
        app, ["batch", "rollback", str(JOB), str(BATCH), "--yes", "--wait", "--json"]
    )
    assert result.exit_code == 0, result.output
    body = json.loads(result.stdout)
    assert body["preview"]["irreversible"] == 1 and body["rollback"]["status"] == "completed"


def test_rollback_wait_exits_1_when_a_reversal_failed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("ocm_cli.batch.time.sleep", lambda _s: None)
    serve(monkeypatch, handler([run("completed", failed=1)]))
    result = runner.invoke(app, ["batch", "rollback", str(JOB), str(BATCH), "-y", "--wait"])
    assert result.exit_code == 1
    assert "1 failed" in result.stdout


def test_rollback_json_needs_yes(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = serve(monkeypatch, handler([]))
    result = runner.invoke(app, ["batch", "rollback", str(JOB), str(BATCH), "--json"])
    assert result.exit_code == 2
    assert [r.method for r in seen] == ["GET"]


def test_rollback_conflict_is_an_api_error(monkeypatch: pytest.MonkeyPatch) -> None:
    def conflict(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json=PREVIEW)
        return envelope(409, "BATCH_ROLLED_BACK", "already rolled back")

    serve(monkeypatch, conflict)
    result = runner.invoke(app, ["batch", "rollback", str(JOB), str(BATCH), "--yes"])
    assert result.exit_code == 1
    assert "BATCH_ROLLED_BACK" in result.output


def test_job_delta_posts_the_command(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = serve(
        monkeypatch,
        lambda r: httpx.Response(202, json={"job_id": str(JOB), "status": "completed"}),
    )
    result = runner.invoke(app, ["job", "delta", str(JOB)])
    assert result.exit_code == 0, result.output
    assert "delta accepted" in result.stdout
    (request,) = seen
    assert request.method == "POST" and str(request.url).endswith(f"/jobs/{JOB}/delta")
