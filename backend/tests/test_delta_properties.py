"""Property tests for delta selection, conflict policy, and deletion sync (tasks 15.2, 15.4).

Feature: open-cloud-migration, Property 20: Delta selects exactly changed items
Feature: open-cloud-migration, Property 21: Conflict policy and deletion sync
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass

from hypothesis import given, settings
from hypothesis import strategies as st

from ocm.connectors.fakes import FakeStorage
from ocm.connectors.interface import Capability, ConflictPolicy, Scope
from ocm.db import ItemStatus
from ocm.db.models import WriteAction, WriteRecord
from ocm.engine.delta import (
    SOURCE_DELETED,
    ConflictResolution,
    ConflictResolver,
    changes_by_feed,
    changes_by_timestamp,
)
from tests.engine_harness import Pipeline, TickClock

# ----- operations on a source tree ------------------------------------------------------


@dataclass(frozen=True)
class Add:
    parent: int  # index into the current folders (0 is the root)
    folder: bool
    data: bytes


@dataclass(frozen=True)
class Update:
    file: int  # index into the current files
    data: bytes


@dataclass(frozen=True)
class Remove:
    node: int  # index into the current nodes


ops = st.one_of(
    st.builds(Add, st.integers(0, 20), st.booleans(), st.binary(max_size=8)),
    st.builds(Update, st.integers(0, 20), st.binary(min_size=1, max_size=8)),
    st.builds(Remove, st.integers(0, 20)),
)


class Tree:
    """A FakeStorage source plus the ids created or modified since a mark."""

    def __init__(self, clock: TickClock) -> None:
        self.fake = FakeStorage(clock=clock)
        self.n = 0
        self.touched: set[str] = set()

    def _ids(self, folders: bool | None) -> list[str]:
        nodes = self.fake.snapshot().values()
        return sorted(
            m.source_id for m in nodes if folders is None or m.type.is_container == folders
        )

    def apply(self, op: Add | Update | Remove) -> None:
        if isinstance(op, Add):
            parents = ["root", *self._ids(True)]
            parent = parents[op.parent % len(parents)]
            self.n += 1
            if op.folder:
                meta = self.fake.add_container(f"d{self.n}", parent)
            else:
                meta = self.fake.add_item(f"f{self.n}.txt", op.data, parent)
            self.touched.add(meta.source_id)
        elif isinstance(op, Update):
            files = self._ids(False)
            if files:
                file = files[op.file % len(files)]
                self.fake.update_item(file, op.data)
                self.touched.add(file)
        else:
            nodes = self._ids(None)
            if nodes:
                self.fake.remove(nodes[op.node % len(nodes)])

    def existing(self) -> set[str]:
        return set(self._ids(None))


@settings(deadline=None)
@given(initial=st.lists(ops, max_size=10), later=st.lists(ops, max_size=12))
def test_delta_selects_exactly_changed_items(
    initial: list[Add | Update | Remove], later: list[Add | Update | Remove]
) -> None:
    clock = TickClock()
    tree = Tree(clock)
    for op in initial:
        tree.apply(op)
    # The previous pass: its position is taken before it reads the source.
    cursor = asyncio.run(tree.fake.latest_cursor())
    since = clock()
    known = tree.existing()
    tree.touched.clear()
    for op in later:
        tree.apply(op)

    existing = tree.existing()
    expected_changed = tree.touched & existing
    expected_deleted = known - existing

    feed = asyncio.run(changes_by_feed(tree.fake, cursor, known))
    stamp = asyncio.run(changes_by_timestamp(tree.fake, Scope(), since, known))
    for result in (feed, stamp):
        assert set(result.changed) == expected_changed, result.strategy
        assert result.deleted == expected_deleted, result.strategy
    # Same history, same selection, whichever strategy runs.
    assert set(feed.changed) == set(stamp.changed) and feed.deleted == stamp.deleted
    # The feed resumes after the last change it read.
    after = asyncio.run(changes_by_feed(tree.fake, feed.cursor, existing))
    assert not after.changed and not after.deleted


@given(policy=st.sampled_from(["overwrite", "keep_both", "skip"]), exists=st.booleans())
def test_conflict_resolver(policy: ConflictPolicy, exists: bool) -> None:
    resolution = ConflictResolver(policy).resolve(exists)
    skip = exists and policy == "skip"
    assert resolution is (ConflictResolution.SKIP if skip else ConflictResolution.TRANSFER)


# ----- end to end -----------------------------------------------------------------------


@settings(deadline=None, max_examples=100)
@given(
    files=st.integers(1, 5),
    modified=st.sets(st.integers(0, 4)),
    deleted=st.sets(st.integers(0, 4)),
    policy=st.sampled_from(["overwrite", "keep_both", "skip"]),
    deletion_sync=st.booleans(),
    feed=st.booleans(),
)
def test_conflict_policy_and_deletion_sync(
    files: int,
    modified: set[int],
    deleted: set[int],
    policy: ConflictPolicy,
    deletion_sync: bool,
    feed: bool,
) -> None:
    clock = TickClock()
    caps = FakeStorage.default_capabilities
    source = FakeStorage(
        clock=clock, capabilities=caps if feed else caps - {Capability.CHANGE_FEED}
    )
    dest = FakeStorage(clock=clock)
    docs = source.add_container("Docs")
    ids = [source.add_item(f"f{i}.txt", f"v1-{i}".encode(), docs.source_id).source_id
           for i in range(files)]  # fmt: skip
    pipe = Pipeline(
        source, dest, clock=clock, options={"conflict": policy, "deletion_sync": deletion_sync}
    )
    pipe.initial_pass()
    job = pipe.job()
    assert job.last_pass_at is not None and (job.delta_cursor is not None) == feed
    before = {p: dest.content(m.source_id) for p, m in dest.snapshot().items()}

    modified = {i for i in modified if i < files} - deleted
    deleted = {i for i in deleted if i < files}
    for i in modified:
        source.update_item(ids[i], f"v2-{i}".encode())
    for i in deleted:
        source.remove(ids[i])
    result = pipe.delta()
    assert result.strategy == ("change_feed" if feed else "timestamp")

    after = {p: dest.content(m.source_id) for p, m in dest.snapshot().items()}
    for i in range(files):
        path = f"/Docs/f{i}.txt"
        copy = f"/Docs/f{i} (1).txt"
        if i in deleted:
            assert (path in after) == (not deletion_sync), (i, after)
            assert copy not in after
        elif i in modified and policy == "overwrite":
            assert after[path] == f"v2-{i}".encode() and copy not in after
        elif i in modified and policy == "keep_both":
            assert after[path] == before[path] and after[copy] == f"v2-{i}".encode()
        else:  # unchanged, or modified under "skip"
            assert after[path] == before[path] and copy not in after
    assert "/Docs" in after

    items = {m.source_id: m for m in pipe.items()}
    with pipe.session() as session:
        deletes = {
            r.item_id
            for r in session.query(WriteRecord).filter(WriteRecord.action == WriteAction.DELETED)
        }
    expected = {items[ids[i]].id for i in deleted} if deletion_sync else set()
    assert deletes == expected
    for i in deleted:
        item = items[ids[i]]
        if deletion_sync:
            assert item.status is ItemStatus.SKIPPED and item.error_code == SOURCE_DELETED
    # The pass completed, so its position is committed and a second pass finds nothing.
    assert pipe.job().pass_started_at is None
    again = pipe.delta()
    assert (again.created, again.requeued, again.deleted, again.skipped) == (0, 0, 0, 0)
