"""Opt-in OTLP export. Never record request bodies, credentials or Celery arguments."""

import os

from fastapi import FastAPI

from ocm.tracing import provider


def instrument_api(app: FastAPI) -> None:
    if not os.environ.get("OTEL_EXPORTER_OTLP_ENDPOINT"):
        return
    from opentelemetry.instrumentation.celery import CeleryInstrumentor
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    tracer = provider("ocm-api")
    FastAPIInstrumentor.instrument_app(
        app, tracer_provider=tracer, excluded_urls="/healthz,/readyz,/metrics"
    )
    celery = CeleryInstrumentor()  # type: ignore[no-untyped-call]
    if not celery.is_instrumented_by_opentelemetry:
        celery.instrument(tracer_provider=tracer)
