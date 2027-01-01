"""Prometheus metrics served at ``/metrics`` (Req 27.10).

Each app gets its own registry, so building the app twice (tests, reloads) never
registers a metric twice. HTTP metrics are labelled with the route template
(``/jobs/{job_id}``), not the raw path, so IDs never become label values.
"""

from __future__ import annotations

import time
from collections.abc import Awaitable, Callable
from typing import Final

from fastapi import FastAPI, Request, Response
from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Gauge,
    Histogram,
    Info,
    PlatformCollector,
    ProcessCollector,
    generate_latest,
)

from ocm import __version__
from ocm.auth.registry import public

__all__ = ["METRICS_PATH", "PlatformMetrics", "install_metrics"]

METRICS_PATH: Final = "/metrics"
UNMATCHED_ROUTE: Final = "unmatched"


class PlatformMetrics:
    def __init__(self) -> None:
        self.registry = CollectorRegistry()
        ProcessCollector(registry=self.registry)
        PlatformCollector(registry=self.registry)
        Info("ocm_build", "Platform build information", registry=self.registry).info(
            {"version": __version__}
        )
        self.http_requests = Counter(
            "ocm_http_requests",
            "HTTP requests handled by the API",
            ["method", "route", "status"],
            registry=self.registry,
        )
        self.http_duration = Histogram(
            "ocm_http_request_duration_seconds",
            "HTTP request handling time",
            ["method", "route"],
            registry=self.registry,
        )
        self.ready = Gauge(
            "ocm_ready", "1 when the last /readyz check passed, else 0", registry=self.registry
        )

    def set_ready(self, ready: bool) -> None:
        self.ready.set(1 if ready else 0)

    def observe(self, method: str, route: str, status: int, seconds: float) -> None:
        self.http_requests.labels(method, route, str(status)).inc()
        self.http_duration.labels(method, route).observe(seconds)

    def render(self) -> bytes:
        return generate_latest(self.registry)


def install_metrics(app: FastAPI) -> PlatformMetrics:
    """Add ``GET /metrics`` and the HTTP request middleware; returns the metrics."""
    metrics = PlatformMetrics()
    app.state.metrics = metrics

    @app.middleware("http")
    async def record_request(
        request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        start = time.perf_counter()
        status = 500
        try:
            response = await call_next(request)
            status = response.status_code
            return response
        finally:
            route = request.scope.get("route")
            template = getattr(route, "path", None) or UNMATCHED_ROUTE
            metrics.observe(request.method, template, status, time.perf_counter() - start)

    @app.get(METRICS_PATH, tags=["health"], dependencies=[public()], include_in_schema=False)
    def metrics_endpoint() -> Response:
        return Response(metrics.render(), media_type=CONTENT_TYPE_LATEST)

    return metrics
