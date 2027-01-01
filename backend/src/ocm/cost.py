"""Cost_Estimator (Req 25.2-25.4; design: Phase 6 ``Cost_Estimator``).

Inputs: the bytes and item count to migrate, the source provider's throughput per worker
(bytes/s and items/s, from completed jobs of the same provider or defaults), the worker
count, and the Throughput_Controller maximum. Arithmetic::

    effective_workers = max(1, min(workers, throughput_max))
    duration_s        = max(bytes / bytes_per_s, items / items_per_s) / effective_workers
    compute_hours     = duration_s / 3600 * effective_workers
    egress_bytes      = bytes when the source bills egress, else 0
    cost              = compute_hours * compute_price + egress_bytes / 1e9 * egress_price

``cost`` is reported only when both unit prices are given (Req 25.3). Egress is counted in
decimal gigabytes (10^9 bytes), as cloud providers bill it.

:func:`actuals_for` computes the same quantities for a finished job from its recorded start
and end times and the bytes it transferred (Req 25.4).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ocm.db.compliance import CostEstimate
from ocm.db.models import ConnectorInstance, ItemStatus, JobStatus, MigrationItem, MigrationJob

__all__ = [
    "DEFAULT_BYTES_PER_SECOND",
    "DEFAULT_ITEMS_PER_SECOND",
    "GB",
    "Actuals",
    "CostEstimator",
    "Estimate",
    "EstimateInputs",
    "Throughput",
    "actuals_for",
    "historical_throughput",
    "record_actuals",
]

GB: Final = 1_000_000_000
DEFAULT_BYTES_PER_SECOND: Final = 10_000_000.0  # per worker; a conservative SaaS API rate
DEFAULT_ITEMS_PER_SECOND: Final = 5.0


@dataclass(frozen=True, slots=True)
class Throughput:
    """Per-worker throughput of one provider."""

    bytes_per_s: float = DEFAULT_BYTES_PER_SECOND
    items_per_s: float = DEFAULT_ITEMS_PER_SECOND
    source: str = "default"  # "default" or "history"

    def __post_init__(self) -> None:
        if self.bytes_per_s <= 0 or self.items_per_s <= 0:
            raise ValueError("throughput must be positive")


@dataclass(frozen=True, slots=True)
class EstimateInputs:
    total_bytes: int
    total_items: int
    workers: int
    throughput_max: int
    throughput: Throughput = Throughput()
    egress_billed: bool = True
    compute_price: float | None = None  # per worker hour
    egress_price: float | None = None  # per GB
    currency: str | None = None

    def __post_init__(self) -> None:
        if self.total_bytes < 0 or self.total_items < 0:
            raise ValueError("plan size must not be negative")
        if self.workers < 1 or self.throughput_max < 1:
            raise ValueError("workers and throughput_max must be at least 1")
        for price in (self.compute_price, self.egress_price):
            if price is not None and price < 0:
                raise ValueError("unit prices must not be negative")


@dataclass(frozen=True, slots=True)
class Estimate:
    duration_s: float
    compute_hours: float
    egress_bytes: int
    effective_workers: int
    cost: float | None
    currency: str | None


def cost_of(
    compute_hours: float,
    egress_bytes: int,
    compute_price: float | None,
    egress_price: float | None,
) -> float | None:
    if compute_price is None or egress_price is None:
        return None
    return compute_hours * compute_price + egress_bytes / GB * egress_price


class CostEstimator:
    """Pure arithmetic of the module docstring."""

    def estimate(self, inputs: EstimateInputs) -> Estimate:
        workers = max(1, min(inputs.workers, inputs.throughput_max))
        per_worker_s = max(
            inputs.total_bytes / inputs.throughput.bytes_per_s,
            inputs.total_items / inputs.throughput.items_per_s,
        )
        duration_s = per_worker_s / workers
        compute_hours = duration_s / 3600 * workers
        egress = inputs.total_bytes if inputs.egress_billed else 0
        return Estimate(
            duration_s=duration_s,
            compute_hours=compute_hours,
            egress_bytes=egress,
            effective_workers=workers,
            cost=cost_of(compute_hours, egress, inputs.compute_price, inputs.egress_price),
            currency=inputs.currency,
        )


@dataclass(frozen=True, slots=True)
class Actuals:
    duration_s: float
    compute_hours: float
    egress_bytes: int


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def actuals_for(session: Session, job: MigrationJob, *, now: datetime | None = None) -> Actuals:
    """Duration from ``started_at`` to ``finished_at`` (or now), worker hours at the job's
    concurrency limit, and the bytes of transferred items."""
    done_bytes = session.scalar(
        select(func.coalesce(func.sum(MigrationItem.size), 0)).where(
            MigrationItem.job_id == job.id, MigrationItem.status == ItemStatus.DONE
        )
    )
    if job.started_at is None:
        duration = 0.0
    else:
        end = _aware(job.finished_at or now or datetime.now(UTC))
        duration = max((end - _aware(job.started_at)).total_seconds(), 0.0)
    workers = max(job.concurrency_max, 1)
    return Actuals(duration, duration / 3600 * workers, int(done_bytes or 0))


def historical_throughput(session: Session, connector_type: str) -> Throughput:
    """Per-worker throughput of completed jobs whose source is ``connector_type``."""
    rows = session.execute(
        select(
            MigrationJob.id,
            MigrationJob.started_at,
            MigrationJob.finished_at,
            MigrationJob.concurrency_max,
        )
        .join(ConnectorInstance, ConnectorInstance.id == MigrationJob.source_conn)
        .where(
            ConnectorInstance.type == connector_type,
            MigrationJob.status == JobStatus.COMPLETED,
            MigrationJob.started_at.is_not(None),
            MigrationJob.finished_at.is_not(None),
        )
        .order_by(MigrationJob.finished_at.desc())
        .limit(20)
    ).all()
    worker_seconds = 0.0
    job_ids = []
    for job_id, started, finished, workers in rows:
        if started is None or finished is None:
            continue
        seconds = (_aware(finished) - _aware(started)).total_seconds()
        if seconds > 0:
            worker_seconds += seconds * max(workers, 1)
            job_ids.append(job_id)
    if not job_ids or worker_seconds <= 0:
        return Throughput()
    total_bytes, total_items = session.execute(
        select(func.coalesce(func.sum(MigrationItem.size), 0), func.count()).where(
            MigrationItem.job_id.in_(job_ids), MigrationItem.status == ItemStatus.DONE
        )
    ).one()
    if not total_items or not total_bytes:
        return Throughput()
    return Throughput(
        bytes_per_s=float(total_bytes) / worker_seconds,
        items_per_s=float(total_items) / worker_seconds,
        source="history",
    )


def record_actuals(session: Session, job: MigrationJob) -> CostEstimate | None:
    """Store actual duration, compute hours, and egress on the job's latest estimate."""
    estimate = session.scalar(
        select(CostEstimate)
        .where(CostEstimate.job_id == job.id)
        .order_by(CostEstimate.created_at.desc(), CostEstimate.id.desc())
        .limit(1)
    )
    if estimate is None:
        return None
    actual = actuals_for(session, job)
    egress = actual.egress_bytes if estimate.inputs_json.get("egress_billed", True) else 0
    estimate.actual_duration_s = actual.duration_s
    estimate.actual_compute_hours = actual.compute_hours
    estimate.actual_egress_bytes = egress
    estimate.actual_cost = cost_of(
        actual.compute_hours, egress, estimate.compute_price, estimate.egress_price
    )
    estimate.actual_recorded_at = datetime.now(UTC)
    return estimate
