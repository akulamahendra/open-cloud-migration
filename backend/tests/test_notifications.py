"""Notifications on job completion and failure (task 19.5, Req 12.7), the job-finished hook
(Req 13.1, 25.4), and the TLS 1.2 minimum of platform HTTP clients (Req 14.3)."""

from __future__ import annotations

import json
import ssl
import uuid
from datetime import UTC, datetime, timedelta
from email.message import EmailMessage
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.compliance import residency
from ocm.compliance.tls import MINIMUM_TLS_VERSION, http_client, tls_context
from ocm.db import DEFAULT_TENANT_ID, AuditEntry
from ocm.db.compliance import CostEstimate, ValidationRun
from ocm.db.models import (
    ConnectorInstance,
    ItemStatus,
    JobKind,
    JobStatus,
    MigrationItem,
    MigrationJob,
)
from ocm.reports.notifier import (
    EVENT_HEADER,
    SIGNATURE_HEADER,
    TIMESTAMP_HEADER,
    JobEvent,
    Notifier,
    NotifierConfig,
    verify_webhook,
)
from ocm.reports.tasks import run_job_finished
from tests.engine_harness import memory_engine

EVENT = JobEvent(
    event="job.completed",
    tenant_id=str(DEFAULT_TENANT_ID),
    job_id="11111111-2222-3333-4444-555555555555",
    status="completed",
    counts={"done": 3, "failed": 1},
    bytes_done=300,
    bytes_total=400,
    occurred_at="2026-06-01T12:00:00+00:00",
)


class FakeSmtp:
    def __init__(self, fail: bool = False) -> None:
        self.sent: list[EmailMessage] = []
        self.quit_called = False
        self.fail = fail

    def send_message(self, msg: EmailMessage) -> object:
        if self.fail:
            raise OSError("connection refused")
        self.sent.append(msg)
        return {}

    def quit(self) -> object:
        self.quit_called = True
        return None


def test_webhook_is_signed_with_the_shared_secret() -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(204)

    config = NotifierConfig(
        webhook_enabled=True,
        webhook_url="https://hooks.example/ocm",
        webhook_secret="s3cret",  # noqa: S106
    )
    http = httpx.Client(transport=httpx.MockTransport(handler))
    deliveries = Notifier(config, http=http, clock=lambda: 1_700_000_000).notify(EVENT)
    assert [(d.channel, d.ok) for d in deliveries] == [("webhook", True)]
    (request,) = seen
    assert request.method == "POST" and str(request.url) == "https://hooks.example/ocm"
    assert request.headers[EVENT_HEADER] == "job.completed"
    assert request.headers[TIMESTAMP_HEADER] == "1700000000"
    body = request.content
    assert json.loads(body)["counts"] == {"done": 3, "failed": 1}
    assert verify_webhook("s3cret", 1_700_000_000, body, request.headers[SIGNATURE_HEADER])
    assert not verify_webhook("wrong", 1_700_000_000, body, request.headers[SIGNATURE_HEADER])
    assert b"s3cret" not in body


def test_webhook_without_a_secret_is_unsigned_and_failures_are_reported() -> None:
    config = NotifierConfig(webhook_enabled=True, webhook_url="https://hooks.example/x")
    ok = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    notifier = Notifier(config, http=ok)
    assert SIGNATURE_HEADER not in notifier.headers(EVENT, EVENT.body())
    failing = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
    (delivery,) = Notifier(config, http=failing).notify(EVENT)
    assert not delivery.ok and delivery.error == "HTTP 500"

    def boom(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    down = httpx.Client(transport=httpx.MockTransport(boom))
    (delivery,) = Notifier(config, http=down).notify(EVENT)
    assert not delivery.ok and delivery.error == "ConnectError"


def test_email_goes_to_every_recipient_and_failures_do_not_raise() -> None:
    smtp = FakeSmtp()
    config = NotifierConfig(
        email_enabled=True,
        smtp_host="smtp.example",
        from_address="ocm@example.com",
        recipients=("a@example.com", "b@example.com"),
    )
    (delivery,) = Notifier(config, smtp_factory=lambda _c: smtp).notify(EVENT)
    assert delivery.ok and smtp.quit_called
    (msg,) = smtp.sent
    assert msg["To"] == "a@example.com, b@example.com"
    assert msg["From"] == "ocm@example.com"
    assert "completed" in msg["Subject"] and "done: 3" in msg.get_content()
    broken = FakeSmtp(fail=True)
    (delivery,) = Notifier(config, smtp_factory=lambda _c: broken).notify(EVENT)
    assert not delivery.ok and delivery.error == "OSError" and broken.quit_called


def test_disabled_channels_send_nothing() -> None:
    config = NotifierConfig(email_enabled=True, recipients=(), webhook_enabled=False)
    assert Notifier(config).notify(EVENT) == []


def test_config_comes_from_the_stored_settings_document() -> None:
    config = NotifierConfig.from_settings(
        {
            "notifications": {
                "email_enabled": True,
                "smtp_host": "smtp.example",
                "smtp_port": 465,
                "recipients": ["a@example.com"],
                "webhook_enabled": True,
                "webhook_url": "https://hooks.example/",
                "webhook_secret": "whsec-test-value",
            }
        }
    )
    assert config.smtp_port == 465 and config.recipients == ("a@example.com",)
    assert config.webhook_secret == "whsec-test-value"  # noqa: S105
    assert "whsec-test-value" not in repr(config)
    assert NotifierConfig.from_settings(None) == NotifierConfig()


# ----- job-finished hook ------------------------------------------------------------------


def _finished_job(session: Session, status: JobStatus, **options: object) -> MigrationJob:
    conns = [
        ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=f"c-{uuid.uuid4()}", type="fake")
        for _ in range(2)
    ]
    session.add_all(conns)
    session.flush()
    started = datetime(2026, 6, 1, tzinfo=UTC)
    job = MigrationJob(
        tenant_id=DEFAULT_TENANT_ID,
        kind=JobKind.STORAGE,
        source_conn=conns[0].id,
        dest_conn=conns[1].id,
        status=status,
        concurrency_max=4,
        started_at=started,
        finished_at=started + timedelta(minutes=30),
        options_json=dict(options),
    )
    session.add(job)
    session.flush()
    session.add(
        MigrationItem(
            tenant_id=DEFAULT_TENANT_ID,
            job_id=job.id,
            source_id="a",
            source_path="/a",
            type="file",
            size=2 * 10**9,
            status=ItemStatus.DONE,
        )
    )
    session.add(
        CostEstimate(
            tenant_id=DEFAULT_TENANT_ID,
            job_id=job.id,
            inputs_json={"egress_billed": True},
            duration_s=1000.0,
            compute_hours=1.0,
            egress_bytes=2 * 10**9,
            compute_price=1.0,
            egress_price=0.1,
            cost=1.2,
            created_by="t",
        )
    )
    session.commit()
    return job


@pytest.mark.parametrize(
    ("status", "event"), [(JobStatus.COMPLETED, "job.completed"), (JobStatus.FAILED, "job.failed")]
)
def test_job_finished_notifies_records_actuals_and_validates(status: JobStatus, event: str) -> None:
    engine = memory_engine()
    with Session(engine) as session:
        job_id = _finished_job(session, status).id
    sent: list[JobEvent] = []
    started: list[uuid.UUID] = []

    class Recorder(Notifier):
        def notify(self, ev: JobEvent) -> list:  # type: ignore[type-arg]
            sent.append(ev)
            return super().notify(ev)

    config = NotifierConfig(webhook_enabled=True, webhook_url="https://hooks.example/")
    http = httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(200)))
    result = run_job_finished(
        job_id,
        lambda: Session(engine, expire_on_commit=False),
        notifier_factory=lambda _s, _t: Recorder(config, http=http),
        start_validation=started.append,
    )
    assert result["event"] == event and result["channels"] == {"webhook": True}
    (ev,) = sent
    assert ev.job_id == str(job_id) and ev.status == status.value and ev.bytes_done == 2 * 10**9
    with Session(engine) as session:
        estimate = session.scalar(select(CostEstimate).where(CostEstimate.job_id == job_id))
        assert estimate is not None
        assert estimate.actual_duration_s == 1800.0
        assert estimate.actual_compute_hours == pytest.approx(2.0)  # 0.5 h x 4 workers
        assert estimate.actual_egress_bytes == 2 * 10**9
        assert estimate.actual_cost == pytest.approx(2.0 * 1.0 + 2 * 0.1)
        runs = session.scalars(select(ValidationRun).where(ValidationRun.job_id == job_id)).all()
        actions = session.scalars(select(AuditEntry.action)).all()
    assert "notification.sent" in actions
    if status is JobStatus.COMPLETED:
        assert [r.id for r in runs] == started and "validation.requested" in actions
    else:
        assert runs == [] and started == []
    engine.dispose()


def test_job_finished_skips_running_jobs_and_survives_a_broken_notifier() -> None:
    engine = memory_engine()
    with Session(engine) as session:
        running = _finished_job(session, JobStatus.RUNNING).id
        done = _finished_job(session, JobStatus.COMPLETED, validation={"on_complete": False}).id
    factory = lambda: Session(engine, expire_on_commit=False)  # noqa: E731

    def broken(_s: Session, _t: uuid.UUID) -> Notifier:
        raise RuntimeError("no KEK")

    assert run_job_finished(running, factory, notifier_factory=broken) == {"skipped": "running"}
    result = run_job_finished(done, factory, notifier_factory=broken)
    assert result["channels"] == {} and result["validation_id"] is None
    engine.dispose()


# ----- TLS minimum (Req 14.3) -------------------------------------------------------------


def test_platform_clients_require_tls_1_2() -> None:
    assert tls_context().minimum_version == ssl.TLSVersion.TLSv1_2 == MINIMUM_TLS_VERSION
    assert tls_context().verify_mode == ssl.CERT_REQUIRED
    with http_client() as client:
        assert isinstance(client, httpx.Client)


def test_every_connector_http_client_sets_the_tls_minimum() -> None:
    import importlib

    for name in ("box", "dropbox", "egnyte", "google_drive", "onedrive", "sharefile"):
        module = importlib.import_module(f"ocm.connectors.{name}")
        assert module.tls_context().minimum_version >= ssl.TLSVersion.TLSv1_2, name
    src = Path(__file__).resolve().parents[1] / "src" / "ocm"
    for path in src.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for line_no, line in enumerate(text.splitlines(), 1):
            if "httpx.AsyncClient(" in line or "httpx.Client(" in line:
                window = "\n".join(text.splitlines()[max(line_no - 4, 0) : line_no + 8])
                assert "verify" in window or "transport" in window, (
                    f"{path.name}:{line_no} builds an httpx client without a TLS context"
                )


# ----- Celery residency routing -----------------------------------------------------------


def test_engine_tasks_of_a_routed_job_go_to_its_region_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    regions = {"job-1": "eu-west", "item-1": "eu-west"}
    monkeypatch.setattr(residency, "_region_of", lambda _name, ref: regions.get(ref))
    route = residency.route_engine_task
    assert route("ocm.engine.dispatch", ["job-1"], {}, {}) == {"queue": "q.eu-west"}
    assert route("ocm.engine.transfer_item", ["item-1", 1], {}, {}) == {"queue": "q.eu-west"}
    assert route("ocm.engine.dispatch", ["other"], {}, {}) is None
    assert route("ocm.backup.run", [], {}, {}) is None

    def fail(_name: str, _ref: str) -> str:
        raise RuntimeError("db down")

    monkeypatch.setattr(residency, "_region_of", fail)
    with pytest.raises(RuntimeError, match="task residency"):
        route("ocm.engine.dispatch", ["job-1"], {}, {})
