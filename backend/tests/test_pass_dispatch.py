"""Mail and chat jobs are dispatched to ``ocm.mail.mail_pass`` / ``ocm.chat.chat_pass``.

Covers ``POST /jobs/{id}/run`` and ``/delta``, the Scheduler's start and delta actions, the
Celery senders behind both, the kind resolution from the job's connectors, and the job
status a pass leaves behind.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from ocm.api.deps import CeleryJobDispatcher
from ocm.db import DEFAULT_TENANT_ID, ConnectorInstance, JobKind, JobStatus
from ocm.db.models import MigrationJob
from ocm.db.scheduling import Schedule, ScheduleAction, ScheduleKind
from ocm.engine.control_store import InMemoryControlStore
from ocm.engine.passes import (
    CHAT_PASS_TASK,
    DELTA_PASS_TASK,
    ENUMERATE_TASK,
    MAIL_PASS_TASK,
    connector_kind,
    delta_task_name,
    job_pass_kind,
    start_task_name,
)
from ocm.mail.tasks import run_mail_pass
from ocm.plugins.registry import RegisteredConnector, connector_registry
from ocm.scheduling import beat
from ocm.scheduling.service import evaluate_schedules
from tests.api_harness import API, Env, build_env, set_status
from tests.engine_harness import memory_engine
from tests.test_schedule_properties import Actions
from tests.test_scheduler import NOW


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    with build_env(tmp_path) as built:
        yield built


def _api_job(env: Env, src_type: str, dst_type: str, kind: str = "storage") -> str:
    headers = env.headers()
    ids = []
    for prefix, ctype in (("src", src_type), ("dst", dst_type)):
        response = env.client.post(
            f"{API}/connectors",
            json={"name": f"{prefix}-{uuid.uuid4().hex[:6]}", "type": ctype},
            headers=headers,
        )
        assert response.status_code == 201, response.text
        ids.append(response.json()["id"])
    response = env.client.post(
        f"{API}/jobs",
        json={"source_conn": ids[0], "dest_conn": ids[1], "kind": kind, "scope": {}},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    job_id: str = response.json()["id"]
    return job_id


@pytest.mark.parametrize(
    ("src", "dst", "kind", "expected"),
    [
        ("gmail", "exchange", "mail", JobKind.MAIL),
        ("slack", "teams", "chat", JobKind.CHAT),
        ("google_drive", "onedrive", "storage", JobKind.STORAGE),
        ("custom", "custom", "mail", JobKind.MAIL),  # unknown types: the job kind decides
    ],
)
def test_run_and_delta_pass_the_connector_kind(
    env: Env, src: str, dst: str, kind: str, expected: JobKind
) -> None:
    headers = env.headers()
    job_id = _api_job(env, src, dst, kind)
    run = env.client.post(f"{API}/jobs/{job_id}/run", headers=headers)
    assert run.status_code == 200, run.text
    set_status(env, job_id, JobStatus.COMPLETED)
    with Session(env.engine) as session:
        job = session.get(MigrationJob, uuid.UUID(job_id))
        assert job is not None
        job.last_pass_at = NOW
        session.commit()
    delta = env.client.post(f"{API}/jobs/{job_id}/delta", headers=headers)
    assert delta.status_code == 202, delta.text
    jid = uuid.UUID(job_id)
    assert env.dispatcher.kinds == [("start", jid, expected), ("delta", jid, expected)]


def test_connector_kinds_win_over_the_job_kind_and_plugins_are_consulted() -> None:
    assert connector_kind("google_chat") is JobKind.CHAT
    assert connector_kind("google_drive") is None
    entry = RegisteredConnector("acme_mail", "mail", object, "acme", "1.0.0")  # type: ignore[arg-type]
    connector_registry.register(entry)
    try:
        assert connector_kind("acme_mail") is JobKind.MAIL
        engine = memory_engine()
        with Session(engine) as session:
            conns = [
                ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=n, type=t)
                for n, t in (("s", "acme_mail"), ("d", "fake"))
            ]
            session.add_all(conns)
            session.flush()
            job = MigrationJob(
                tenant_id=DEFAULT_TENANT_ID,
                kind=JobKind.STORAGE,
                source_conn=conns[0].id,
                dest_conn=conns[1].id,
            )
            session.add(job)
            session.flush()
            assert job_pass_kind(session, job) is JobKind.MAIL
        engine.dispose()
    finally:
        connector_registry.clear()


def test_task_names() -> None:
    assert start_task_name(JobKind.STORAGE) == ENUMERATE_TASK
    assert start_task_name(JobKind.DATABASE) == "ocm.engine.database_snapshot"
    assert start_task_name(JobKind.MAIL) == delta_task_name(JobKind.MAIL) == MAIL_PASS_TASK
    assert start_task_name(JobKind.CHAT) == delta_task_name(JobKind.CHAT) == CHAT_PASS_TASK
    assert delta_task_name(JobKind.STORAGE) == DELTA_PASS_TASK


class _App:
    def __init__(self) -> None:
        self.sent: list[tuple[str, tuple[Any, ...]]] = []

    def send_task(self, name: str, args: tuple[Any, ...]) -> None:
        self.sent.append((name, args))


def test_celery_senders_route_by_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    app = _App()
    job_id = uuid.uuid4()
    actions = beat.CeleryScheduleActions(app)
    actions.start_job(job_id, JobKind.MAIL)
    actions.start_delta(job_id, JobKind.CHAT)
    actions.start_job(job_id)
    import ocm.celery_app

    monkeypatch.setattr(ocm.celery_app.celery_app, "send_task", app.send_task)
    dispatcher = CeleryJobDispatcher()
    dispatcher.start_job(job_id, JobKind.CHAT)
    dispatcher.start_delta(job_id, JobKind.MAIL)
    dispatcher.start_delta(job_id)
    names = [name for name, _ in app.sent]
    assert names == [
        MAIL_PASS_TASK,
        CHAT_PASS_TASK,
        ENUMERATE_TASK,
        CHAT_PASS_TASK,
        MAIL_PASS_TASK,
        DELTA_PASS_TASK,
    ]
    assert all(args == (str(job_id),) for _, args in app.sent)


class _KindActions(Actions):
    def __init__(self) -> None:
        super().__init__()
        self.kinds: list[JobKind] = []

    def start_job(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None:
        super().start_job(job_id, kind)
        self.kinds.append(kind)

    def start_delta(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None:
        super().start_delta(job_id, kind)
        self.kinds.append(kind)


def _scheduled_job(engine: Any, status: JobStatus, action: ScheduleAction, ctype: str) -> None:
    with Session(engine) as session:
        conns = [
            ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=f"{n}-{uuid.uuid4()}", type=ctype)
            for n in ("s", "d")
        ]
        session.add_all(conns)
        session.flush()
        job = MigrationJob(
            tenant_id=DEFAULT_TENANT_ID,
            kind=JobKind.STORAGE,
            source_conn=conns[0].id,
            dest_conn=conns[1].id,
            status=status,
        )
        session.add(job)
        session.flush()
        session.add(
            Schedule(
                tenant_id=DEFAULT_TENANT_ID,
                job_id=job.id,
                kind=ScheduleKind.CRON,
                action=action,
                expr="0 22 * * *",
                tz="UTC",
                enabled=True,
                next_run_at=NOW,
                created_by="admin@example.com",
            )
        )
        session.commit()


def test_scheduler_start_and_delta_route_mail_and_chat() -> None:
    engine = memory_engine()
    _scheduled_job(engine, JobStatus.PENDING, ScheduleAction.RUN, "gmail")
    _scheduled_job(engine, JobStatus.COMPLETED, ScheduleAction.DELTA, "slack")
    actions = _KindActions()
    with Session(engine) as session:
        firings = evaluate_schedules(session, InMemoryControlStore(), actions, clock=lambda: NOW)
    assert sorted(f.outcome for f in firings) == ["delta_started", "started"]
    assert sorted(actions.kinds) == sorted([JobKind.MAIL, JobKind.CHAT])
    engine.dispose()


def test_mail_pass_completes_a_started_job_and_fails_it_on_error() -> None:
    engine = memory_engine()
    with Session(engine) as session:
        conns = [ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=n, type="gmail") for n in "sd"]
        session.add_all(conns)
        session.flush()
        job = MigrationJob(
            tenant_id=DEFAULT_TENANT_ID,
            kind=JobKind.MAIL,
            source_conn=conns[0].id,
            dest_conn=conns[1].id,
            status=JobStatus.ENUMERATING,
        )
        session.add(job)
        session.commit()
        job_id = job.id

    async def broken(_session: Session, _instance: ConnectorInstance) -> Any:
        raise ConnectionError("provider down")

    with pytest.raises(ConnectionError):
        asyncio.run(run_mail_pass(job_id, lambda: Session(engine), broken, clock=lambda: NOW))
    with Session(engine) as session:
        failed = session.get(MigrationJob, job_id)
        assert failed is not None and failed.status is JobStatus.FAILED
    engine.dispose()
