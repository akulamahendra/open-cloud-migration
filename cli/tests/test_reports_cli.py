"""``ocm report`` downloads, assessment, validation, estimate, and ``ocm audit export``."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pytest
from typer.testing import CliRunner

from ocm_cli.main import app
from tests.test_api_commands import JOB, serve

runner = CliRunner()


def test_report_get_downloads_the_item_report_as_csv(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    body = b"source_path,dest_path\r\n/a,/b\r\n"
    seen = serve(
        monkeypatch,
        lambda r: httpx.Response(200, content=body, headers={"Content-Type": "text/csv"}),
    )
    out = tmp_path / "items.csv"
    result = runner.invoke(
        app, ["report", "get", str(JOB), "--format", "csv", "--kind", "items", "-o", str(out)]
    )
    assert result.exit_code == 0, result.output
    assert out.read_bytes() == body
    (request,) = seen
    assert request.url.path == f"/api/v1/jobs/{JOB}/report/export"
    assert dict(request.url.params) == {"kind": "items", "format": "csv"}


def test_format_without_output_is_a_usage_error(monkeypatch: pytest.MonkeyPatch) -> None:
    serve(monkeypatch, lambda r: httpx.Response(200, json={}))
    result = runner.invoke(app, ["report", "get", str(JOB), "--format", "pdf"])
    assert result.exit_code == 2


def test_assessment_request_then_print(monkeypatch: pytest.MonkeyPatch) -> None:
    report = {
        "id": "r1",
        "status": "completed",
        "data": {
            "total_items": 3,
            "total_bytes": 2048,
            "risks": [{"kind": "unmapped_user", "principal": "zed@src.example"}],
        },
    }
    seen = serve(monkeypatch, lambda r: httpx.Response(202, json=report))
    result = runner.invoke(app, ["report", "assessment", str(JOB), "--request"])
    assert result.exit_code == 0, result.output
    assert "unmapped_user" in result.stdout and "Items:      3" in result.stdout
    assert [r.method for r in seen] == ["POST"]
    assert seen[0].url.path == f"/api/v1/jobs/{JOB}/assessment"


def test_validation_prints_counts_and_downloads_pdf(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    run = {
        "id": "v1",
        "status": "completed",
        "matched": 5,
        "mismatched": 1,
        "missing": 2,
        "requeued": 3,
        "items": [{"outcome": "missing", "source_path": "/gone", "reason": "missing"}],
    }

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("format") == "pdf":
            return httpx.Response(200, content=b"%PDF-1.4")
        return httpx.Response(200, json=run)

    serve(monkeypatch, handler)
    printed = runner.invoke(app, ["report", "validation", str(JOB)])
    assert printed.exit_code == 0, printed.output
    assert "Missing:    2" in printed.stdout and "/gone" in printed.stdout
    out = tmp_path / "v.pdf"
    saved = runner.invoke(
        app, ["report", "validation", str(JOB), "--format", "pdf", "-o", str(out)]
    )
    assert saved.exit_code == 0 and out.read_bytes() == b"%PDF-1.4"


def test_estimate_sends_prices(monkeypatch: pytest.MonkeyPatch) -> None:
    estimate = {
        "id": "e1",
        "duration_s": 7200,
        "compute_hours": 16,
        "egress_bytes": 10**9,
        "cost": 1.69,
        "currency": "USD",
        "actual_duration_s": None,
    }
    seen = serve(monkeypatch, lambda r: httpx.Response(201, json=estimate))
    result = runner.invoke(
        app,
        ["report", "estimate", str(JOB), "--compute-price", "0.1", "--egress-price", "0.09",
         "--currency", "usd"],
    )  # fmt: skip
    assert result.exit_code == 0, result.output
    assert "1.69 USD" in result.stdout and "2.00 h" in result.stdout
    assert json.loads(seen[0].content) == {
        "compute_price": 0.1,
        "egress_price": 0.09,
        "currency": "USD",
    }


def test_audit_export_writes_the_file_and_checks_the_digest(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    body = b'{"action":"job.run"}\n'
    digest = hashlib.sha256(body).hexdigest()
    seen = serve(
        monkeypatch,
        lambda r: httpx.Response(
            200, content=body, headers={"X-Content-SHA256": digest, "X-Audit-Entries": "1"}
        ),
    )
    out = tmp_path / "audit.jsonl"
    result = runner.invoke(
        app,
        ["audit", "export", "-o", str(out), "--since", "2026-01-01T00:00:00+00:00", "--json"],
    )
    assert result.exit_code == 0, result.output
    assert json.loads(result.stdout) == {
        "output": str(out),
        "entries": 1,
        "sha256": digest,
        "verified": True,
    }
    assert out.read_bytes() == body
    assert dict(seen[0].url.params) == {"format": "jsonl", "since": "2026-01-01T00:00:00+00:00"}


def test_audit_export_fails_on_a_digest_mismatch_or_naive_time(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    serve(
        monkeypatch,
        lambda r: httpx.Response(200, content=b"x", headers={"X-Content-SHA256": "0" * 64}),
    )
    out = tmp_path / "a.csv"
    bad = runner.invoke(app, ["audit", "export", "-o", str(out), "--format", "csv"])
    assert bad.exit_code == 1 and "digest mismatch" in bad.output
    naive = runner.invoke(app, ["audit", "export", "-o", str(out), "--until", "2026-01-01"])
    assert naive.exit_code == 2
