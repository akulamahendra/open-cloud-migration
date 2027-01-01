"""API tests for delta passes, Batch rollback, schedules, and throughput (tasks 15.5, 17.6).

Requirements 7.1, 8.2-8.6, 9.1, 9.3 and 10.5.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.auth.rbac import Role
from ocm.connectors.client import ConnectorClient, ConnectorRef
from ocm.connectors.fakes import FakeStorage
from ocm.connectors.interface import TokenSet
from ocm.db import DEFAULT_TENANT_ID, AuditEntry, ConnectorInstance, ItemStatus, JobStatus
from ocm.db.models import MigrationJob, WriteAction, WriteRecord
from ocm.db.scheduling import ConcurrencyEvent
from ocm.engine import tasks
from ocm.engine.enumerate import ItemSource
from tests.api_harness import API, Env, add_items, build_env, create_job, set_status


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    with build_env(tmp_path) as built:
        yield built


def _completed(env: Env, job_id: str) -> None:
    with Session(env.engine) as session:
        job = session.get(MigrationJob, uuid.UUID(job_id))
        assert job is not None
        job.status = JobStatus.COMPLETED
        job.last_pass_at = datetime(2026, 3, 1, tzinfo=UTC)
        session.commit()


def _actions(env: Env) -> list[str]:
    with Session(env.engine) as session:
        return list(session.scalars(select(AuditEntry.action).order_by(AuditEntry.id)))


# ----- delta ----------------------------------------------------------------------------


def test_delta_starts_only_after_a_completed_pass(env: Env) -> None:
    headers = env.headers()
    job = create_job(env, headers)
    url = f"{API}/jobs/{job['id']}/delta"
    refused = env.client.post(url, headers=headers)
    assert refused.status_code == 409 and refused.json()["code"] == "INVALID_JOB_TRANSITION"
    assert refused.json()["details"]["command"] == "delta"
    _completed(env, job["id"])
    started = env.client.post(url, headers=headers)
    assert started.status_code == 202, started.text
    assert started.json() == {"job_id": job["id"], "status": "completed"}
    assert env.dispatcher.deltas == [uuid.UUID(job["id"])]
    assert _actions(env)[-1] == "job.delta"
    env.dispatcher.fail = True
    assert env.client.post(url, headers=headers).status_code == 202
    assert env.client.post(url, headers=headers).status_code == 409
    from ocm.engine.outbox import drain
    from ocm.engine.passes import DELTA_PASS_TASK

    sent: list[str] = []
    with env.factory() as session:
        assert drain(session, lambda name, key: sent.append(name)) == 1
    assert sent == [DELTA_PASS_TASK]


# ----- rollback -------------------------------------------------------------------------


def test_rollback_preview_confirm_execute_and_report(env: Env) -> None:
    headers = env.headers()
    job = create_job(env, headers)
    created, overwritten, untouched = add_items(
        env, job["id"], [ItemStatus.DONE, ItemStatus.DONE, ItemStatus.PENDING]
    )
    dest = FakeStorage()
    made = dest.add_item("f00.txt", b"new")
    kept = dest.add_item("f01.txt", b"old")
    with Session(env.engine) as session:
        session.add_all(
            [
                WriteRecord(
                    tenant_id=DEFAULT_TENANT_ID,
                    item_id=created,
                    dest_id=made.source_id,
                    action=WriteAction.CREATED,
                ),
                WriteRecord(
                    tenant_id=DEFAULT_TENANT_ID,
                    item_id=overwritten,
                    dest_id=kept.source_id,
                    action=WriteAction.OVERWRITTEN,
                ),
            ]
        )
        session.commit()
    batch = env.client.post(
        f"{API}/jobs/{job['id']}/batches",
        json={"name": "wave 1", "item_ids": [str(created), str(overwritten), str(untouched)]},
        headers=headers,
    ).json()
    url = f"{API}/jobs/{job['id']}/batches/{batch['id']}/rollback"

    preview = env.client.get(url, headers=env.headers(Role.VIEWER))
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert (body["total"], body["reversible"], body["irreversible"]) == (3, 2, 1)
    assert body["reasons"] == {"NO_PRIOR_VERSION": 1}
    assert body["items"][0] == {
        "item_id": str(overwritten),
        "source_path": "/f01.txt",
        "reversible": False,
        "reasons": ["NO_PRIOR_VERSION"],
    }
    assert env.client.get(f"{url}/report", headers=headers).json()["code"] == "ROLLBACK_NOT_FOUND"

    # Confirmation is required.
    assert env.client.post(url, json={}, headers=headers).status_code == 422
    assert env.client.post(url, json={"confirm": False}, headers=headers).status_code == 422
    set_status(env, job["id"], JobStatus.RUNNING)
    active = env.client.post(url, json={"confirm": True}, headers=headers)
    assert active.status_code == 409 and active.json()["code"] == "JOB_ACTIVE"
    set_status(env, job["id"], JobStatus.COMPLETED)

    requested = env.client.post(url, json={"confirm": True}, headers=headers)
    assert requested.status_code == 202, requested.text
    run = requested.json()
    assert run["status"] == "requested" and (run["reversible"], run["irreversible"]) == (2, 1)
    assert env.dispatcher.rollbacks == [uuid.UUID(run["id"])]
    again = env.client.post(url, json={"confirm": True}, headers=headers)
    assert again.status_code == 409 and again.json()["code"] == "ROLLBACK_IN_PROGRESS"
    assert _actions(env).count("batch.rollback_requested") == 1

    # The worker reverses the writes.
    with Session(env.engine) as session:
        dest_conn = session.scalar(
            select(MigrationJob.dest_conn).where(MigrationJob.id == uuid.UUID(job["id"]))
        )
    client = ConnectorClient(dest, TokenSet("t"), ConnectorRef(DEFAULT_TENANT_ID, uuid.uuid4()))

    async def resolve(session: Session, instance: ConnectorInstance) -> ItemSource:
        assert instance.id == dest_conn
        return client

    report = asyncio.run(tasks.run_rollback(uuid.UUID(run["id"]), env.factory, resolve))
    assert report is not None
    assert dest.find("/f00.txt") is None and dest.find("/f01.txt") is not None

    done = env.client.get(f"{url}/report", headers=headers).json()
    assert done["status"] == "completed"
    assert (done["reversed"], done["irreversible"], done["failed"]) == (1, 1, 0)
    outcomes = {i["source_path"]: i["outcome"] for i in done["items"]}
    assert outcomes == {"/f00.txt": "reversed", "/f01.txt": "irreversible", "/f02.txt": "nothing"}
    assert _actions(env)[-1] == "batch.rolled_back"
    assert (
        env.client.get(f"{API}/jobs/{job['id']}/batches/{batch['id']}", headers=headers).json()[
            "status"
        ]
        == "rolled_back"
    )
    final = env.client.post(url, json={"confirm": True}, headers=headers)
    assert final.status_code == 409 and final.json()["code"] == "BATCH_ROLLED_BACK"


def test_rollback_enqueue_failure_marks_the_request_failed(env: Env) -> None:
    headers = env.headers()
    job = create_job(env, headers)
    batch = env.client.post(
        f"{API}/jobs/{job['id']}/batches", json={"name": "b"}, headers=headers
    ).json()
    env.dispatcher.fail = True
    url = f"{API}/jobs/{job['id']}/batches/{batch['id']}/rollback"
    assert env.client.post(url, json={"confirm": True}, headers=headers).status_code == 503
    assert env.client.get(f"{url}/report", headers=headers).json()["status"] == "failed"
    env.dispatcher.fail = False
    # A failed request does not block a new one.
    assert env.client.post(url, json={"confirm": True}, headers=headers).status_code == 202


# ----- schedules ------------------------------------------------------------------------


def _schedule(env: Env, job_id: str, headers: dict[str, str], **body: Any) -> Any:
    return env.client.post(f"{API}/jobs/{job_id}/schedules", json=body, headers=headers)


def test_schedules_are_validated_listed_and_deleted(env: Env) -> None:
    headers = env.headers()
    job = create_job(env, headers)
    cron = _schedule(
        env, job["id"], headers, kind="cron", action="delta", expr="0 22 * * *", tz="Europe/Berlin"
    )
    assert cron.status_code == 201, cron.text
    out = cron.json()
    next_run = datetime.fromisoformat(out["next_run_at"])
    if next_run.tzinfo is None:  # SQLite drops the offset; stored times are UTC
        next_run = next_run.replace(tzinfo=UTC)
    local = next_run.astimezone(ZoneInfo("Europe/Berlin"))
    assert (local.hour, local.minute) == (22, 0)
    assert next_run > datetime.now(UTC) and next_run - datetime.now(UTC) <= timedelta(days=1)

    window = _schedule(
        env, job["id"], headers, kind="window", expr="1-5", tz="America/New_York",
        window_start="20:00", window_end="06:00",
    )  # fmt: skip
    assert window.status_code == 201, window.text
    at = _schedule(env, job["id"], headers, kind="at", expr="2099-01-01T09:30", tz="UTC")
    assert at.json()["next_run_at"].startswith("2099-01-01T09:30")

    cases = [
        ({"kind": "cron", "expr": "61 * * * *"}, "expr"),
        ({"kind": "cron", "expr": "0 22 * * *", "tz": "Mars/Base"}, "tz"),
        ({"kind": "window", "expr": "*"}, "window_start"),
        ({"kind": "window", "expr": "*", "window_start": "08:00", "window_end": "08:00"},
         "window_end"),
        ({"kind": "cron", "expr": "* * * * *", "window_start": "08:00"}, "window_start"),
        ({"kind": "at", "expr": "2099-01-01T09:30+02:00"}, "expr"),
    ]  # fmt: skip
    for body, field in cases:
        bad = _schedule(env, job["id"], headers, **body)
        assert bad.status_code == 422, body
        assert bad.json()["code"] == "SCHEDULE_INVALID" and bad.json()["details"]["field"] == field
    assert _schedule(env, job["id"], headers, kind="hourly", expr="x").status_code == 422

    listed = env.client.get(f"{API}/jobs/{job['id']}/schedules", headers=headers).json()
    assert sorted(s["kind"] for s in listed) == ["at", "cron", "window"]
    url = f"{API}/jobs/{job['id']}/schedules/{out['id']}"
    assert env.client.delete(url, headers=headers).status_code == 204
    assert env.client.delete(url, headers=headers).json()["code"] == "SCHEDULE_NOT_FOUND"
    assert _actions(env).count("schedule.created") == 3
    assert _actions(env)[-1] == "schedule.deleted"


def test_throughput_reports_the_limit_and_concurrency_changes(env: Env) -> None:
    headers = env.headers(Role.VIEWER)
    job = create_job(env, env.headers())
    job_id = uuid.UUID(job["id"])
    t0 = datetime(2026, 3, 1, 12, tzinfo=UTC)
    with Session(env.engine) as session:
        for n, (old, new, trigger) in enumerate([(8, 4, "rate_limit"), (4, 5, "quiet")]):
            session.add(
                ConcurrencyEvent(
                    tenant_id=DEFAULT_TENANT_ID,
                    ts=t0 + timedelta(seconds=10 * n),
                    job_id=job_id,
                    connector_account=job["dest_conn"],
                    old=old,
                    new=new,
                    trigger=trigger,
                )
            )
        session.commit()
    url = f"{API}/jobs/{job['id']}/throughput"
    body = env.client.get(url, headers=headers).json()
    assert body["current_limit"] == 8 and body["in_progress"] == 0
    assert [(e["old"], e["new"], e["trigger"]) for e in body["events"]] == [
        (8, 4, "rate_limit"),
        (4, 5, "quiet"),
    ]
    env.store.set_limit(job_id, 5)
    assert env.client.get(url, headers=headers).json()["current_limit"] == 5
    assert len(env.client.get(f"{url}?limit=1", headers=headers).json()["events"]) == 1
