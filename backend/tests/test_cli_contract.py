"""End-to-end contract: the ``ocm`` CLI against the real FastAPI app (task 7.3, Req 22.2).

The app from :mod:`tests.api_harness` is served by uvicorn on a loopback port in a thread,
and the CLI talks to it over real HTTP with an API token issued by the auth service. Nothing
on the CLI side is replaced, so the request paths, the bearer token, the error envelope,
the exit codes, and the Server-Sent Events parsing are checked against the server's actual
behavior.

Needs both packages installed (``pip install -e backend[dev] -e cli``); the module is
skipped when ``ocm_cli`` is not importable.
"""

from __future__ import annotations

import json
import re
import socket
import threading
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
import uvicorn
from fastapi import FastAPI
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.api.deps import get_job_dispatcher
from ocm.auth.rbac import Role
from ocm.auth.service import issue_api_token, principal_for_user
from ocm.db import AuditEntry
from ocm.db.models import ItemStatus, JobKind, JobStatus, User
from ocm.engine.control_store import JobFlag
from tests.api_harness import (
    API,
    Env,
    RecordingDispatcher,
    add_items,
    build_env,
    create_job,
    set_status,
)

cli_main = pytest.importorskip("ocm_cli.main", reason="the ocm CLI package is not installed")
CliRunner = pytest.importorskip("typer.testing").CliRunner

REQUEST_ID = re.compile(r"[0-9a-f]{32}")


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    with build_env(tmp_path) as built:
        yield built


@contextmanager
def _serve(app: FastAPI) -> Iterator[str]:
    """Serve ``app`` with uvicorn on a free loopback port (uvicorn skips signal handlers
    outside the main thread)."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.bind(("127.0.0.1", 0))
    port = sock.getsockname()[1]
    server = uvicorn.Server(
        uvicorn.Config(app, lifespan="off", log_level="warning", access_log=False)
    )
    thread = threading.Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 15
    while not server.started:
        assert thread.is_alive() and time.monotonic() < deadline, "uvicorn did not start"
        time.sleep(0.02)
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        thread.join(timeout=15)
        sock.close()


@pytest.fixture
def base_url(env: Env, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> Iterator[str]:
    monkeypatch.delenv("OCM_CA_BUNDLE", raising=False)
    monkeypatch.delenv("OCM_TOKEN", raising=False)
    monkeypatch.setenv("OCM_CONFIG", str(tmp_path / "cli" / "config.json"))
    with _serve(env.app) as url:
        monkeypatch.setenv("OCM_API_URL", url)
        yield url


def api_token(env: Env, role: Role = Role.OPERATOR) -> tuple[str, str]:
    """Issue an API token through the auth service; returns ``(plaintext, user email)``."""
    user_id, email = env.user(role)
    with Session(env.engine) as session:
        user = session.get(User, user_id)
        assert user is not None
        issued = issue_api_token(session, principal_for_user(user, "password"), role=role)
        session.commit()
        return issued.plaintext, email


def ocm(monkeypatch: pytest.MonkeyPatch, token: str, *args: str) -> Any:
    monkeypatch.setenv("OCM_TOKEN", token)
    return CliRunner().invoke(cli_main.app, list(args))


def test_job_controls_and_report_through_the_real_api(
    env: Env, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = create_job(env, env.headers())
    job_id = job["id"]
    add_items(env, job_id, [ItemStatus.DONE, ItemStatus.FAILED, ItemStatus.DONE])
    token, email = api_token(env)

    run = ocm(monkeypatch, token, "job", "run", job_id, "--json")
    assert run.exit_code == 0, run.output
    assert json.loads(run.stdout) == {"job_id": job_id, "command": "run", "status": "enumerating"}
    assert env.dispatcher.started == [uuid.UUID(job_id)]

    set_status(env, job_id, JobStatus.RUNNING)  # the engine finished enumerating
    pause = ocm(monkeypatch, token, "job", "pause", job_id, "--json")
    assert pause.exit_code == 0, pause.output
    assert json.loads(pause.stdout)["status"] == "paused"
    assert env.store.get_flag(uuid.UUID(job_id)) is JobFlag.PAUSED

    resume = ocm(monkeypatch, token, "job", "resume", job_id)
    assert resume.exit_code == 0, resume.output
    assert resume.stdout.strip() == f"Job {job_id}: resume accepted, status running"
    assert env.dispatcher.dispatched == [uuid.UUID(job_id)]

    cancel = ocm(monkeypatch, token, "job", "cancel", job_id, "--json")
    assert cancel.exit_code == 0, cancel.output
    assert json.loads(cancel.stdout)["status"] == "cancelled"
    assert env.store.get_flag(uuid.UUID(job_id)) is JobFlag.CANCELLED

    # A command the server refuses: its envelope reaches the user with exit code 1.
    again = ocm(monkeypatch, token, "job", "pause", job_id, "--json")
    assert again.exit_code == 1
    refused = json.loads(again.stderr)
    assert refused["status"] == 409 and refused["code"] == "INVALID_JOB_TRANSITION"
    assert refused["details"] == {"job_id": job_id, "command": "pause", "status": "cancelled"}
    assert REQUEST_ID.fullmatch(refused["request_id"])  # the id the CLI sent, echoed back

    report = ocm(monkeypatch, token, "report", "get", job_id, "--json")
    assert report.exit_code == 0, report.output
    body = json.loads(report.stdout)
    expected = env.client.get(f"{API}/jobs/{job_id}/report", headers=env.headers()).json()
    assert {k: v for k, v in body.items() if k != "generated_at"} == {
        k: v for k, v in expected.items() if k != "generated_at"
    }
    assert body["status"] == "cancelled" and body["errors_by_code"] == {"PATH_TOO_LONG": 1}

    human = ocm(monkeypatch, token, "report", "get", job_id)
    assert human.exit_code == 0, human.output
    assert "PATH_TOO_LONG" in human.stdout and "40 B of 60 B done" in human.stdout
    assert token not in run.output + again.output + human.output

    with Session(env.engine) as session:
        rows = session.scalars(
            select(AuditEntry).where(AuditEntry.action.like("job.%")).order_by(AuditEntry.id)
        ).all()
    by_token = [row.action for row in rows if row.actor == email]
    assert by_token == ["job.run", "job.pause", "job.resume", "job.cancel"]


class _InstantEngine(RecordingDispatcher):
    """Finishes the job as soon as it is started, with the given final status."""

    def __init__(self, env: Env, final: JobStatus) -> None:
        super().__init__()
        self.env, self.final = env, final

    def start_job(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None:
        super().start_job(job_id, kind)
        set_status(self.env, str(job_id), self.final)


@pytest.mark.parametrize(("final", "exit_code"), [(JobStatus.COMPLETED, 0), (JobStatus.FAILED, 1)])
def test_run_wait_follows_the_real_progress_stream(
    env: Env,
    base_url: str,
    monkeypatch: pytest.MonkeyPatch,
    final: JobStatus,
    exit_code: int,
) -> None:
    env.app.dependency_overrides[get_job_dispatcher] = lambda: _InstantEngine(env, final)
    job = create_job(env, env.headers())
    add_items(env, job["id"], [ItemStatus.DONE, ItemStatus.DONE])
    token, _ = api_token(env)

    result = ocm(monkeypatch, token, "job", "run", job["id"], "--wait")
    assert result.exit_code == exit_code, result.output
    assert f"Job {job['id']}: run accepted, status enumerating" in result.stdout
    assert f"{final.value}: 2/2 items done, 0 failed, 30 B of 30 B" in result.stdout

    as_json = ocm(monkeypatch, token, "job", "run", job["id"], "--wait", "--json")
    assert as_json.exit_code == 1  # the job is no longer pending
    assert json.loads(as_json.stderr)["code"] == "INVALID_JOB_TRANSITION"


def test_auth_and_lookup_failures_map_to_exit_codes(
    env: Env, base_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    job_id = create_job(env, env.headers())["id"]

    bogus = ocm(monkeypatch, "ocm_pat_not-a-real-token", "report", "get", job_id)
    assert bogus.exit_code == 3
    assert "UNAUTHENTICATED" in bogus.stderr and "(HTTP 401)" in bogus.stderr

    viewer, _ = api_token(env, Role.VIEWER)
    refused = ocm(monkeypatch, viewer, "job", "pause", job_id, "--json")
    assert refused.exit_code == 3
    assert json.loads(refused.stderr)["code"] == "FORBIDDEN"
    assert ocm(monkeypatch, viewer, "report", "get", job_id).exit_code == 0

    operator, _ = api_token(env)
    missing = ocm(monkeypatch, operator, "job", "cancel", str(uuid.uuid4()), "--json")
    assert missing.exit_code == 1
    assert json.loads(missing.stderr)["code"] == "JOB_NOT_FOUND"


def test_plan_commands_through_the_real_api(
    env: Env, base_url: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    job = create_job(env, env.headers())
    plan_file = tmp_path / "wave.json"
    actions = [
        {
            "type": "schedule",
            "job": job["id"],
            "kind": "cron",
            "action": "delta",
            "expr": "0 1 * * *",
        }
    ]
    plan_file.write_text(json.dumps({"name": "Wave", "actions": actions}), encoding="utf-8")
    bad_file = tmp_path / "bad.json"
    bad_file.write_text(json.dumps([{**actions[0], "expr": "nope"}]), encoding="utf-8")
    operator, _ = api_token(env)
    admin, email = api_token(env, Role.ADMIN)

    invalid = ocm(monkeypatch, operator, "plan", "validate", str(bad_file))
    assert invalid.exit_code == 1 and "/actions/0/expr:" in invalid.stdout
    valid = ocm(monkeypatch, operator, "plan", "validate", str(plan_file), "--json")
    assert valid.exit_code == 0 and json.loads(valid.stdout)["valid"] is True

    created = ocm(monkeypatch, operator, "plan", "create", str(plan_file), "--json")
    assert created.exit_code == 0, created.output
    plan = json.loads(created.stdout)
    assert (
        plan["status"] == "pending_approval"
        and plan["plan_hash"] == json.loads(valid.stdout)["plan_hash"]
    )

    refused = ocm(monkeypatch, operator, "plan", "apply", plan["id"], "--yes", "--json")
    assert refused.exit_code == 1 and json.loads(refused.stderr)["code"] == "APPROVAL_REQUIRED"
    no_role = ocm(monkeypatch, operator, "plan", "apply", plan["id"], "--yes", "--approve")
    assert no_role.exit_code == 3  # Operators cannot approve

    diff = ocm(monkeypatch, operator, "plan", "diff", plan["id"])
    assert diff.exit_code == 0 and diff.stdout.strip() == "+ a1: schedule"

    applied = ocm(monkeypatch, admin, "plan", "apply", plan["id"], "--yes", "--approve")
    assert applied.exit_code == 0, applied.output
    assert "0 jobs, 0 batches, 1 schedules, 0 mappings" in applied.stdout
    with Session(env.engine) as session:
        rows = session.scalars(
            select(AuditEntry).where(AuditEntry.action.like("plan.%")).order_by(AuditEntry.id)
        ).all()
    assert [r.action for r in rows if r.actor == email] == ["plan.approved", "plan.applied"]


def test_runbook_apply_shows_the_diff_and_creates_a_pending_plan(
    env: Env, base_url: str, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Req 22.2, 22.6: ``ocm runbook apply`` against the real API; YAML plan files too."""
    headers = env.headers()
    for name in ("gws-prod", "m365-prod"):
        created = env.client.post(
            f"{API}/connectors", json={"name": name, "type": "google_drive"}, headers=headers
        )
        assert created.status_code == 201, created.text
    token, _ = api_token(env)
    path = tmp_path / "wave.yaml"
    path.write_text(
        "apiVersion: ocm/v1\nkind: Runbook\nmetadata: {name: wave}\n"
        "spec:\n  source: {connectorRef: gws-prod}\n  destination: {connectorRef: m365-prod}\n"
        "  schedule: {tz: UTC, deltas: '0 1 * * *'}\n",
        encoding="utf-8",
    )
    bad = tmp_path / "bad.yaml"
    bad.write_text("apiVersion: ocm/v1\nkind: Runbook\nmetadata: {name: Bad!}\n", encoding="utf-8")
    invalid = ocm(monkeypatch, token, "runbook", "validate", str(bad))
    assert invalid.exit_code == 1
    assert "/metadata/name (line 3)" in invalid.stdout and "/spec" in invalid.stdout

    applied = ocm(monkeypatch, token, "runbook", "apply", str(path), "--yes")
    assert applied.exit_code == 0, applied.output
    assert "+ /apiVersion" in applied.stdout and "pending_approval" in applied.stdout
    diff = ocm(monkeypatch, token, "runbook", "diff", str(path))
    assert diff.exit_code == 0 and "No changes." in diff.stdout
    changed = path.read_text("utf-8").replace("0 1 * * *", "0 2 * * *")
    path.write_text(changed, encoding="utf-8")
    diff = ocm(monkeypatch, token, "runbook", "diff", str(path))
    assert "~ /spec/schedule/deltas: '0 1 * * *' -> '0 2 * * *'" in diff.stdout

    # A plan file in YAML is accepted by `ocm plan` (and a Runbook file is imported).
    plan_yaml = tmp_path / "plan.yaml"
    plan_yaml.write_text(
        "name: yaml plan\nactions:\n  - {type: create_job, ref: j, source_conn: "
        + env.client.get(f"{API}/connectors", headers=headers).json()["items"][0]["id"]
        + ", dest_conn: "
        + env.client.get(f"{API}/connectors", headers=headers).json()["items"][1]["id"]
        + "}\n",
        encoding="utf-8",
    )
    validated = ocm(monkeypatch, token, "plan", "validate", str(plan_yaml))
    assert validated.exit_code == 0, validated.output
    created = ocm(monkeypatch, token, "plan", "create", str(path), "--json")
    assert created.exit_code == 0, created.output
    plan = json.loads(created.stdout)
    assert plan["origin"] == "runbook" and plan["status"] == "pending_approval"
    exported = ocm(monkeypatch, token, "runbook", "export", plan["id"])
    assert exported.exit_code == 0 and "connectorRef: gws-prod" in exported.stdout
