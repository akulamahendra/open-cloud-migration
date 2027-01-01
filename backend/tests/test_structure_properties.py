"""Property test for structure preservation across connector pairs (task 4.15).

Feature: open-cloud-migration, Property 5: Structure preservation across connector pairs.
For any source tree and any pair of in-memory Storage_Connectors, after migration the
destination has the same hierarchy and (sanitized) names, and timestamps match wherever the
destination supports setting them.

Each example builds a random tree on a ``FakeStorage`` source, picks random capabilities and
limits for both sides (timestamps, hashes, resumable uploads, invalid characters, reserved
names), and runs the whole pipeline: ``enumerate_into``, ``dispatch_job`` and
``run_transfer_item``, on SQLite.

Sibling names whose sanitized forms collide on the destination are left out of the tree:
what happens then is the job's conflict policy, not structure preservation.

**Validates: Requirements 2.3, 3.2**
"""

from __future__ import annotations

import asyncio
import uuid
from collections import deque
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

from ocm.connectors.client import ConnectorClient, ConnectorRef
from ocm.connectors.fakes import ROOT_ID, FakeStorage
from ocm.connectors.interface import Capability, ItemType, ProviderLimits, TokenSet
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
from ocm.engine import tasks
from ocm.engine.control_store import InMemoryControlStore
from ocm.engine.dispatch import dispatch_job
from ocm.engine.enumerate import ItemSource, enumerate_into
from ocm.engine.path_policy import PathPolicy, join_path

T_SOURCE = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)  # source clock: folder timestamps
T_DEST = datetime(2026, 6, 7, 8, 9, 10, tzinfo=UTC)  # destination clock: unpreserved stamps

_NAME_ALPHABET = 'abCONPRUXL.-_ :*?"<>|#%\\'
_RESERVED_POOL = ("CON", "PRN", "AUX", "NUL", "COM1", "LPT1")
_INVALID_POOL = ':*?"<>|#%\\ .'
_OPTIONAL_CAPS = (
    Capability.HASH,
    Capability.TIMESTAMPS,
    Capability.VERSIONS,
    Capability.RESUMABLE_UPLOAD,
)

_names = st.one_of(
    st.text(_NAME_ALPHABET, min_size=1, max_size=8),
    st.sampled_from(_RESERVED_POOL).map(str.lower) | st.sampled_from(_RESERVED_POOL),
)
_timestamps = st.datetimes(
    min_value=datetime(2000, 1, 1), max_value=datetime(2030, 12, 31), timezones=st.just(UTC)
)
# One node: (is_container, parent_pick, name, payload, created_at, modified_at).
_nodes = st.tuples(
    st.booleans(),
    st.integers(min_value=0, max_value=1_000),
    _names,
    st.binary(max_size=48),
    _timestamps,
    _timestamps,
)
_trees = st.lists(_nodes, max_size=20)


@st.composite
def _fake_storage(draw: st.DrawFn, clock_at: datetime) -> FakeStorage:
    """A FakeStorage with random optional capabilities and naming limits."""
    caps = frozenset(c for c in _OPTIONAL_CAPS if draw(st.booleans(), label=f"cap {c}"))
    invalid = frozenset(draw(st.sets(st.sampled_from(_INVALID_POOL)), label="invalid_chars"))
    reserved = frozenset(draw(st.sets(st.sampled_from(_RESERVED_POOL)), label="reserved"))
    upload_limits: list[int | None] = [None, 4 * 1024 * 1024]
    if Capability.RESUMABLE_UPLOAD in caps:
        upload_limits.append(16)  # small files above this go through a resumable session
    limits = ProviderLimits(
        max_path_length=4096,
        max_name_length=255,
        invalid_chars=invalid | {"/"},
        reserved_names=reserved,
        simple_upload_limit=draw(st.sampled_from(upload_limits), label="simple_upload_limit"),
    )
    return FakeStorage(capabilities=caps, limits=limits, clock=lambda: clock_at)


@dataclass
class _Expected:
    """What one source node must become on the destination."""

    source_id: str
    is_container: bool
    dest_path: str
    original_name: str | None
    data: bytes
    created_at: datetime
    modified_at: datetime


def _build(
    source: FakeStorage, dest_limits: ProviderLimits, spec: list[tuple[Any, ...]]
) -> list[_Expected]:
    """Populate ``source`` and compute where each node must land on the destination."""
    policy = PathPolicy()
    containers: list[tuple[str, str]] = [(ROOT_ID, "/")]  # (source id, expected dest path)
    used: dict[str, set[str]] = {}  # parent id -> source and sanitized names taken
    expected: list[_Expected] = []
    for is_container, pick, name, payload, created, modified in spec:
        parent_id, parent_dest = containers[pick % len(containers)]
        sanitized = policy.sanitize(name, dest_limits)
        taken = used.setdefault(parent_id, set())
        if name in taken or sanitized.name in taken:
            continue  # a sibling collision: conflict-policy territory, not this property
        taken.update({name, sanitized.name})
        dest_path = join_path(parent_dest, sanitized.name)
        if is_container:
            meta = source.add_container(name, parent_id)
            containers.append((meta.source_id, dest_path))
            data, created, modified = b"", T_SOURCE, T_SOURCE
        else:
            meta = source.add_item(
                name, payload, parent_id, created_at=created, modified_at=modified
            )
            data = payload
        expected.append(
            _Expected(
                meta.source_id,
                is_container,
                dest_path,
                sanitized.original_name,
                data,
                created,
                modified,
            )
        )
    return expected


@pytest.fixture(scope="module")
def engine(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Engine]:
    # Module-scoped: Hypothesis reuses it; each example gets its own job and connectors.
    path = tmp_path_factory.mktemp("structure-props") / "ocm.db"
    engine = create_engine(f"sqlite:///{path.as_posix()}")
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


def _client(fake: FakeStorage) -> ConnectorClient:
    return ConnectorClient(
        fake, TokenSet("token"), ConnectorRef(DEFAULT_TENANT_ID, uuid.uuid4()), sleep=_no_sleep
    )


def _migrate(
    engine: Engine, source: FakeStorage, dest: FakeStorage, preserve_timestamps: bool
) -> uuid.UUID:
    """Run one storage job from ``source`` to ``dest`` to completion; return its id."""
    with Session(engine) as session:
        conns = [
            ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=f"{n}-{uuid.uuid4()}", type="f")
            for n in ("src", "dst")
        ]
        session.add_all(conns)
        session.flush()
        job = MigrationJob(
            tenant_id=DEFAULT_TENANT_ID,
            kind=JobKind.STORAGE,
            source_conn=conns[0].id,
            dest_conn=conns[1].id,
            concurrency_max=8,
            max_retries=0,  # any failure ends the item at once and shows in the assertions
            options_json={"preserve_timestamps": preserve_timestamps},
        )
        session.add(job)
        session.commit()
        job_id = job.id
        clients = {conns[0].id: _client(source), conns[1].id: _client(dest)}
        asyncio.run(enumerate_into(session, job, source, commit=True))

    async def resolve(_: Session, instance: ConnectorInstance) -> ItemSource:
        return clients[instance.id]

    store = InMemoryControlStore()
    queue: deque[tuple[uuid.UUID, int]] = deque()
    runtime = tasks.EngineRuntime(
        store=store,
        enqueue_transfer=lambda item_id, attempt: queue.append((item_id, attempt)),
        schedule_dispatch=lambda _job: None,
    )
    for _ in range(100):
        with Session(engine) as session:
            result = dispatch_job(session, job_id, store, runtime.enqueue_transfer)
        while queue:
            item_id, attempt = queue.popleft()
            asyncio.run(
                tasks.run_transfer_item(item_id, attempt, lambda: Session(engine), resolve, runtime)
            )
        if result.completed:
            return job_id
        with Session(engine) as session:
            status = session.get(MigrationJob, job_id)
            if status is not None and status.status is JobStatus.COMPLETED:
                return job_id
    raise AssertionError("job did not complete")


@settings(deadline=None)  # each example runs a whole migration; timing varies by machine
@given(
    spec=_trees,
    src_pick=st.data(),
    preserve_timestamps=st.booleans(),
)
def test_property5_structure_preserved_across_connector_pairs(
    engine: Engine,
    spec: list[tuple[Any, ...]],
    src_pick: st.DataObject,
    preserve_timestamps: bool,
) -> None:
    """Feature: open-cloud-migration, Property 5: Structure preservation across connector pairs.

    **Validates: Requirements 2.3, 3.2**
    """
    source = src_pick.draw(_fake_storage(T_SOURCE), label="source")
    dest = src_pick.draw(_fake_storage(T_DEST), label="dest")
    expected = _build(source, dest.limits(), spec)
    job_id = _migrate(engine, source, dest, preserve_timestamps)

    with Session(engine) as session:
        items = {
            i.source_id: i
            for i in session.scalars(select(MigrationItem).where(MigrationItem.job_id == job_id))
        }
    assert len(items) == len(expected)
    failures = {
        sid: (i.source_path, i.error_code)
        for sid, i in items.items()
        if i.status is not ItemStatus.DONE
    }
    assert failures == {}

    snapshot = dest.snapshot()
    # Hierarchy and names: exactly the expected destination paths, nothing more.
    assert set(snapshot) == {e.dest_path for e in expected}
    keeps_timestamps = preserve_timestamps and dest.supports(Capability.TIMESTAMPS)
    for e in expected:
        node = snapshot[e.dest_path]
        item = items[e.source_id]
        assert node.type is (ItemType.FOLDER if e.is_container else ItemType.FILE)
        assert item.dest_id == node.source_id
        assert item.dest_path == e.dest_path
        # The original name is recorded exactly when sanitization changed it (Req 2.6).
        assert item.original_name == e.original_name
        if not e.is_container:
            assert dest.content(node.source_id) == e.data
        if keeps_timestamps:
            assert (node.created_at, node.modified_at) == (e.created_at, e.modified_at)
        else:
            assert (node.created_at, node.modified_at) == (T_DEST, T_DEST)
