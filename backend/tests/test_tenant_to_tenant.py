"""Tenant-to-tenant Migration_Jobs: two ConnectorInstances of one type (task 10.6, Req 3.5).

Each side is its own ConnectorInstance with its own connector, client and credentials. The
tests run the real ``run_transfer_item`` task body on SQLite and check that the two sides
never trade ids or credentials: first with two in-memory FakeStorage instances whose ids
overlap, then with two SharePoint libraries in different Microsoft 365 tenants played by
two ``httpx.MockTransport`` routers, including library columns (Req 3.4).
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, create_engine, select, update
from sqlalchemy.orm import Session

from ocm.connectors.client import ConnectorClient, ConnectorRef
from ocm.connectors.fakes import FakeStorage
from ocm.connectors.interface import Connector, TokenSet
from ocm.connectors.sharepoint import SharePointConnector
from ocm.db import (
    DEFAULT_TENANT_ID,
    DEFAULT_TENANT_NAME,
    DEFAULT_TENANT_SLUG,
    Base,
    ConnectorInstance,
    ItemStatus,
    JobKind,
    MigrationItem,
    MigrationJob,
    Tenant,
)
from ocm.engine import tasks
from ocm.engine.enumerate import ItemSource, enumerate_into
from ocm.engine.transfer import TransferOutcome


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite:///{(tmp_path / 'ocm.db').as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            Tenant(id=DEFAULT_TENANT_ID, name=DEFAULT_TENANT_NAME, slug=DEFAULT_TENANT_SLUG)
        )
        session.commit()
    yield engine
    engine.dispose()


async def _no_sleep(_: float) -> None:
    return None


class TenantJob:
    """A job between two ConnectorInstances of ``conn_type``, one client per instance."""

    def __init__(
        self,
        engine: Engine,
        conn_type: str,
        source: Connector,
        dest: Connector,
        options: dict[str, Any] | None = None,
    ) -> None:
        self.engine = engine
        with Session(engine) as session:
            src = ConnectorInstance(
                tenant_id=DEFAULT_TENANT_ID,
                name="tenant-a",
                type=conn_type,
                config_json={"tenant": "a"},
            )
            dst = ConnectorInstance(
                tenant_id=DEFAULT_TENANT_ID,
                name="tenant-b",
                type=conn_type,
                config_json={"tenant": "b"},
            )
            session.add_all([src, dst])
            session.flush()
            job = MigrationJob(
                tenant_id=DEFAULT_TENANT_ID,
                kind=JobKind.STORAGE,
                source_conn=src.id,
                dest_conn=dst.id,
                options_json=options or {},
            )
            session.add(job)
            session.commit()
            self.job_id, self.src_id, self.dst_id = job.id, src.id, dst.id
        self.clients = {
            self.src_id: self._client(source, self.src_id, "token-a"),
            self.dst_id: self._client(dest, self.dst_id, "token-b"),
        }
        self.resolved: list[uuid.UUID] = []

    @staticmethod
    def _client(connector: Connector, instance_id: uuid.UUID, token: str) -> ConnectorClient:
        ref = ConnectorRef(DEFAULT_TENANT_ID, instance_id)
        return ConnectorClient(connector, TokenSet(token), ref, sleep=_no_sleep)

    async def resolve(self, session: Session, instance: ConnectorInstance) -> ItemSource:
        self.resolved.append(instance.id)
        return self.clients[instance.id]

    def run(self, resolver: tasks.ConnectorResolver | None = None) -> list[TransferOutcome]:
        """Enumerate the source, then claim and transfer every item in enumeration order."""
        with Session(self.engine) as session:
            job = session.get(MigrationJob, self.job_id)
            assert job is not None
            asyncio.run(enumerate_into(session, job, self.clients[self.src_id], commit=True))
            ids = session.scalars(
                select(MigrationItem.id)
                .where(MigrationItem.job_id == self.job_id)
                .order_by(MigrationItem.created_at, MigrationItem.source_path)
            ).all()
        outcomes = []
        for item_id in ids:
            with Session(self.engine) as session:
                session.execute(
                    update(MigrationItem)
                    .where(MigrationItem.id == item_id)
                    .values(status=ItemStatus.IN_PROGRESS, attempt=1)
                )
                session.commit()
            outcomes.append(
                asyncio.run(
                    tasks.run_transfer_item(
                        item_id, 1, lambda: Session(self.engine), resolver or self.resolve
                    )
                )
            )
        return outcomes

    def items(self) -> dict[str, MigrationItem]:
        with Session(self.engine) as session:
            rows = session.scalars(
                select(MigrationItem).where(MigrationItem.job_id == self.job_id)
            ).all()
            return {row.source_path: row for row in rows}


# ----- two FakeStorage instances --------------------------------------------------------


def test_two_instances_of_one_type_copy_without_id_collisions(engine: Engine) -> None:
    source, dest = FakeStorage(), FakeStorage()
    dest.add_item("existing.txt", b"tenant b")  # shifts destination ids by one
    docs = source.add_container("Docs")
    a = source.add_item("a.txt", b"alpha", docs.source_id)
    b = source.add_item("b.txt", b"beta")
    # The two providers number items independently, so ids overlap across tenants.
    job = TenantJob(engine, "fake", source, dest)

    outcomes = job.run()

    assert [o.status for o in outcomes] == [ItemStatus.DONE] * 3
    snapshot = dest.snapshot()
    assert set(snapshot) == {"/existing.txt", "/Docs", "/Docs/a.txt", "/b.txt"}
    assert dest.content(snapshot["/Docs/a.txt"].source_id) == b"alpha"
    assert dest.content(snapshot["/b.txt"].source_id) == b"beta"
    assert snapshot["/Docs/a.txt"].parent_id == snapshot["/Docs"].source_id
    # Destination ids are recorded only as dest_id and differ from the colliding source ids.
    items = job.items()
    assert items["/Docs"].dest_id == snapshot["/Docs"].source_id == a.source_id
    assert items["/Docs/a.txt"].dest_id == snapshot["/Docs/a.txt"].source_id == b.source_id
    # Each side was used only for its own role.
    assert source.calls["write"] == 0 and source.content(a.source_id) == b"alpha"
    assert dest.calls["read"] == 0 and dest.calls["enumerate"] == 0
    assert set(job.resolved) == {job.src_id, job.dst_id}


def test_one_client_for_two_instances_is_refused_as_cross_wired(engine: Engine) -> None:
    source, dest = FakeStorage(), FakeStorage()
    source.add_item("a.txt", b"x")
    job = TenantJob(engine, "fake", source, dest)

    async def by_type(session: Session, instance: ConnectorInstance) -> ItemSource:
        return job.clients[job.src_id]  # a resolver caching clients per connector type

    with pytest.raises(tasks.CrossWiredConnectorsError):
        job.run(by_type)
    assert source.calls["write"] == 0 and dest.calls["write"] == 0
    (item,) = job.items().values()
    assert item.status is ItemStatus.IN_PROGRESS  # left for the lease reset, nothing written


# ----- two SharePoint tenants -----------------------------------------------------------

QXH = "qx-plan"


class Graph:
    """One tenant's Microsoft Graph: routes (method, path) and records every request."""

    def __init__(self, drive_id: str, host: str) -> None:
        self.drive = f"/v1.0/drives/{drive_id}"
        self.requests: list[httpx.Request] = []
        self.routes: dict[tuple[str, str], Callable[[httpx.Request], httpx.Response]] = {}
        library = {
            "id": drive_id,
            "name": "Documents",
            "webUrl": f"https://{host}/sites/Team/Shared%20Documents",
            "driveType": "documentLibrary",
        }
        self.on("GET", self.drive, lambda _: httpx.Response(200, json=library))

    def on(
        self, method: str, path: str, handler: Callable[[httpx.Request], httpx.Response]
    ) -> None:
        self.routes[(method, path)] = handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        handler = self.routes.get((request.method, request.url.path))
        if handler is None:
            return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
        return handler(request)

    def connector(self, drive_id: str, token: str) -> SharePointConnector:
        return SharePointConnector(
            client_id="cid",
            drive_id=drive_id,
            tokens=TokenSet(token, f"refresh-{token}"),
            transport=httpx.MockTransport(self),
        )


def _sp_item(item_id: str, name: str, size: int, fields: dict[str, Any] | None) -> Any:
    raw: dict[str, Any] = {
        "id": item_id,
        "name": name,
        "size": size,
        "file": {"mimeType": "text/plain", "hashes": {"quickXorHash": QXH}},
    }
    if fields is not None:
        raw["listItem"] = {"id": "7", "fields": fields}
    return raw


def test_sharepoint_to_sharepoint_across_tenants_with_library_columns(engine: Engine) -> None:
    body = b"plan"
    src_graph = Graph("b!src", "contoso.sharepoint.com")
    fields = {"id": "7", "Department": "Finance", "Budget": 1200.5, "Created": "2024-01-01"}
    src_graph.on(
        "GET",
        f"{src_graph.drive}/items/root/children",
        lambda _: httpx.Response(200, json={"value": [_sp_item("f1", "plan.txt", 4, fields)]}),
    )
    src_graph.on(
        "GET", f"{src_graph.drive}/items/f1/content", lambda _: httpx.Response(200, content=body)
    )

    dst_graph = Graph("b!dst", "fabrikam.sharepoint.com")
    uploaded: list[bytes] = []
    patched: list[Any] = []

    def upload(request: httpx.Request) -> httpx.Response:
        uploaded.append(request.content)
        return httpx.Response(201, json=_sp_item("f1", "plan.txt", len(request.content), None))

    def patch_fields(request: httpx.Request) -> httpx.Response:
        patched.append(json.loads(request.content))
        return httpx.Response(200, json={"id": "9", **patched[-1]})

    dst_graph.on("PUT", f"{dst_graph.drive}/items/root:/plan.txt:/content", upload)
    dst_graph.on("PATCH", f"{dst_graph.drive}/items/f1/listItem/fields", patch_fields)

    options = {"metadata": {"enabled": True, "map": {"Department": "Dept"}}}
    job = TenantJob(
        engine,
        "sharepoint",
        src_graph.connector("b!src", "token-contoso"),
        dst_graph.connector("b!dst", "token-fabrikam"),
        options,
    )

    (outcome,) = job.run()

    assert outcome.status is ItemStatus.DONE
    assert uploaded == [body]
    assert patched == [{"Dept": "Finance", "Budget": 1200.5}]
    item = job.items()["/plan.txt"]
    # The destination item has the same Graph id as the source one; only dest_id holds it.
    assert (item.source_id, item.dest_id, item.fallbacks_json) == ("f1", "f1", None)
    # Each tenant saw only its own token, and only its own role's operations.
    assert {r.headers["Authorization"] for r in src_graph.requests} == {"Bearer token-contoso"}
    assert {r.headers["Authorization"] for r in dst_graph.requests} == {"Bearer token-fabrikam"}
    assert {r.method for r in src_graph.requests} == {"GET"}
    assert all("/items/f1/content" not in r.url.path for r in dst_graph.requests)


def test_transfer_validation_and_rollback(engine: Engine) -> None:
    from ocm.db.compliance import ValidationRun
    from ocm.db.models import Batch
    from ocm.engine.rollback import RollbackService
    from ocm.engine.validation import run_validation

    source, dest = FakeStorage(), FakeStorage()
    dest.add_item("keep.txt", b"original")
    for number in range(20):
        source.add_item(f"file-{number}.txt", str(number).encode())
    migration = TenantJob(engine, "fake", source, dest)
    assert all(result.status == ItemStatus.DONE for result in migration.run())
    with Session(engine) as session:
        batch = Batch(tenant_id=DEFAULT_TENANT_ID, job_id=migration.job_id, name="verification")
        session.add(batch)
        session.flush()
        session.execute(
            update(MigrationItem)
            .where(MigrationItem.job_id == migration.job_id)
            .values(batch_id=batch.id)
        )
        run = ValidationRun(
            tenant_id=DEFAULT_TENANT_ID,
            job_id=migration.job_id,
            batch_id=batch.id,
            requested_by="test",
        )
        session.add(run)
        session.commit()
        target = migration.clients[migration.dst_id]
        result = asyncio.run(run_validation(session, run.id, target))
        assert (result.matched, result.mismatched, result.missing) == (20, 0, 0)
        service = RollbackService()
        assert len(service.preview(session, batch.id).reversible) == 20
        asyncio.run(service.execute(session, batch.id, target))
        assert set(dest.snapshot()) == {"/keep.txt"}
        assert len(source.snapshot()) == 20
