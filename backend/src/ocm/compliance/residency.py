"""Residency routing of jobs to region-labeled workers (Req 14.1; design: Compliance).

Workers start with a region label (``OCM_WORKER_REGION``) and then also consume the queue
``q.<region>`` (see :mod:`ocm.celery_app`). :class:`JobRouter` picks the queue for a job:

- no Residency_Policy: no restriction; the job uses the default queue (``region`` NULL);
- with a policy: the first permitted region, in policy order, that has a live worker. When
  no permitted region has a worker the job is refused and set to ``blocked_residency``.

:func:`assign_region` applies the decision to a job row; the run endpoint and the Scheduler
call it before a job starts. :func:`route_engine_task` is a Celery ``task_routes`` router
that sends every engine task of a routed job to its region queue, so items never run on a
worker outside the permitted regions.

Region labels are lowercase letters, digits, and ``-`` (e.g. ``eu-west``), at most 64
characters.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.db.compliance import ResidencyPolicy
from ocm.db.models import MigrationItem, MigrationJob

__all__ = [
    "QUEUE_PREFIX",
    "REGION_PATTERN",
    "CeleryWorkerRegistry",
    "JobRouter",
    "RouteDecision",
    "StaticWorkerRegistry",
    "WorkerRegistry",
    "allowed_regions",
    "assign_region",
    "queue_for",
    "regions_from_queues",
    "route_engine_task",
    "valid_region",
]

_log = structlog.get_logger(__name__)

QUEUE_PREFIX: Final = "q."
REGION_PATTERN: Final = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?")


def valid_region(region: str) -> bool:
    return REGION_PATTERN.fullmatch(region) is not None


def queue_for(region: str) -> str:
    return f"{QUEUE_PREFIX}{region}"


def regions_from_queues(queue_names: Iterable[str]) -> frozenset[str]:
    """Regions of ``q.<region>`` queue names; other queues are ignored."""
    regions = set()
    for name in queue_names:
        if name.startswith(QUEUE_PREFIX):
            region = name.removeprefix(QUEUE_PREFIX)
            if valid_region(region):
                regions.add(region)
    return frozenset(regions)


class WorkerRegistry(Protocol):
    """Regions that currently have at least one live worker."""

    def regions(self) -> frozenset[str]: ...


@dataclass(frozen=True, slots=True)
class StaticWorkerRegistry:
    """A fixed region set (tests, and installs that pin worker regions in configuration)."""

    available: frozenset[str] = frozenset()

    def regions(self) -> frozenset[str]:
        return self.available


class CeleryWorkerRegistry:
    """Asks the running workers which ``q.<region>`` queues they consume."""

    def __init__(self, timeout: float = 1.0) -> None:
        self._timeout = timeout

    def regions(self) -> frozenset[str]:
        from ocm.celery_app import celery_app

        try:
            replies = celery_app.control.inspect(timeout=self._timeout).active_queues() or {}
        except Exception as exc:  # broker down: no worker is known to be live
            _log.warning("worker_inspect_failed", error=type(exc).__name__)
            return frozenset()
        names = [
            str(queue.get("name", ""))
            for queues in replies.values()
            for queue in queues or []
            if isinstance(queue, Mapping)
        ]
        return regions_from_queues(names)


@dataclass(frozen=True, slots=True)
class RouteDecision:
    """``region`` None with ``blocked`` False means "no policy, default queue"."""

    region: str | None
    blocked: bool = False
    allowed: tuple[str, ...] = ()

    @property
    def queue(self) -> str | None:
        return None if self.region is None else queue_for(self.region)


class JobRouter:
    """Pure routing rule (module docstring)."""

    def route(self, allowed: Sequence[str] | None, worker_regions: frozenset[str]) -> RouteDecision:
        if allowed is None:
            return RouteDecision(None)
        for region in allowed:
            if region in worker_regions:
                return RouteDecision(region, allowed=tuple(allowed))
        return RouteDecision(None, blocked=True, allowed=tuple(allowed))


def allowed_regions(session: Session, tenant_id: uuid.UUID) -> list[str] | None:
    """The Tenant's permitted regions, or ``None`` when it has no Residency_Policy."""
    policy = session.scalar(select(ResidencyPolicy).where(ResidencyPolicy.tenant_id == tenant_id))
    return None if policy is None else list(policy.allowed_regions)


def assign_region(
    session: Session,
    job: MigrationJob,
    registry: WorkerRegistry,
) -> RouteDecision:
    """Route ``job`` and store the region on it (not committed).

    The registry is consulted only when the Tenant has a policy. A blocked decision leaves
    ``job.region`` unchanged; the caller sets the ``blocked_residency`` status.
    """
    allowed = allowed_regions(session, job.tenant_id)
    if allowed is None:
        job.region = None
        return RouteDecision(None)
    decision = JobRouter().route(allowed, registry.regions())
    if not decision.blocked:
        job.region = decision.region
    return decision


# ----- Celery task routing ------------------------------------------------------------

# Engine task name -> how its first argument identifies the job.
_JOB_ARG_TASKS: Final = frozenset(
    {
        "ocm.engine.enumerate_job",
        "ocm.engine.database_snapshot",
        "ocm.engine.database_delta",
        "ocm.mail.mail_pass",
        "ocm.chat.chat_pass",
        "ocm.engine.dispatch",
        "ocm.engine.delta_pass",
        "ocm.engine.validate_job",
        "ocm.reports.job_finished",
    }
)
_ITEM_ARG_TASKS: Final = frozenset({"ocm.engine.transfer_item"})


def _region_of(task_name: str, ref: str) -> str | None:
    from ocm.db.session import get_engine

    try:
        key = uuid.UUID(ref)
    except ValueError:
        return None
    with Session(get_engine()) as session:
        if task_name in _ITEM_ARG_TASKS:
            stmt = (
                select(MigrationJob.region)
                .join(MigrationItem, MigrationItem.job_id == MigrationJob.id)
                .where(MigrationItem.id == key)
            )
        else:
            stmt = select(MigrationJob.region).where(MigrationJob.id == key)
        return session.scalar(stmt)


def route_engine_task(
    name: str,
    args: Sequence[Any],
    kwargs: Mapping[str, Any],
    options: Mapping[str, Any],
    task: object = None,
    **_: Any,
) -> dict[str, str] | None:
    """Celery router: engine tasks of a job with a region go to ``q.<region>``."""
    if name not in _JOB_ARG_TASKS | _ITEM_ARG_TASKS or not args:
        return None
    try:
        region = _region_of(name, str(args[0]))
    except Exception as exc:  # Unknown residency must never fall through to the default queue.
        _log.warning("region_lookup_failed", task=name, error=type(exc).__name__)
        raise RuntimeError("Unable to determine task residency") from exc
    return None if region is None else {"queue": queue_for(region)}
