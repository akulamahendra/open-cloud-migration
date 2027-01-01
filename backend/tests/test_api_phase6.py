"""Phase 6 routes: assessment, reports and exports, validation, cost, audit, residency."""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.auth.rbac import Role
from ocm.connectors.fakes import FakeStorage
from ocm.connectors.interface import Permission
from ocm.db import DEFAULT_TENANT_ID, AuditEntry
from ocm.db.compliance import ValidationRun
from ocm.db.models import ConnectorInstance, ItemStatus, JobStatus, MigrationItem, MigrationJob
from ocm.db.permissions import PermissionOutcome, PermissionRecord, PrincipalKind
from ocm.engine.enumerate import ItemSource
from ocm.engine.validation import run_validation
from ocm.reports.export import parse_csv
from ocm.reports.service import ITEM_COLUMNS
from ocm.reports.tasks import run_assessment
from tests.api_harness import API, Env, add_items, build_env, create_job, set_status


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    with build_env(tmp_path) as built:
        yield built


def _job_conns(env: Env, job_id: str) -> tuple[uuid.UUID, uuid.UUID]:
    with Session(env.engine) as session:
        job = session.get(MigrationJob, uuid.UUID(job_id))
        assert job is not None
        return job.source_conn, job.dest_conn


# ----- assessment -------------------------------------------------------------------------


def test_assessment_is_requested_built_and_exported(env: Env) -> None:
    headers = env.headers()
    job = create_job(env, headers)
    url = f"{API}/jobs/{job['id']}/assessment"
    missing = env.client.get(url, headers=headers)
    assert missing.status_code == 404 and missing.json()["code"] == "ASSESSMENT_NOT_FOUND"

    requested = env.client.post(url, headers=headers)
    assert requested.status_code == 202, requested.text
    body = requested.json()
    assert body["status"] == "requested" and body["kind"] == "assessment"
    assert env.dispatcher.assessments == [uuid.UUID(body["id"])]
    not_ready = env.client.get(f"{url}?format=csv", headers=headers)
    assert not_ready.status_code == 409 and not_ready.json()["code"] == "REPORT_NOT_READY"

    source, dest = FakeStorage(), FakeStorage()
    docs = source.add_container("Docs", owner="ann@src.example")
    source.add_item("a.txt", b"x" * 100, docs.source_id, owner="ann@src.example")
    bad = source.add_item("bad:name.txt", b"y" * 30, owner="bob@src.example")
    source.set_permissions(bad.source_id, [Permission("anyone", "reader", "anyone", external=True)])
    src_id, dst_id = _job_conns(env, job["id"])
    fakes = {src_id: source, dst_id: dest}

    async def resolve(_session: Session, instance: ConnectorInstance) -> ItemSource:
        return fakes[instance.id]

    asyncio.run(run_assessment(uuid.UUID(body["id"]), env.factory, resolve))
    assert source.calls["read"] == 0  # metadata only (Req 11.1)

    viewer = env.headers(Role.VIEWER)
    done = env.client.get(url, headers=viewer).json()
    assert done["status"] == "completed" and len(done["digest"]) == 64
    data = done["data"]
    assert data["total_items"] == 3 and data["total_bytes"] == 130
    assert data["counts_by_type"] == {"file": 2, "folder": 1}
    assert data["bytes_by_user"] == {"ann@src.example": 100, "bob@src.example": 30}
    assert [v["reason"] for v in data["path_violations"]] == ["invalid_chars"]
    assert data["shares"][0]["principal"] == "anyone"

    csv_resp = env.client.get(f"{url}?format=csv", headers=viewer)
    assert csv_resp.headers["content-type"].startswith("text/csv")
    header, rows = parse_csv(csv_resp.text)
    assert header[:3] == ["section", "metric", "value"]
    assert {r[0] for r in rows} >= {"totals", "largest", "path_violations", "shares"}
    pdf = env.client.get(f"{url}?format=pdf", headers=viewer)
    assert pdf.headers["content-type"] == "application/pdf"
    assert pdf.content.startswith(b"%PDF")
    actions = env.audit_actions()
    assert actions.count("assessment.requested") == 1
    assert actions.count("assessment.completed") == 1


def test_assessment_enqueue_failure_marks_the_report_failed(env: Env) -> None:
    headers = env.headers()
    job = create_job(env, headers)
    env.dispatcher.fail = True
    response = env.client.post(f"{API}/jobs/{job['id']}/assessment", headers=headers)
    assert response.status_code == 503
    latest = env.client.get(f"{API}/jobs/{job['id']}/assessment", headers=headers).json()
    assert latest["status"] == "failed" and latest["error"] == "enqueue_failed"


# ----- job and item reports ---------------------------------------------------------------


def _add_permission(env: Env, job_id: str, item_id: uuid.UUID) -> None:
    with Session(env.engine) as session:
        session.add_all(
            [
                PermissionRecord(
                    tenant_id=DEFAULT_TENANT_ID,
                    job_id=uuid.UUID(job_id),
                    item_id=item_id,
                    principal="ann@src.example",
                    principal_type=PrincipalKind.USER,
                    dest_principal="ann@dst.example",
                    source_role="writer",
                    dest_role="editor",
                    outcome=PermissionOutcome.APPLIED,
                ),
                PermissionRecord(
                    tenant_id=DEFAULT_TENANT_ID,
                    job_id=uuid.UUID(job_id),
                    item_id=item_id,
                    principal="zed@src.example",
                    principal_type=PrincipalKind.USER,
                    source_role="reader",
                    outcome=PermissionOutcome.SKIPPED_UNMAPPED,
                ),
            ]
        )
        session.commit()


def test_item_report_pages_and_lists_permission_actions(env: Env) -> None:
    headers = env.headers(Role.VIEWER)
    job = create_job(env, env.headers())
    ids = add_items(env, job["id"], [ItemStatus.DONE, ItemStatus.FAILED, ItemStatus.DONE])
    _add_permission(env, job["id"], ids[0])
    url = f"{API}/jobs/{job['id']}/report/items"
    page = env.client.get(f"{url}?limit=2", headers=headers).json()
    assert page["total"] == 3 and len(page["items"]) == 2
    first = page["items"][0]
    assert first["source_path"] == "/f00.txt" and first["status"] == "done"
    assert first["permission_actions"] == (
        "ann@src.example:applied:editor;zed@src.example:skipped_unmapped"
    )
    rest = env.client.get(f"{url}?limit=2&offset=2", headers=headers).json()
    assert [i["source_path"] for i in rest["items"]] == ["/f02.txt"]
    failed = env.client.get(f"{url}?status=failed", headers=headers).json()
    assert failed["total"] == 1 and failed["items"][0]["error_code"] == "PATH_TOO_LONG"


def test_job_report_exports_csv_and_pdf(env: Env) -> None:
    headers = env.headers(Role.VIEWER)
    job = create_job(env, env.headers())
    add_items(env, job["id"], [ItemStatus.DONE, ItemStatus.FAILED])
    url = f"{API}/jobs/{job['id']}/report/export"
    items = env.client.get(f"{url}?kind=items&format=csv", headers=headers)
    assert items.status_code == 200, items.text
    assert "attachment" in items.headers["content-disposition"]
    header, rows = parse_csv(items.text)
    assert header == list(ITEM_COLUMNS)
    assert [r[0] for r in rows] == ["/f00.txt", "/f01.txt"]
    summary = env.client.get(url, headers=headers)
    _, facts = parse_csv(summary.text)
    values = dict((k, v) for k, v in facts)
    assert values["bytes_transferred"] == "10" and values["count.failed"] == "1"
    pdf = env.client.get(f"{url}?kind=items&format=pdf", headers=headers)
    assert pdf.content.startswith(b"%PDF")
    report = env.client.get(f"{API}/jobs/{job['id']}/report", headers=headers).json()
    assert report["duration_s"] is None  # never started


# ----- validation -------------------------------------------------------------------------


def test_validation_is_requested_and_reported(env: Env) -> None:
    headers = env.headers()
    job = create_job(env, headers)
    url = f"{API}/jobs/{job['id']}/validation"
    assert env.client.get(url, headers=headers).json()["code"] == "VALIDATION_NOT_FOUND"
    dest = FakeStorage()
    kept = dest.add_item("f00.txt", b"x" * 10)
    with Session(env.engine) as session:
        for n, dest_id in enumerate([kept.source_id, "gone"]):
            session.add(
                MigrationItem(
                    tenant_id=DEFAULT_TENANT_ID,
                    job_id=uuid.UUID(job["id"]),
                    source_id=f"s{n}",
                    source_path=f"/f0{n}.txt",
                    dest_id=dest_id,
                    type="file",
                    size=10,
                    status=ItemStatus.DONE,
                )
            )
        session.commit()
    bad_batch = env.client.post(url, json={"batch_id": str(uuid.uuid4())}, headers=headers)
    assert bad_batch.status_code == 404
    requested = env.client.post(url, json={}, headers=headers)
    assert requested.status_code == 202, requested.text
    run_id = uuid.UUID(requested.json()["id"])
    assert env.dispatcher.validations == [run_id]
    again = env.client.post(url, json={}, headers=headers)
    assert again.status_code == 409 and again.json()["code"] == "VALIDATION_IN_PROGRESS"

    with env.factory() as session:
        asyncio.run(run_validation(session, run_id, dest))
    report = env.client.get(url, headers=env.headers(Role.VIEWER)).json()
    assert (report["matched"], report["mismatched"], report["missing"]) == (1, 0, 1)
    assert report["items"][0]["outcome"] == "missing"
    assert report["summary"]["source_items"] == 2 and report["summary"]["dest_items"] == 1
    _, rows = parse_csv(env.client.get(f"{url}?format=csv", headers=headers).text)
    assert sorted(r[2] for r in rows) == ["matched", "missing"]
    pdf = env.client.get(f"{url}?format=pdf", headers=headers)
    assert pdf.content.startswith(b"%PDF")


# ----- cost estimate ----------------------------------------------------------------------


def test_estimate_reports_duration_cost_and_actuals(env: Env) -> None:
    headers = env.headers()
    job = create_job(env, headers)
    url = f"{API}/jobs/{job['id']}/estimate"
    assert env.client.get(url, headers=headers).json()["code"] == "ESTIMATE_NOT_FOUND"
    none = env.client.post(url, json={}, headers=headers)
    assert none.status_code == 409 and none.json()["code"] == "ESTIMATE_NEEDS_SIZE"
    add_items(env, job["id"], [ItemStatus.DONE, ItemStatus.DONE])  # 10 + 20 bytes
    body = {"compute_price": 2.0, "egress_price": 0.5, "currency": "EUR"}
    created = env.client.post(url, json=body, headers=headers)
    assert created.status_code == 201, created.text
    est = created.json()
    assert est["egress_bytes"] == 30 and est["inputs"]["basis"] == "items"
    expected = est["compute_hours"] * 2.0 + 30 / 1e9 * 0.5
    assert est["cost"] == pytest.approx(expected) and est["currency"] == "EUR"
    assert est["actual_duration_s"] is None
    bad = env.client.post(url, json={"currency": "euro"}, headers=headers)
    assert bad.status_code == 422

    with Session(env.engine) as session:
        row = session.get(MigrationJob, uuid.UUID(job["id"]))
        assert row is not None
        row.status = JobStatus.COMPLETED
        row.started_at = datetime(2026, 1, 1, tzinfo=UTC)
        row.finished_at = row.started_at + timedelta(hours=1)
        session.commit()
    env.client.post(url, json=body, headers=headers)
    latest = env.client.get(url, headers=env.headers(Role.VIEWER)).json()
    assert latest["actual_duration_s"] == 3600.0
    assert latest["actual_egress_bytes"] == 30
    assert latest["actual_compute_hours"] == pytest.approx(8.0)  # 1 h x 8 workers
    summary = env.client.get(f"{API}/jobs/{job['id']}/report/export", headers=headers)
    assert "actual.duration_s" in summary.text


# ----- audit ------------------------------------------------------------------------------


def test_audit_viewer_is_admin_only_and_filters(env: Env) -> None:
    operator = env.headers()
    create_job(env, operator)
    assert env.client.get(f"{API}/audit", headers=operator).status_code == 403
    admin = env.headers(Role.ADMIN)
    page = env.client.get(f"{API}/audit?limit=200", headers=admin).json()
    actions = [e["action"] for e in page["items"]]
    assert "job.created" in actions and page["total"] == len(actions)
    ids = [e["id"] for e in page["items"]]
    assert ids == sorted(ids, reverse=True)
    only = env.client.get(f"{API}/audit?action=job.created", headers=admin).json()
    assert only["total"] == 1 and only["items"][0]["details"]["job_id"]
    future = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    empty = env.client.get(f"{API}/audit", params={"since": future}, headers=admin).json()
    assert empty["total"] == 0
    naive = env.client.get(f"{API}/audit", params={"since": "2026-01-01T00:00:00"}, headers=admin)
    assert naive.status_code == 422


def test_audit_export_returns_the_digest_of_the_file(env: Env) -> None:
    create_job(env, env.headers())
    admin = env.headers(Role.ADMIN)
    url = f"{API}/audit/export"
    jsonl = env.client.get(url, headers=admin)
    assert jsonl.status_code == 200, jsonl.text
    assert hashlib.sha256(jsonl.content).hexdigest() == jsonl.headers["x-content-sha256"]
    lines = [json.loads(line) for line in jsonl.text.splitlines()]
    assert len(lines) == int(jsonl.headers["x-audit-entries"])
    assert lines[0]["prev_hash"] is None and lines[1]["prev_hash"] == lines[0]["entry_hash"]

    csv_resp = env.client.get(f"{url}?format=csv", headers=admin)
    assert hashlib.sha256(csv_resp.content).hexdigest() == csv_resp.headers["x-content-sha256"]
    with Session(env.engine) as session:
        exported = session.scalars(
            select(AuditEntry).where(AuditEntry.action == "audit.exported")
        ).all()
    assert [e.details_json["digest"] for e in exported] == [
        jsonl.headers["x-content-sha256"],
        csv_resp.headers["x-content-sha256"],
    ]
    bad = env.client.get(
        url,
        params={"since": "2026-02-01T00:00:00+00:00", "until": "2026-01-01T00:00:00+00:00"},
        headers=admin,
    )
    assert bad.status_code == 422


# ----- residency --------------------------------------------------------------------------


def test_residency_policy_routes_and_blocks_jobs(env: Env) -> None:
    admin = env.headers(Role.ADMIN)
    url = f"{API}/residency"
    assert env.client.get(url, headers=admin).json()["enabled"] is False
    assert env.client.get(url, headers=env.headers()).status_code == 403
    empty = env.client.put(url, json={"enabled": True, "allowed_regions": []}, headers=admin)
    assert empty.status_code == 422
    saved = env.client.put(
        url, json={"enabled": True, "allowed_regions": ["eu-west", "eu-central"]}, headers=admin
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["allowed_regions"] == ["eu-west", "eu-central"]

    job = create_job(env, admin)
    env.workers.available = {"us-east"}
    blocked = env.client.post(f"{API}/jobs/{job['id']}/run", headers=admin)
    assert blocked.status_code == 409 and blocked.json()["code"] == "RESIDENCY_BLOCKED"
    status = env.client.get(f"{API}/jobs/{job['id']}", headers=admin).json()["status"]
    assert status == "blocked_residency"
    assert env.dispatcher.started == []
    assert env.dispatcher.notifications == [(uuid.UUID(job["id"]), "job.blocked_residency")]
    assert "job.blocked_residency" in env.audit_actions()

    env.workers.available = {"us-east", "eu-central"}
    assert env.client.get(url, headers=admin).json()["worker_regions"] == ["eu-central", "us-east"]
    started = env.client.post(f"{API}/jobs/{job['id']}/run", headers=admin)
    assert started.status_code == 200, started.text
    assert env.dispatcher.started == [uuid.UUID(job["id"])]
    with Session(env.engine) as session:
        row = session.get(MigrationJob, uuid.UUID(job["id"]))
        assert row is not None and row.region == "eu-central" and row.started_at is not None

    removed = env.client.put(url, json={"enabled": False}, headers=admin)
    assert removed.json()["enabled"] is False
    other = create_job(env, admin)
    env.workers.available = set()
    assert env.client.post(f"{API}/jobs/{other['id']}/run", headers=admin).status_code == 200
    set_status(env, other["id"], JobStatus.CANCELLED)


def test_validation_run_rows_are_tenant_scoped(env: Env) -> None:
    headers = env.headers()
    job = create_job(env, headers)
    with Session(env.engine) as session:
        session.add(
            ValidationRun(
                tenant_id=DEFAULT_TENANT_ID,
                job_id=uuid.UUID(job["id"]),
                requested_by="x",
                summary_json={},
            )
        )
        session.commit()
    from tests.api_harness import OTHER_TENANT_ID

    theirs = env.headers(tenant_id=OTHER_TENANT_ID)
    response = env.client.get(f"{API}/jobs/{job['id']}/validation", headers=theirs)
    assert response.status_code == 404 and response.json()["code"] == "JOB_NOT_FOUND"
