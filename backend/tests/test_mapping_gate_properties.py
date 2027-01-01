"""Property test for the mapping gate.

Feature: open-cloud-migration, Property 18: Invalid or unconfirmed mappings gate execution.

For any job, mappings whose destination account does not exist are flagged invalid, and no
item owned by a user with an invalid or unconfirmed mapping is dispatched.

**Validates: Requirements 5.3, 5.4**
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from ocm.db import (
    DEFAULT_TENANT_ID,
    DEFAULT_TENANT_NAME,
    DEFAULT_TENANT_SLUG,
    Base,
    ConnectorInstance,
    ItemStatus,
    JobKind,
    JobStatus,
    MigrationItem,
    MigrationJob,
    Tenant,
)
from ocm.db.mapping import DirectoryKind, DirectoryRecord, MappingMethod, UserMapping
from ocm.engine.control_store import InMemoryControlStore
from ocm.engine.dispatch import dispatch_job
from ocm.mapping.formats import identity_key
from ocm.mapping.gate import MappingState, evaluate_gate
from ocm.mapping.validator import MappingValidator

USERS = [f"user{n}@src.example" for n in range(6)]


@dataclass(frozen=True)
class UserCase:
    source: str
    mapped: bool  # has a mapping
    confirmed: bool
    dest_exists: bool  # the destination account is in the imported directory
    dest_active: bool
    items: int


@st.composite
def cases(draw: st.DrawFn) -> tuple[list[UserCase], bool]:
    users = draw(st.lists(st.sampled_from(USERS), min_size=1, max_size=6, unique=True))
    out = [
        UserCase(
            source=draw(st.sampled_from([u, u.upper()])),
            mapped=draw(st.booleans()),
            confirmed=draw(st.booleans()),
            dest_exists=draw(st.booleans()),
            dest_active=draw(st.booleans()),
            items=draw(st.integers(0, 3)),
        )
        for u in users
    ]
    return out, draw(st.booleans())


def _dest(case: UserCase) -> str:
    return case.source.lower().replace("@src.", "@dst.")


@settings(max_examples=100, deadline=None)
@given(cases(), st.integers(0, 2))
def test_invalid_or_unconfirmed_mappings_hold_items(
    drawn: tuple[list[UserCase], bool], unowned: int
) -> None:
    users, permissions = drawn
    engine = create_engine(
        "sqlite://", connect_args={"check_same_thread": False}, poolclass=StaticPool
    )
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            Tenant(id=DEFAULT_TENANT_ID, name=DEFAULT_TENANT_NAME, slug=DEFAULT_TENANT_SLUG)
        )
        src, dst = (
            ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=n, type="fake")
            for n in ("src", "dst")
        )
        session.add_all([src, dst])
        session.flush()
        job = MigrationJob(
            tenant_id=DEFAULT_TENANT_ID,
            kind=JobKind.STORAGE,
            source_conn=src.id,
            dest_conn=dst.id,
            status=JobStatus.RUNNING,
            concurrency_max=1000,
            options_json={"permissions": permissions},
        )
        session.add(job)
        session.flush()
        # One unrelated destination entry, so the directory counts as imported.
        session.add(
            DirectoryRecord(
                tenant_id=DEFAULT_TENANT_ID,
                connector_id=dst.id,
                kind=DirectoryKind.USER,
                principal_id="admin",
                email="admin@dst.example",
                email_key="admin@dst.example",
            )
        )
        for case in users:
            if case.dest_exists:
                session.add(
                    DirectoryRecord(
                        tenant_id=DEFAULT_TENANT_ID,
                        connector_id=dst.id,
                        kind=DirectoryKind.USER,
                        principal_id=_dest(case),
                        email=_dest(case),
                        email_key=identity_key(_dest(case)),
                        active=case.dest_active,
                    )
                )
            if case.mapped:
                session.add(
                    UserMapping(
                        tenant_id=DEFAULT_TENANT_ID,
                        job_id=job.id,
                        source_identity=case.source,
                        source_key=identity_key(case.source),
                        dest_identity=_dest(case),
                        method=MappingMethod.MANUAL,
                        confirmed=case.confirmed,
                    )
                )
            for n in range(case.items):
                session.add(
                    MigrationItem(
                        tenant_id=DEFAULT_TENANT_ID,
                        job_id=job.id,
                        source_id=f"{case.source}-{n}",
                        source_path=f"/{case.source}/{n}",
                        type="file",
                        status=ItemStatus.PENDING,
                        # Items may spell the owner in another case than the mapping.
                        owner_source_user=case.source.lower() if n % 2 else case.source,
                    )
                )
        for n in range(unowned):
            session.add(
                MigrationItem(
                    tenant_id=DEFAULT_TENANT_ID,
                    job_id=job.id,
                    source_id=f"unowned-{n}",
                    source_path=f"/unowned/{n}",
                    type="file",
                    status=ItemStatus.PENDING,
                )
            )
        session.flush()

        # Req 5.3: a mapping is invalid exactly when its destination is missing or inactive.
        MappingValidator(session).validate_job(job, actor="test")
        by_key = {
            m.source_key: m
            for m in session.scalars(select(UserMapping).where(UserMapping.job_id == job.id))
        }
        for case in users:
            if case.mapped:
                mapping = by_key[identity_key(case.source)]
                assert mapping.valid is (case.dest_exists and case.dest_active)
        session.commit()
        job_id = job.id

    claimed: list[uuid.UUID] = []
    with Session(engine) as session:
        result = dispatch_job(
            session, job_id, InMemoryControlStore(), lambda i, _a: claimed.append(i)
        )
    with Session(engine) as session:
        owners = {
            item.id: item.owner_source_user
            for item in session.scalars(select(MigrationItem).where(MigrationItem.job_id == job_id))
        }
    engine.dispose()

    ready = {
        identity_key(c.source)
        for c in users
        if c.mapped and c.confirmed and c.dest_exists and c.dest_active
    }
    expected = {
        item_id
        for item_id, owner in owners.items()
        if not permissions or owner is None or identity_key(owner) in ready
    }
    # Req 5.4: exactly the items whose owner is ready (or that need no mapping) run.
    assert set(claimed) == expected
    held = {identity_key(o) for o in owners.values() if o and identity_key(o) not in ready}
    if permissions and held:
        assert result.stopped == "mappings_not_ready"


@given(
    st.lists(
        st.tuples(st.sampled_from(USERS), st.booleans(), st.sampled_from([True, False, None])),
        max_size=8,
    ),
    st.lists(st.one_of(st.none(), st.sampled_from(USERS)), max_size=8),
)
def test_gate_is_ready_only_when_every_mapping_and_owner_is_ready(
    rows: list[tuple[str, bool, bool | None]], owners: list[str | None]
) -> None:
    mappings = [MappingState(s, c, v) for s, c, v in rows]
    decision = evaluate_gate({"ownership": True}, mappings, owners)
    ready_keys = {
        k
        for k in {identity_key(s) for s, _, _ in rows}
        if all(c and v is True for s, c, v in rows if identity_key(s) == k)
    }
    for owner in owners:
        assert decision.allows(owner) is (owner is None or identity_key(owner) in ready_keys)
    all_ready = all(m.ready for m in mappings)
    owners_mapped = all(o is None or identity_key(o) in ready_keys for o in owners)
    assert decision.ready is (all_ready and owners_mapped)
    assert evaluate_gate({}, mappings, owners).ready is True
