"""Shared harness for the ``/api/v1`` tests (tasks 7.1, 7.3).

Runs the real app against a SQLite file. The job dispatcher, control store, Credential_Store,
session factory, and progress-stream settings are replaced through dependency overrides, so
no Celery broker, Redis, or KEK is needed.
"""

from __future__ import annotations

import secrets
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session, sessionmaker

from ocm.ai.providers import ProviderUnavailableError
from ocm.ai.router import ProviderSettings
from ocm.api.ai import get_llm_provider_factory
from ocm.api.assistant import get_api_caller
from ocm.api.deps import (
    ProgressSettings,
    get_control_store,
    get_credential_store_provider,
    get_job_dispatcher,
    get_progress_settings,
    get_session_factory,
    get_worker_registry,
)
from ocm.assistant.service import ApiResponse
from ocm.auth.dependencies import get_oidc_provider, get_token_signer
from ocm.auth.rbac import Role
from ocm.auth.service import create_local_user
from ocm.auth.tokens import TokenSigner
from ocm.credential_store import CredentialStore, generate_key
from ocm.db import DEFAULT_TENANT_ID, AuditEntry, Base, Tenant
from ocm.db.models import ItemStatus, JobKind, JobStatus, MigrationItem, MigrationJob
from ocm.db.session import get_session
from ocm.engine.control_store import InMemoryControlStore
from ocm.main import create_app

__all__ = [
    "API",
    "OTHER_TENANT_ID",
    "PASSWORD",
    "ClientCaller",
    "Env",
    "FakeLLM",
    "FakeWorkers",
    "RecordingDispatcher",
    "add_items",
    "build_env",
    "create_connector",
    "create_job",
    "set_status",
]

PASSWORD = "correct horse battery staple"  # noqa: S105 - test fixture
OTHER_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-0000000000b2")
API = "/api/v1"


@dataclass
class RecordingDispatcher:
    started: list[uuid.UUID] = field(default_factory=list)
    dispatched: list[uuid.UUID] = field(default_factory=list)
    deltas: list[uuid.UUID] = field(default_factory=list)
    rollbacks: list[uuid.UUID] = field(default_factory=list)
    assessments: list[uuid.UUID] = field(default_factory=list)
    validations: list[uuid.UUID] = field(default_factory=list)
    notifications: list[tuple[uuid.UUID, str]] = field(default_factory=list)
    kinds: list[tuple[str, uuid.UUID, JobKind]] = field(default_factory=list)
    saas_syncs: list[tuple[uuid.UUID, str]] = field(default_factory=list)
    offboardings: list[uuid.UUID] = field(default_factory=list)
    fail: bool = False

    def start_job(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None:
        if self.fail:
            raise ConnectionError("broker down")
        self.started.append(job_id)
        self.kinds.append(("start", job_id, kind))

    def dispatch_job(self, job_id: uuid.UUID) -> None:
        self.dispatched.append(job_id)

    def start_delta(self, job_id: uuid.UUID, kind: JobKind = JobKind.STORAGE) -> None:
        if self.fail:
            raise ConnectionError("broker down")
        self.deltas.append(job_id)
        self.kinds.append(("delta", job_id, kind))

    def rollback_batch(self, rollback_id: uuid.UUID) -> None:
        if self.fail:
            raise ConnectionError("broker down")
        self.rollbacks.append(rollback_id)

    def assess_job(self, report_id: uuid.UUID) -> None:
        if self.fail:
            raise ConnectionError("broker down")
        self.assessments.append(report_id)

    def validate_job(self, run_id: uuid.UUID) -> None:
        if self.fail:
            raise ConnectionError("broker down")
        self.validations.append(run_id)

    def notify(self, job_id: uuid.UUID, event: str) -> None:
        self.notifications.append((job_id, event))

    def saas_sync(self, connector_id: uuid.UUID, provider: str) -> None:
        if self.fail:
            raise ConnectionError("broker down")
        self.saas_syncs.append((connector_id, provider))

    def offboard(self, plan_id: uuid.UUID) -> None:
        if self.fail:
            raise ConnectionError("broker down")
        self.offboardings.append(plan_id)


@dataclass
class FakeWorkers:
    """Worker regions the run endpoint sees (Req 14.1)."""

    available: set[str] = field(default_factory=set)

    def regions(self) -> frozenset[str]:
        return frozenset(self.available)


@dataclass
class FakeProvider:
    owner: FakeLLM
    name: str
    region: str | None
    external: bool

    def complete(
        self, instructions: str, payload: dict[str, Any], output_schema: dict[str, Any]
    ) -> Any:
        self.owner.calls.append((self.name, payload, output_schema))
        if not self.owner.replies:
            raise ProviderUnavailableError("no recorded reply")
        reply = self.owner.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply

    def ping(self) -> bool:
        return self.owner.reachable


@dataclass
class FakeLLM:
    """LLM_Provider stand-in: queued replies (or exceptions), recorded payloads.

    With no queued reply a request fails as unreachable, so AI routes answer 503.
    """

    replies: list[Any] = field(default_factory=list)
    reachable: bool = False
    calls: list[tuple[str, dict[str, Any], dict[str, Any]]] = field(default_factory=list)
    configs: list[ProviderSettings] = field(default_factory=list)

    def factory(self, config: ProviderSettings) -> FakeProvider:
        self.configs.append(config)
        return FakeProvider(self, config.provider.value, config.region, config.external)


@dataclass
class ClientCaller:
    """Assistant_Action executor transport: calls the app under test in-process."""

    client: TestClient
    calls: list[tuple[str, str, str]] = field(default_factory=list)

    def __call__(
        self,
        method: str,
        path: str,
        token: str,
        *,
        params: Any = None,
        json: Any = None,
    ) -> ApiResponse:
        self.calls.append((method, path, token))
        response = self.client.request(
            method,
            path,
            params=params,
            json=json,
            headers={"Authorization": f"Bearer {token}"},
        )
        try:
            body = response.json()
        except ValueError:
            body = None
        return ApiResponse(response.status_code, body)


@dataclass
class Env:
    client: TestClient
    app: FastAPI
    engine: Engine
    signer: TokenSigner
    dispatcher: RecordingDispatcher
    store: InMemoryControlStore
    credentials: CredentialStore
    factory: sessionmaker[Session]
    workers: FakeWorkers = field(default_factory=FakeWorkers)
    llm: FakeLLM = field(default_factory=FakeLLM)
    caller: ClientCaller | None = None

    def user(
        self, role: Role = Role.OPERATOR, tenant_id: uuid.UUID = DEFAULT_TENANT_ID
    ) -> tuple[uuid.UUID, str]:
        """Create a local user and return ``(user_id, email)``."""
        with Session(self.engine) as session:
            user = create_local_user(
                session,
                email=f"{uuid.uuid4().hex[:8]}@example.com",
                password=PASSWORD,
                role=role,
                actor="test",
                tenant_id=tenant_id,
            )
            session.commit()
            return user.id, user.email

    def headers(
        self, role: Role = Role.OPERATOR, tenant_id: uuid.UUID = DEFAULT_TENANT_ID
    ) -> dict[str, str]:
        user_id, _ = self.user(role, tenant_id)
        token = self.signer.issue_session(user_id, tenant_id, "password")[0]
        return {"Authorization": f"Bearer {token}"}

    def audit_actions(self) -> list[str]:
        with Session(self.engine) as session:
            return list(session.scalars(select(AuditEntry.action).order_by(AuditEntry.id)))


@contextmanager
def build_env(tmp_path: Path) -> Iterator[Env]:
    engine = create_engine(
        f"sqlite:///{(tmp_path / 'api.db').as_posix()}",
        connect_args={"check_same_thread": False},
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Tenant(id=DEFAULT_TENANT_ID, name="Default", slug="default"))
        session.add(Tenant(id=OTHER_TENANT_ID, name="Other", slug="other"))
        session.commit()

    app = create_app()

    def session_override() -> Iterator[Session]:
        with Session(engine, expire_on_commit=False) as session:
            try:
                yield session
                session.commit()
            except BaseException:
                session.rollback()
                raise

    signer = TokenSigner(secrets.token_bytes(32))
    dispatcher = RecordingDispatcher()
    store = InMemoryControlStore()
    credentials = CredentialStore(generate_key())
    factory = sessionmaker(bind=engine, expire_on_commit=False)
    workers = FakeWorkers()
    llm = FakeLLM()
    app.dependency_overrides[get_llm_provider_factory] = lambda: llm.factory
    app.dependency_overrides[get_worker_registry] = lambda: workers
    app.dependency_overrides[get_session] = session_override
    app.dependency_overrides[get_token_signer] = lambda: signer
    app.dependency_overrides[get_oidc_provider] = lambda: None
    app.dependency_overrides[get_job_dispatcher] = lambda: dispatcher
    app.dependency_overrides[get_control_store] = lambda: store
    app.dependency_overrides[get_credential_store_provider] = lambda: lambda: credentials
    app.dependency_overrides[get_session_factory] = lambda: factory
    app.dependency_overrides[get_progress_settings] = lambda: ProgressSettings(
        interval=0, max_events=3
    )
    try:
        with TestClient(app) as client:
            caller = ClientCaller(client)
            app.dependency_overrides[get_api_caller] = lambda: caller
            yield Env(
                client,
                app,
                engine,
                signer,
                dispatcher,
                store,
                credentials,
                factory,
                workers,
                llm,
                caller,
            )
    finally:
        engine.dispose()


def create_connector(env: Env, headers: dict[str, str], name: str, **extra: Any) -> dict[str, Any]:
    response = env.client.post(
        f"{API}/connectors", json={"name": name, "type": "google_drive", **extra}, headers=headers
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def create_job(env: Env, headers: dict[str, str]) -> dict[str, Any]:
    src = create_connector(env, headers, f"src-{uuid.uuid4().hex[:6]}")
    dst = create_connector(env, headers, f"dst-{uuid.uuid4().hex[:6]}")
    response = env.client.post(
        f"{API}/jobs",
        json={"source_conn": src["id"], "dest_conn": dst["id"], "scope": {"users": "all"}},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def set_status(env: Env, job_id: str, status: JobStatus) -> None:
    with Session(env.engine) as session:
        job = session.get(MigrationJob, uuid.UUID(job_id))
        assert job is not None
        job.status = status
        session.commit()


def add_items(
    env: Env,
    job_id: str,
    statuses: list[ItemStatus],
    *,
    tenant_id: uuid.UUID = DEFAULT_TENANT_ID,
    error_codes: list[str | None] | None = None,
    owner_source_user: str | None = None,
) -> list[uuid.UUID]:
    """Add items ``/f00.txt``, ``/f01.txt``, ... of size 10, 20, ... to the job.

    Failed items get ``error_codes[n]`` when given, else ``PATH_TOO_LONG``.
    """
    ids: list[uuid.UUID] = []
    with Session(env.engine) as session:
        for n, status in enumerate(statuses):
            if error_codes is not None:
                error_code = error_codes[n]
            else:
                error_code = "PATH_TOO_LONG" if status is ItemStatus.FAILED else None
            item = MigrationItem(
                tenant_id=tenant_id,
                job_id=uuid.UUID(job_id),
                source_id=f"s{n}",
                source_path=f"/f{n:02d}.txt",
                type="file",
                size=10 * (n + 1),
                status=status,
                error_code=error_code,
                owner_source_user=owner_source_user,
            )
            session.add(item)
            session.flush()
            ids.append(item.id)
        session.commit()
    return ids
