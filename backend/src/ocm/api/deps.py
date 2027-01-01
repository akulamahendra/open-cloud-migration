"""Injectable dependencies of the ``/api/v1`` routes.

Everything that reaches Celery, Redis, the Credential_Store KEK, or a second database
session goes through a dependency here, so tests replace it with
``app.dependency_overrides`` and run against SQLite without a broker or Redis.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from dataclasses import dataclass
from functools import lru_cache
from typing import Annotated, Any, Protocol

import structlog
from fastapi import Depends, Query
from sqlalchemy import Select, func, select
from sqlalchemy.orm import Session, sessionmaker

from ocm.auth.service import Principal
from ocm.compliance.residency import CeleryWorkerRegistry, WorkerRegistry
from ocm.config import get_settings
from ocm.credential_store import CredentialStore, CredentialStoreError
from ocm.db.models import JobKind, MigrationJob
from ocm.db.session import get_engine
from ocm.engine.control_store import ControlStore, RedisControlStore
from ocm.engine.passes import delta_task_name, start_task_name
from ocm.errors import AppError

__all__ = [
    "CeleryJobDispatcher",
    "ControlStoreDep",
    "CredentialStoreProvider",
    "CredentialStoreProviderDep",
    "DispatcherDep",
    "JobDispatcher",
    "PageDep",
    "PageParams",
    "ProgressSettings",
    "ProgressSettingsDep",
    "SessionFactory",
    "SessionFactoryDep",
    "WorkerRegistryDep",
    "count_rows",
    "get_control_store",
    "get_credential_store_provider",
    "get_job_dispatcher",
    "get_progress_settings",
    "get_session_factory",
    "get_worker_registry",
    "job_or_404",
]

_log = structlog.get_logger(__name__)

MAX_PAGE_SIZE = 200
DEFAULT_PAGE_SIZE = 50


# ----- task enqueuing -------------------------------------------------------------------


class JobDispatcher(Protocol):
    """Sends engine work to the workers. Called only after the request has committed."""

    def start_job(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None:
        """Start the first pass: enumerate a storage job (the dispatch sweep then claims
        items), or run one mail or chat migrator pass (``ocm.engine.passes``)."""
        ...

    def dispatch_job(self, job_id: uuid.UUID) -> None:
        """Claim pending items of the job now instead of at the next sweep."""
        ...

    def start_delta(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None:
        """Start a Delta_Pass of a completed job (Req 7.1, 15.6)."""
        ...

    def rollback_batch(self, rollback_id: uuid.UUID) -> None:
        """Execute a confirmed Batch rollback (Req 8.2)."""
        ...

    def assess_job(self, report_id: uuid.UUID) -> None:
        """Build a requested Assessment_Report (Req 11.1)."""
        ...

    def validate_job(self, run_id: uuid.UUID) -> None:
        """Run a requested post-migration validation (Req 13.1)."""
        ...

    def notify(self, job_id: uuid.UUID, event: str) -> None:
        """Send a job notification, e.g. ``job.blocked_residency`` (Req 12.7, 14.1)."""
        ...

    def saas_sync(self, connector_id: uuid.UUID, provider: str) -> None:
        """Read an admin connector's SaaS apps and licenses (Req 17.1-17.3)."""
        ...

    def offboard(self, plan_id: uuid.UUID) -> None:
        """Run the provider steps of a confirmed offboarding plan (Req 17.4)."""
        ...


class CeleryJobDispatcher:
    """Sends the engine tasks by name, so the API does not import the worker modules."""

    def start_job(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None:
        from ocm.celery_app import celery_app

        celery_app.send_task(start_task_name(kind), args=(str(job_id),))

    def dispatch_job(self, job_id: uuid.UUID) -> None:
        from ocm.celery_app import celery_app

        celery_app.send_task("ocm.engine.dispatch", args=(str(job_id),))

    def start_delta(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None:
        from ocm.celery_app import celery_app

        celery_app.send_task(delta_task_name(kind), args=(str(job_id),))

    def rollback_batch(self, rollback_id: uuid.UUID) -> None:
        from ocm.celery_app import celery_app

        celery_app.send_task("ocm.engine.rollback_batch", args=(str(rollback_id),))

    def assess_job(self, report_id: uuid.UUID) -> None:
        from ocm.celery_app import celery_app

        celery_app.send_task("ocm.reports.assess_job", args=(str(report_id),))

    def validate_job(self, run_id: uuid.UUID) -> None:
        from ocm.celery_app import celery_app

        celery_app.send_task("ocm.engine.validate_job", args=(str(run_id),))

    def notify(self, job_id: uuid.UUID, event: str) -> None:
        from ocm.celery_app import celery_app

        celery_app.send_task("ocm.reports.notify_job", args=(str(job_id), event))

    def saas_sync(self, connector_id: uuid.UUID, provider: str) -> None:
        from ocm.celery_app import celery_app

        celery_app.send_task("ocm.saas.sync", args=(str(connector_id), provider))

    def offboard(self, plan_id: uuid.UUID) -> None:
        from ocm.celery_app import celery_app

        celery_app.send_task("ocm.saas.offboard", args=(str(plan_id),))


@lru_cache
def get_job_dispatcher() -> JobDispatcher:
    return CeleryJobDispatcher()


DispatcherDep = Annotated[JobDispatcher, Depends(get_job_dispatcher)]


# ----- worker regions (Req 14.1) --------------------------------------------------------


def get_worker_registry() -> WorkerRegistry:
    return CeleryWorkerRegistry()


WorkerRegistryDep = Annotated[WorkerRegistry, Depends(get_worker_registry)]


# ----- control store --------------------------------------------------------------------


@lru_cache
def get_control_store() -> ControlStore:
    # redis-py connects lazily, so building the store does not need a reachable Redis.
    return RedisControlStore.from_url(get_settings().redis_url)


ControlStoreDep = Annotated[ControlStore, Depends(get_control_store)]


# ----- Credential_Store -----------------------------------------------------------------

CredentialStoreProvider = Callable[[], CredentialStore]


@lru_cache
def _environment_credential_store() -> CredentialStore:
    return CredentialStore.from_environment()


def _credential_store() -> CredentialStore:
    try:
        return _environment_credential_store()
    except CredentialStoreError as exc:
        # The message names the KEK sources only, never key material.
        _log.error("credential_store_unavailable", reason=str(exc))
        raise AppError(
            "CREDENTIAL_STORE_UNAVAILABLE", "errors.credential_store_unavailable", status_code=503
        ) from None


def get_credential_store_provider() -> CredentialStoreProvider:
    """Returns a provider so routes that store no secret never need the KEK."""
    return _credential_store


CredentialStoreProviderDep = Annotated[
    CredentialStoreProvider, Depends(get_credential_store_provider)
]


# ----- sessions for streaming responses -------------------------------------------------

SessionFactory = Callable[[], Session]


@lru_cache
def _default_session_factory() -> sessionmaker[Session]:
    return sessionmaker(bind=get_engine(), expire_on_commit=False)


def get_session_factory() -> SessionFactory:
    """Opens short sessions for the progress stream, which outlives the request session."""
    return _default_session_factory()


SessionFactoryDep = Annotated[SessionFactory, Depends(get_session_factory)]


@dataclass(frozen=True, slots=True)
class ProgressSettings:
    """``interval`` seconds between progress events; ``max_events`` ends the stream early."""

    interval: float = 5.0
    max_events: int | None = None


def get_progress_settings() -> ProgressSettings:
    return ProgressSettings()


ProgressSettingsDep = Annotated[ProgressSettings, Depends(get_progress_settings)]


# ----- pagination and lookups -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class PageParams:
    limit: int
    offset: int


def _page_params(
    limit: Annotated[int, Query(ge=1, le=MAX_PAGE_SIZE)] = DEFAULT_PAGE_SIZE,
    offset: Annotated[int, Query(ge=0, le=10_000_000)] = 0,
) -> PageParams:
    return PageParams(limit=limit, offset=offset)


PageDep = Annotated[PageParams, Depends(_page_params)]


def count_rows(session: Session, stmt: Select[Any]) -> int:
    subquery = stmt.order_by(None).subquery()
    return session.scalar(select(func.count()).select_from(subquery)) or 0


def job_or_404(session: Session, principal: Principal, job_id: uuid.UUID) -> MigrationJob:
    job = session.scalar(
        select(MigrationJob).where(
            MigrationJob.id == job_id, MigrationJob.tenant_id == principal.tenant_id
        )
    )
    if job is None:
        raise AppError("JOB_NOT_FOUND", "errors.job_not_found", status_code=404)
    return job
