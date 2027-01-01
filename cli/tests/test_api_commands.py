"""`ocm job` / `ocm report` / `ocm config` against an in-process HTTP transport (Req 22.2)."""

from __future__ import annotations

import json
import stat
import sys
import uuid
from collections.abc import Callable
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from ocm_cli import common
from ocm_cli.client import ApiClient
from ocm_cli.config import Settings
from ocm_cli.main import app

runner = CliRunner()
TOKEN = "ocm_pat_" + "s3cr3t" * 8
JOB = uuid.UUID("11111111-2222-3333-4444-555555555555")
Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def isolated_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Path:
    for name in ("OCM_API_URL", "OCM_TOKEN", "OCM_CA_BUNDLE"):
        monkeypatch.delenv(name, raising=False)
    config = tmp_path / "ocm" / "config.json"
    monkeypatch.setenv("OCM_CONFIG", str(config))
    return config


def serve(monkeypatch: pytest.MonkeyPatch, handler: Handler) -> list[httpx.Request]:
    """Route API calls to ``handler`` and return the list of requests it received."""
    seen: list[httpx.Request] = []

    def record(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return handler(request)

    transport = httpx.MockTransport(record)

    def make(settings: Settings) -> ApiClient:
        return ApiClient(settings, transport=transport)

    monkeypatch.setattr(common, "make_client", make)
    monkeypatch.setenv("OCM_API_URL", "https://ocm.example.com")
    monkeypatch.setenv("OCM_TOKEN", TOKEN)
    return seen


def envelope(status: int, code: str, message: str, details: object = None) -> httpx.Response:
    body = {"code": code, "message": message, "details": details, "request_id": "req-123"}
    return httpx.Response(status, json=body)


def progress(status: str, done: int, total: int) -> str:
    data = {
        "job_id": str(JOB),
        "status": status,
        "counts": {"pending": total - done, "done": done, "failed": 0},
        "total_items": total,
        "bytes_total": 2_000_000,
        "bytes_done": 1_000_000 * done // max(total, 1),
    }
    return f"event: progress\ndata: {json.dumps(data)}\n\n"


@pytest.mark.parametrize("command", ["pause", "resume", "cancel", "run"])
def test_control_commands_post_with_bearer_token(
    monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    seen = serve(
        monkeypatch,
        lambda r: httpx.Response(
            200, json={"job_id": str(JOB), "command": command, "status": "paused"}
        ),
    )
    result = runner.invoke(app, ["job", command, str(JOB), "--json"])
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout)["command"] == command
    (request,) = seen
    assert request.method == "POST"
    assert str(request.url) == f"https://ocm.example.com/api/v1/jobs/{JOB}/{command}"
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    assert request.headers["X-Request-ID"]
    assert TOKEN not in result.output


def test_invalid_transition_prints_envelope_and_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    serve(
        monkeypatch,
        lambda r: envelope(
            409, "INVALID_JOB_TRANSITION", "errors.job.invalid_transition", {"status": "completed"}
        ),
    )
    result = runner.invoke(app, ["job", "pause", str(JOB)])
    assert result.exit_code == 1
    assert "INVALID_JOB_TRANSITION" in result.stderr
    assert "errors.job.invalid_transition" in result.stderr
    assert "req-123" in result.stderr

    as_json = runner.invoke(app, ["job", "pause", str(JOB), "--json"])
    assert as_json.exit_code == 1
    assert json.loads(as_json.stderr)["code"] == "INVALID_JOB_TRANSITION"


@pytest.mark.parametrize("status", [401, 403])
def test_auth_errors_exit_3_without_echoing_the_token(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    serve(monkeypatch, lambda r: envelope(status, "UNAUTHENTICATED", "errors.unauthenticated"))
    result = runner.invoke(app, ["report", "get", str(JOB)])
    assert result.exit_code == 3
    assert TOKEN not in result.output


def test_missing_config_exits_2() -> None:
    result = runner.invoke(app, ["job", "pause", str(JOB)])
    assert result.exit_code == 2
    assert "no API URL" in result.stderr


def test_plain_http_to_a_remote_host_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OCM_TOKEN", TOKEN)
    result = runner.invoke(app, ["--api-url", "http://ocm.example.com", "job", "pause", str(JOB)])
    assert result.exit_code == 2
    assert "https" in result.stderr


def test_invalid_job_id_is_a_usage_error() -> None:
    assert runner.invoke(app, ["job", "pause", "not-a-uuid"]).exit_code == 2


def test_connection_error_exits_1(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    serve(monkeypatch, refuse)
    result = runner.invoke(app, ["job", "cancel", str(JOB)])
    assert result.exit_code == 1
    assert "cannot connect" in result.stderr


@pytest.mark.parametrize(("final", "exit_code"), [("completed", 0), ("failed", 1)])
def test_run_wait_follows_progress_until_terminal_status(
    monkeypatch: pytest.MonkeyPatch, final: str, exit_code: int
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/run"):
            return httpx.Response(
                200, json={"job_id": str(JOB), "command": "run", "status": "enumerating"}
            )
        assert request.url.path == f"/api/v1/jobs/{JOB}/progress"
        body = progress("running", 1, 2) + ": keep-alive\n\n" + progress(final, 2, 2)
        return httpx.Response(200, text=body, headers={"Content-Type": "text/event-stream"})

    seen = serve(monkeypatch, handler)
    result = runner.invoke(app, ["job", "run", str(JOB), "--wait"])
    assert result.exit_code == exit_code, result.output
    assert "running: 1/2 items done" in result.stdout
    assert f"{final}: 2/2 items done" in result.stdout
    assert [r.url.path.rsplit("/", 1)[-1] for r in seen] == ["run", "progress"]

    as_json = runner.invoke(app, ["job", "run", str(JOB), "--wait", "--json"])
    assert as_json.exit_code == exit_code
    assert json.loads(as_json.stdout)["status"] == final


def test_report_get_human_and_json(monkeypatch: pytest.MonkeyPatch) -> None:
    report = {
        "job_id": str(JOB),
        "kind": "summary",
        "status": "completed",
        "counts": {"done": 8, "failed": 2},
        "total_items": 10,
        "bytes_total": 5_000_000,
        "bytes_done": 4_000_000,
        "errors_by_code": {"PATH_TOO_LONG": 2},
        "generated_at": "2026-01-01T00:00:00Z",
    }
    seen = serve(monkeypatch, lambda r: httpx.Response(200, json=report))
    human = runner.invoke(app, ["report", "get", str(JOB)])
    assert human.exit_code == 0, human.output
    assert "PATH_TOO_LONG" in human.stdout and "4.0 MB of 5.0 MB" in human.stdout
    assert seen[0].method == "GET" and seen[0].url.path == f"/api/v1/jobs/{JOB}/report"

    as_json = runner.invoke(app, ["report", "get", str(JOB), "--json"])
    assert json.loads(as_json.stdout) == report


def test_saved_token_is_private_never_shown_and_used(
    monkeypatch: pytest.MonkeyPatch, isolated_env: Path
) -> None:
    assert (
        runner.invoke(app, ["config", "set", "--api-url", "https://ocm.example.com/"]).exit_code
        == 0
    )
    saved = runner.invoke(app, ["config", "set-token", "--stdin"], input=TOKEN + "\n")
    assert saved.exit_code == 0, saved.output
    assert TOKEN not in saved.output
    stored = json.loads(isolated_env.read_text(encoding="utf-8"))
    assert stored == {"api_url": "https://ocm.example.com/api/v1", "token": TOKEN}
    if sys.platform != "win32":
        assert stat.S_IMODE(isolated_env.stat().st_mode) == 0o600

    shown = runner.invoke(app, ["config", "show"])
    assert shown.exit_code == 0 and TOKEN not in shown.output
    assert "set (config file)" in shown.stdout

    seen = serve(
        monkeypatch,
        lambda r: httpx.Response(
            200, json={"job_id": str(JOB), "command": "cancel", "status": "cancelled"}
        ),
    )
    monkeypatch.delenv("OCM_TOKEN")
    monkeypatch.delenv("OCM_API_URL")
    assert runner.invoke(app, ["job", "cancel", str(JOB)]).exit_code == 0
    assert seen[0].headers["Authorization"] == f"Bearer {TOKEN}"

    assert runner.invoke(app, ["config", "unset-token"]).exit_code == 0
    assert "token" not in json.loads(isolated_env.read_text(encoding="utf-8"))
