"""Queue isolation and tracing can be enabled independently of the Compose defaults."""

from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from ocm import telemetry
from ocm.celery_app import create_celery_app
from ocm.config import get_settings


def test_worker_queues(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "split_queues", True)
    monkeypatch.setattr("ocm.compliance.residency._region_of", lambda *args: None)
    app = create_celery_app()
    try:
        for task, queue in [
            ("engine.database_delta", "database"),
            ("mail.mail_pass", "mail"),
            ("chat.chat_pass", "chat"),
            ("engine.transfer_item", "files"),
            ("engine.dispatch", "celery"),
        ]:
            route = app.amqp.router.route({}, "ocm." + task, args=("sample",), kwargs={})
            assert route["queue"].name == queue
    finally:
        app.close()


def test_export_spans(monkeypatch: pytest.MonkeyPatch) -> None:
    sdk = pytest.importorskip("opentelemetry.sdk.trace")
    exporter = pytest.importorskip("opentelemetry.sdk.trace.export")
    memory = pytest.importorskip("opentelemetry.sdk.trace.export.in_memory_span_exporter")
    instrumentation = pytest.importorskip("opentelemetry.instrumentation.celery")
    tracer = sdk.TracerProvider()
    target = memory.InMemorySpanExporter()
    tracer.add_span_processor(exporter.SimpleSpanProcessor(target))
    monkeypatch.setenv("OTEL_EXPORTER_OTLP_ENDPOINT", "http://localhost:4318")
    monkeypatch.setattr(telemetry, "provider", lambda name: tracer)
    app = FastAPI()

    @app.post("/example")
    def example(request: dict[str, Any]) -> dict[str, bool]:
        return {"accepted": bool(request)}

    try:
        telemetry.instrument_api(app)
        with TestClient(app) as client:
            assert client.post("/example", json={"body": "private-case-84"}).status_code == 200
        spans = target.get_finished_spans()
        assert any(s.name == "POST /example" for s in spans)
        assert all("private-case-84" not in str(s.attributes) for s in spans)
    finally:
        instrumentation.CeleryInstrumentor().uninstrument()
        tracer.shutdown()
