"""Property tests for enumeration into migration_items (task 4.2).

Feature: open-cloud-migration, Property 4: Enumeration produces one item per node and is
idempotent. For any source tree, enumerating it once or several times (including after a
crash mid-stream and a resume) yields exactly one Migration_Item per file and folder.

**Validates: Requirements 2.2**
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator

import pytest
from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

from ocm.connectors.fakes import ROOT_ID, FakeStorage, SimulatedCrash
from ocm.db import (
    DEFAULT_TENANT_ID,
    DEFAULT_TENANT_NAME,
    DEFAULT_TENANT_SLUG,
    Base,
    ConnectorInstance,
    JobKind,
    JobStatus,
    MigrationItem,
    MigrationJob,
    Tenant,
)
from ocm.engine.enumerate import EnumerationResult, enumerate_into

# A tree is built from a list of nodes, each (is_container, parent_pick). The parent is
# chosen among the root and the containers created so far, so any shape can appear.
_trees = st.lists(st.tuples(st.booleans(), st.integers(min_value=0, max_value=1_000)), max_size=40)
_batch_sizes = st.integers(min_value=1, max_value=8)


@pytest.fixture(scope="module")
def engine(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Engine]:
    # Module-scoped: Hypothesis reuses it across examples; each example gets its own job,
    # and migration_items are scoped per job.
    path = tmp_path_factory.mktemp("enum-props") / "ocm.db"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            Tenant(id=DEFAULT_TENANT_ID, name=DEFAULT_TENANT_NAME, slug=DEFAULT_TENANT_SLUG)
        )
        session.commit()
    yield engine
    engine.dispose()


def _build(spec: list[tuple[bool, int]]) -> FakeStorage:
    fake = FakeStorage()
    containers = [ROOT_ID]
    for i, (is_container, pick) in enumerate(spec):
        parent = containers[pick % len(containers)]
        if is_container:
            containers.append(fake.add_container(f"d{i}", parent).source_id)
        else:
            fake.add_item(f"f{i}.bin", bytes([i % 256]) * (i % 5), parent)
    return fake


def _create_job(engine: Engine) -> uuid.UUID:
    with Session(engine) as session:
        conns = [
            ConnectorInstance(
                tenant_id=DEFAULT_TENANT_ID, name=f"{kind}-{uuid.uuid4()}", type="fake"
            )
            for kind in ("src", "dst")
        ]
        session.add_all(conns)
        session.flush()
        job = MigrationJob(
            tenant_id=DEFAULT_TENANT_ID,
            kind=JobKind.STORAGE,
            source_conn=conns[0].id,
            dest_conn=conns[1].id,
            scope_json={},
        )
        session.add(job)
        session.commit()
        return job.id


def _enumerate(
    engine: Engine, job_id: uuid.UUID, fake: FakeStorage, batch_size: int, *, commit: bool
) -> EnumerationResult:
    with Session(engine) as session:
        job = session.get(MigrationJob, job_id)
        assert job is not None
        result = asyncio.run(
            enumerate_into(session, job, fake, batch_size=batch_size, commit=commit)
        )
        session.commit()
        return result


def _items(engine: Engine, job_id: uuid.UUID) -> list[MigrationItem]:
    with Session(engine) as session:
        return list(
            session.scalars(select(MigrationItem).where(MigrationItem.job_id == job_id)).all()
        )


def _status(engine: Engine, job_id: uuid.UUID) -> JobStatus:
    with Session(engine) as session:
        job = session.get(MigrationJob, job_id)
        assert job is not None
        return job.status


def _assert_one_item_per_node(engine: Engine, job_id: uuid.UUID, fake: FakeStorage) -> None:
    snapshot = fake.snapshot()
    items = _items(engine, job_id)
    assert len(items) == len(snapshot)
    by_id = {i.source_id: i for i in items}
    assert len(by_id) == len(items)  # no duplicate source_id
    assert set(by_id) == {m.source_id for m in snapshot.values()}
    for path, meta in snapshot.items():
        item = by_id[meta.source_id]
        assert item.source_path == path
        assert item.type == meta.type.value


@given(spec=_trees, batch_size=_batch_sizes, repeats=st.integers(min_value=1, max_value=3))
def test_property4_repeated_enumeration(
    engine: Engine, spec: list[tuple[bool, int]], batch_size: int, repeats: int
) -> None:
    """Feature: open-cloud-migration, Property 4 (repeated enumeration)."""
    fake = _build(spec)
    total = len(fake.snapshot())
    assert total == len(spec)
    job_id = _create_job(engine)

    for run in range(repeats):
        result = _enumerate(engine, job_id, fake, batch_size, commit=run % 2 == 0)
        assert result == EnumerationResult(seen=total, inserted=total if run == 0 else 0)
        _assert_one_item_per_node(engine, job_id, fake)
        assert _status(engine, job_id) is JobStatus.RUNNING


@given(spec=_trees, batch_size=_batch_sizes, data=st.data())
def test_property4_crash_then_resume(
    engine: Engine, spec: list[tuple[bool, int]], batch_size: int, data: st.DataObject
) -> None:
    """Feature: open-cloud-migration, Property 4 (crash mid-stream, then resume)."""
    fake = _build(spec)
    total = len(fake.snapshot())
    crash_after = data.draw(st.integers(min_value=0, max_value=total), label="crash_after")
    job_id = _create_job(engine)
    fake.faults.crash("enumerate", after=crash_after)

    with Session(engine) as session:
        job = session.get(MigrationJob, job_id)
        assert job is not None
        with pytest.raises(SimulatedCrash):
            asyncio.run(enumerate_into(session, job, fake, batch_size=batch_size, commit=True))

    # Only full batches committed before the crash survive.
    committed = (crash_after // batch_size) * batch_size
    assert len(_items(engine, job_id)) == committed
    assert _status(engine, job_id) is JobStatus.ENUMERATING

    resumed = _enumerate(engine, job_id, fake, batch_size, commit=True)
    assert resumed == EnumerationResult(seen=total, inserted=total - committed)
    _assert_one_item_per_node(engine, job_id, fake)
    assert _status(engine, job_id) is JobStatus.RUNNING

    again = _enumerate(engine, job_id, fake, batch_size, commit=True)
    assert again == EnumerationResult(seen=total, inserted=0)
    _assert_one_item_per_node(engine, job_id, fake)
