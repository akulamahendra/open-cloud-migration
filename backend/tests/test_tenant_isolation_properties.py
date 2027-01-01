"""Feature: open-cloud-migration, Property 54: Tenant isolation and quotas (task 38.2).

For any two Tenants and any request, resources of the other Tenant are never returned and
any cross-tenant reference is rejected with an authorization error; and the number of
running items for a Tenant never exceeds its worker quota. Validates Req 30.1, 30.4, 30.5.
"""

from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ocm.auth.rbac import Role
from ocm.config import get_settings
from ocm.db import (
    ConnectorInstance,
    ItemStatus,
    JobKind,
    JobStatus,
    MigrationItem,
    MigrationJob,
    Tenant,
)
from ocm.engine.control_store import InMemoryControlStore
from ocm.engine.dispatch import dispatch_job
from tests.api_harness import API, build_env
from tests.engine_harness import memory_engine


def test_resources_never_cross_tenants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "msp_enabled", True)
    with build_env(tmp_path) as env:
        msp = env.headers(Role.MSP_ADMIN)
        sides: list[dict[str, str]] = []
        for slug in ("north", "south"):
            created = env.client.post(
                "/auth/tenants", headers=msp, json={"name": slug, "slug": slug}
            )
            assert created.status_code == 201, created.text
            switch = env.client.post(f"/auth/tenants/{created.json()['id']}/switch", headers=msp)
            assert switch.status_code == 200, switch.text
            sides.append({"Authorization": "Bearer " + switch.json()["access_token"]})
        owned: list[set[str]] = [set(), set()]

        @settings(max_examples=100, deadline=None)
        @given(st.lists(st.integers(0, 1), min_size=1, max_size=3))
        def check(owners: list[int]) -> None:
            for owner in owners:
                name = f"c-{uuid.uuid4().hex[:8]}"
                made = env.client.post(
                    f"{API}/connectors", headers=sides[owner], json={"name": name, "type": "box"}
                )
                assert made.status_code == 201, made.text
                owned[owner].add(made.json()["id"])
            for me, other in ((0, 1), (1, 0)):
                listed = env.client.get(
                    f"{API}/connectors", headers=sides[me], params={"limit": 200}
                ).json()
                ids = {c["id"] for c in listed["items"]}
                assert not ids & owned[other]
                assert listed["total"] == len(owned[me])
                foreign = next(iter(owned[other]), None)
                if foreign is None:
                    continue
                assert (
                    env.client.get(f"{API}/connectors/{foreign}", headers=sides[me]).status_code
                    == 404
                )
                mine = next(iter(owned[me]), foreign)
                job = env.client.post(
                    f"{API}/jobs",
                    headers=sides[me],
                    json={"source_conn": mine, "dest_conn": foreign, "scope": {}},
                )
                assert job.status_code == 403, job.text
                assert job.json()["code"] == "TENANT_MISMATCH"

        check()


def _seed(engine: Any, quota: int, items: list[int]) -> tuple[uuid.UUID, list[uuid.UUID]]:
    tenant_id = uuid.uuid4()
    tenant = Tenant(id=tenant_id, name="q", slug=uuid.uuid4().hex, worker_quota=quota)
    jobs: list[uuid.UUID] = []
    with Session(engine) as session:
        session.add(tenant)
        for count in items:
            conns = [
                ConnectorInstance(
                    id=uuid.uuid4(), tenant_id=tenant_id, name=uuid.uuid4().hex, type="box"
                )
                for _ in range(2)
            ]
            job_id = uuid.uuid4()
            job = MigrationJob(
                id=job_id,
                tenant_id=tenant_id,
                kind=JobKind.STORAGE,
                status=JobStatus.RUNNING,
                scope_json={},
                source_conn=conns[0].id,
                dest_conn=conns[1].id,
                concurrency_max=100,
            )
            session.add_all([*conns, job])
            session.flush()
            session.add_all(
                MigrationItem(
                    tenant_id=tenant_id,
                    job_id=job.id,
                    source_id=f"i{n}",
                    source_path=f"/i{n}",
                    type="file",
                    status=ItemStatus.PENDING,
                )
                for n in range(count)
            )
            jobs.append(job_id)
        session.commit()
    return tenant_id, jobs


@settings(max_examples=100, deadline=None)
@given(st.integers(1, 6), st.lists(st.integers(0, 8), min_size=1, max_size=4))
def test_running_items_never_exceed_the_tenant_worker_quota(quota: int, items: list[int]) -> None:
    engine = memory_engine()
    tenant, jobs = _seed(engine, quota, items)
    store = InMemoryControlStore()
    with Session(engine) as session:
        for _ in range(2):  # a second round must not claim past the quota either
            for job in jobs:
                dispatch_job(session, job, store, lambda item, attempt: None, account_budget=1000)
        running = session.scalar(
            select(func.count())
            .select_from(MigrationItem)
            .where(
                MigrationItem.tenant_id == tenant,
                MigrationItem.status == ItemStatus.IN_PROGRESS,
            )
        )
    assert running == min(quota, sum(items))
