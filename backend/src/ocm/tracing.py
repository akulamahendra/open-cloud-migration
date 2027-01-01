from functools import lru_cache
from typing import Any


@lru_cache
def provider(service: str) -> Any:
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    tracer = TracerProvider(resource=Resource.create({"service.name": service}))
    tracer.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    return tracer
