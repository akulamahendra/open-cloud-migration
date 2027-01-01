"""``/api/v1`` routes (task 7.1, Req 22.1, 22.2, 1.2, 1.3, 9.4, 12.6, 26.1).

Runs the real app against SQLite through :mod:`tests.api_harness`, so no Celery broker,
Redis, or KEK is needed.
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

from ocm.auth.rbac import Role
from ocm.db import DEFAULT_TENANT_ID, Tenant
from ocm.db.models import ConnectorInstance, Credential, ItemStatus, JobStatus
from ocm.engine.control_store import JobFlag
from tests.api_harness import API, OTHER_TENANT_ID, Env, build_env
from tests.api_harness import add_items as _add_items
from tests.api_harness import create_connector as _connector
from tests.api_harness import create_job as _job
from tests.api_harness import set_status as _set_status

SECRET_VALUE = "ya29.very-secret-access-token"  # noqa: S105 - test fixture


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    with build_env(tmp_path) as built:
        yield built


# Connectors ------------------------------------------------------------------------------


def test_connector_credentials_are_sealed_and_never_returned(env: Env) -> None:
    headers = env.headers()
    secret = {"access_token": SECRET_VALUE, "refresh_token": "r-1"}
    created = env.client.post(
        f"{API}/connectors",
        json={
            "name": "gdrive",
            "type": "google_drive",
            "config": {"domain": "a.com"},
            "credentials": secret,
        },
        headers=headers,
    )
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["has_credential"] is True
    assert body["config"] == {"domain": "a.com"}
    assert "credentials" not in body and SECRET_VALUE not in created.text

    fetched = env.client.get(f"{API}/connectors/{body['id']}", headers=headers)
    listed = env.client.get(f"{API}/connectors", headers=headers)
    assert SECRET_VALUE not in fetched.text and SECRET_VALUE not in listed.text
    assert fetched.json()["has_credential"] is True

    with Session(env.engine) as session:
        instance = session.get(ConnectorInstance, uuid.UUID(body["id"]))
        assert instance is not None and instance.credential_id is not None
        credential = session.get(Credential, instance.credential_id)
        tenant = session.get(Tenant, DEFAULT_TENANT_ID)
        assert credential is not None and tenant is not None
        assert SECRET_VALUE.encode() not in credential.ciphertext
        # Sealed under the connector's own id, chosen before sealing.
        assert json.loads(env.credentials.open(tenant, instance.id, credential)) == secret
    assert "connector.created" in env.audit_actions()


def test_secret_looking_config_is_rejected(env: Env) -> None:
    response = env.client.post(
        f"{API}/connectors",
        json={"name": "x", "type": "onedrive", "config": {"auth": {"client_secret": "s"}}},
        headers=env.headers(),
    )
    assert response.status_code == 422
    assert response.json()["code"] == "VALIDATION_ERROR"
    assert "auth.client_secret" in json.dumps(response.json()["details"])


def test_connector_names_are_unique_per_tenant(env: Env) -> None:
    _connector(env, env.headers(), "same")
    again = env.client.post(
        f"{API}/connectors", json={"name": "same", "type": "onedrive"}, headers=env.headers()
    )
    assert again.status_code == 409 and again.json()["code"] == "CONNECTOR_NAME_TAKEN"
    _connector(env, env.headers(tenant_id=OTHER_TENANT_ID), "same")


def test_connector_list_is_paginated(env: Env) -> None:
    headers = env.headers()
    for name in ("a", "b", "c"):
        _connector(env, headers, name)
    first = env.client.get(f"{API}/connectors?limit=2", headers=headers).json()
    second = env.client.get(f"{API}/connectors?limit=2&offset=2", headers=headers).json()
    assert [c["name"] for c in first["items"]] == ["a", "b"]
    assert [c["name"] for c in second["items"]] == ["c"]
    assert first["total"] == second["total"] == 3
    assert env.client.get(f"{API}/connectors?limit=500", headers=headers).status_code == 422


def test_update_credential_and_delete_connector(env: Env) -> None:
    headers = env.headers()
    conn = _connector(env, headers, "c1", credentials={"access_token": "old"})
    renamed = env.client.patch(
        f"{API}/connectors/{conn['id']}", json={"name": "c2"}, headers=headers
    )
    assert renamed.json()["name"] == "c2"
    replaced = env.client.put(
        f"{API}/connectors/{conn['id']}/credential",
        json={"credentials": {"access_token": "new"}},
        headers=headers,
    )
    assert replaced.status_code == 200 and "new" not in replaced.text
    with Session(env.engine) as session:
        assert len(session.scalars(select(Credential)).all()) == 1

    assert env.client.delete(f"{API}/connectors/{conn['id']}", headers=headers).status_code == 204
    with Session(env.engine) as session:
        assert session.scalars(select(Credential)).all() == []
    assert env.client.get(f"{API}/connectors/{conn['id']}", headers=headers).status_code == 404
    actions = env.audit_actions()
    for action in ("connector.updated", "connector.credential_replaced", "connector.deleted"):
        assert action in actions


def test_connector_used_by_job_cannot_be_deleted(env: Env) -> None:
    headers = env.headers()
    job = _job(env, headers)
    response = env.client.delete(f"{API}/connectors/{job['source_conn']}", headers=headers)
    assert response.status_code == 409 and response.json()["code"] == "CONNECTOR_IN_USE"


def test_viewer_cannot_write(env: Env) -> None:
    response = env.client.post(
        f"{API}/connectors",
        json={"name": "v", "type": "onedrive"},
        headers=env.headers(Role.VIEWER),
    )
    assert response.status_code == 403 and response.json()["code"] == "FORBIDDEN"


# Tenant scoping --------------------------------------------------------------------------


def test_other_tenant_sees_nothing_and_cannot_reference(env: Env) -> None:
    mine = env.headers()
    theirs = env.headers(tenant_id=OTHER_TENANT_ID)
    job = _job(env, mine)
    _add_items(env, job["id"], [ItemStatus.PENDING])

    assert env.client.get(f"{API}/connectors", headers=theirs).json()["total"] == 0
    assert env.client.get(f"{API}/jobs", headers=theirs).json()["total"] == 0
    for path in (
        f"/connectors/{job['source_conn']}",
        f"/jobs/{job['id']}",
        f"/jobs/{job['id']}/items",
        f"/jobs/{job['id']}/batches",
        f"/jobs/{job['id']}/report",
        f"/jobs/{job['id']}/progress",
    ):
        assert env.client.get(API + path, headers=theirs).status_code == 404, path
    assert env.client.post(f"{API}/jobs/{job['id']}/cancel", headers=theirs).status_code == 404

    other_conn = _connector(env, theirs, "theirs")
    cross = env.client.post(
        f"{API}/jobs",
        json={"source_conn": job["source_conn"], "dest_conn": other_conn["id"]},
        headers=theirs,
    )
    assert cross.status_code == 403 and cross.json()["code"] == "TENANT_MISMATCH"
    assert cross.json()["details"] == {"field": "source_conn"}


# Jobs and control commands ---------------------------------------------------------------


def test_create_and_list_jobs(env: Env) -> None:
    headers = env.headers()
    job = _job(env, headers)
    assert job["status"] == "pending" and job["scope"] == {"users": "all"}
    listed = env.client.get(f"{API}/jobs?status=pending", headers=headers).json()
    assert [j["id"] for j in listed["items"]] == [job["id"]]
    assert env.client.get(f"{API}/jobs?status=running", headers=headers).json()["total"] == 0
    bad = env.client.post(
        f"{API}/jobs",
        json={"source_conn": str(uuid.uuid4()), "dest_conn": job["dest_conn"]},
        headers=headers,
    )
    assert bad.status_code == 404 and bad.json()["code"] == "CONNECTOR_NOT_FOUND"
    assert "job.created" in env.audit_actions()


def test_run_enqueues_after_commit_and_only_once(env: Env) -> None:
    headers = env.headers()
    job = _job(env, headers)
    run = env.client.post(f"{API}/jobs/{job['id']}/run", headers=headers)
    assert run.status_code == 200, run.text
    assert run.json() == {"job_id": job["id"], "command": "run", "status": "enumerating"}
    assert env.dispatcher.started == [uuid.UUID(job["id"])]

    again = env.client.post(f"{API}/jobs/{job['id']}/run", headers=headers)
    assert again.status_code == 409
    assert again.json()["code"] == "INVALID_JOB_TRANSITION"
    assert again.json()["details"]["status"] == "enumerating"
    assert len(env.dispatcher.started) == 1


def test_run_is_durable_when_enqueue_fails(env: Env) -> None:
    headers = env.headers()
    job = _job(env, headers)
    env.dispatcher.fail = True
    response = env.client.post(f"{API}/jobs/{job['id']}/run", headers=headers)
    assert response.status_code == 200
    from ocm.engine.outbox import drain

    sent: list[str] = []
    with env.factory() as session:
        assert drain(session, lambda name, key: sent.append(key)) == 1
        assert drain(session, lambda name, key: sent.append(key)) == 0
    assert sent == [job["id"]]


def test_invalid_transition_is_409_envelope_without_audit(env: Env) -> None:
    headers = env.headers()
    job = _job(env, headers)
    response = env.client.post(f"{API}/jobs/{job['id']}/pause", headers=headers)
    assert response.status_code == 409
    body = response.json()
    assert body["code"] == "INVALID_JOB_TRANSITION" and body["request_id"]
    assert body["details"] == {"job_id": job["id"], "command": "pause", "status": "pending"}
    assert "job.pause" not in env.audit_actions()


def test_pause_resume_cancel(env: Env) -> None:
    headers = env.headers()
    job = _job(env, headers)
    job_id = uuid.UUID(job["id"])
    _set_status(env, job["id"], JobStatus.RUNNING)

    paused = env.client.post(f"{API}/jobs/{job_id}/pause", headers=headers)
    assert paused.json()["status"] == "paused"
    assert env.store.get_flag(job_id) is JobFlag.PAUSED

    resumed = env.client.post(f"{API}/jobs/{job_id}/resume", headers=headers)
    assert resumed.json()["status"] == "running"
    assert env.store.get_flag(job_id) is None
    assert env.dispatcher.dispatched == [job_id]

    cancelled = env.client.post(f"{API}/jobs/{job_id}/cancel", headers=headers)
    assert cancelled.json()["status"] == "cancelled"
    assert env.store.get_flag(job_id) is JobFlag.CANCELLED
    assert env.client.post(f"{API}/jobs/{job_id}/resume", headers=headers).status_code == 409
    assert env.audit_actions()[-3:] == ["job.pause", "job.resume", "job.cancel"]


# Items, batches, report ------------------------------------------------------------------


def test_items_are_filtered_and_paginated(env: Env) -> None:
    headers = env.headers()
    job = _job(env, headers)
    ids = _add_items(
        env, job["id"], [ItemStatus.DONE, ItemStatus.PENDING, ItemStatus.FAILED, ItemStatus.DONE]
    )
    url = f"{API}/jobs/{job['id']}/items"
    page = env.client.get(f"{url}?limit=3", headers=headers).json()
    assert page["total"] == 4 and len(page["items"]) == 3
    assert [i["source_path"] for i in page["items"]] == ["/f00.txt", "/f01.txt", "/f02.txt"]
    done = env.client.get(f"{url}?status=done", headers=headers).json()
    assert {i["id"] for i in done["items"]} == {str(ids[0]), str(ids[3])}
    item = env.client.get(f"{url}/{ids[2]}", headers=headers).json()
    assert item["error_code"] == "PATH_TOO_LONG" and "source_meta_json" not in item
    assert env.client.get(f"{url}/{uuid.uuid4()}", headers=headers).status_code == 404


def test_batches_group_items_of_the_job(env: Env) -> None:
    headers = env.headers()
    job = _job(env, headers)
    other = _job(env, headers)
    ids = _add_items(env, job["id"], [ItemStatus.PENDING, ItemStatus.PENDING])
    (foreign,) = _add_items(env, other["id"], [ItemStatus.PENDING])
    url = f"{API}/jobs/{job['id']}/batches"

    rejected = env.client.post(
        url, json={"name": "b", "item_ids": [str(ids[0]), str(foreign)]}, headers=headers
    )
    assert rejected.status_code == 404 and rejected.json()["code"] == "ITEM_NOT_FOUND"

    created = env.client.post(
        url, json={"name": "wave 1", "item_ids": [str(ids[0])]}, headers=headers
    )
    assert created.status_code == 201, created.text
    batch = created.json()
    assert batch["item_count"] == 1 and batch["status"] == "pending"
    assert env.client.get(f"{url}/{batch['id']}", headers=headers).json()["item_count"] == 1
    assert env.client.get(url, headers=headers).json()["total"] == 1
    in_batch = env.client.get(
        f"{API}/jobs/{job['id']}/items?batch_id={batch['id']}", headers=headers
    ).json()
    assert [i["id"] for i in in_batch["items"]] == [str(ids[0])]
    assert "batch.created" in env.audit_actions()


def test_report_summarizes_items(env: Env) -> None:
    headers = env.headers(Role.VIEWER)
    job = _job(env, env.headers())
    _add_items(env, job["id"], [ItemStatus.DONE, ItemStatus.FAILED, ItemStatus.DONE])
    report = env.client.get(f"{API}/jobs/{job['id']}/report", headers=headers).json()
    assert report["kind"] == "summary"
    assert report["counts"]["done"] == 2 and report["counts"]["failed"] == 1
    assert report["counts"]["pending"] == 0 and report["total_items"] == 3
    assert report["bytes_total"] == 60 and report["bytes_done"] == 10 + 30
    assert report["errors_by_code"] == {"PATH_TOO_LONG": 1}


# Progress stream -------------------------------------------------------------------------


def _events(text: str) -> list[tuple[str, dict[str, Any]]]:
    events = []
    for block in text.strip().split("\n\n"):
        lines = dict(line.split(": ", 1) for line in block.splitlines())
        events.append((lines["event"], json.loads(lines["data"])))
    return events


def test_progress_stream_ends_on_terminal_status(env: Env) -> None:
    headers = env.headers(Role.VIEWER)
    job = _job(env, env.headers())
    _add_items(env, job["id"], [ItemStatus.DONE, ItemStatus.FAILED])
    _set_status(env, job["id"], JobStatus.COMPLETED)
    with env.client.stream("GET", f"{API}/jobs/{job['id']}/progress", headers=headers) as resp:
        assert resp.status_code == 200
        assert resp.headers["content-type"].startswith("text/event-stream")
        text = resp.read().decode()
    ((name, data),) = _events(text)
    assert name == "progress" and data["status"] == "completed"
    assert data["counts"]["done"] == 1 and data["counts"]["failed"] == 1


def test_progress_stream_polls_running_job(env: Env) -> None:
    headers = env.headers()
    job = _job(env, headers)
    _add_items(env, job["id"], [ItemStatus.PENDING])
    _set_status(env, job["id"], JobStatus.RUNNING)
    response = env.client.get(f"{API}/jobs/{job['id']}/progress", headers=headers)
    events = _events(response.text)
    assert len(events) == 3  # max_events from the test settings
    assert all(name == "progress" and d["counts"]["pending"] == 1 for name, d in events)


def test_progress_requires_authentication(env: Env) -> None:
    response = env.client.get(f"{API}/jobs/{uuid.uuid4()}/progress")
    assert response.status_code == 401 and response.json()["code"] == "UNAUTHENTICATED"


def test_openapi_documents_v1_routes(env: Env) -> None:
    paths = env.client.get("/openapi.json", headers=env.headers(Role.VIEWER)).json()["paths"]
    for path in (
        "/api/v1/connectors",
        "/api/v1/jobs/{job_id}/pause",
        "/api/v1/jobs/{job_id}/progress",
    ):
        assert path in paths
