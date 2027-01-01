"""Stateful property test for Batch rollback (task 15.6).

Feature: open-cloud-migration, Property 22: Rollback restores reversible state and
partitions the batch

Jobs migrate a source tree onto a destination that may already hold files of the same
names (overwrites) and permissions; the destination may or may not keep versions, and a
job may send sharing notifications. Batches are rolled back newest first. After each
rollback, every path not touched by an irreversible item has the content and permissions it
had before that batch, and the preview partitions the batch.
"""

from __future__ import annotations

import asyncio
import uuid
from dataclasses import dataclass

from hypothesis import settings
from hypothesis import strategies as st
from hypothesis.stateful import RuleBasedStateMachine, invariant, precondition, rule
from sqlalchemy import Engine

from ocm.connectors.fakes import FakeStorage
from ocm.connectors.interface import Capability, ItemType, Permission
from ocm.db import BatchStatus
from ocm.db.models import Batch
from ocm.engine.rollback import NO_PRIOR_VERSION, NOTIFICATION_SENT, RollbackService
from tests.engine_harness import Pipeline, TickClock, memory_engine

NAMES = [f"f{i}.txt" for i in range(4)]
ANYONE = Permission("anyone", "reader", principal_type="anyone")

State = dict[str, tuple[bytes, tuple[tuple[str, str], ...]]]


def snapshot(fake: FakeStorage) -> State:
    out: State = {}
    for path, meta in fake.snapshot().items():
        data = b"" if meta.type is ItemType.FOLDER else fake.content(meta.source_id)
        perms = tuple(sorted((p.principal, p.role) for p in fake.permissions_of(meta.source_id)))
        out[path] = (data, perms)
    return out


@dataclass
class Migrated:
    pipe: Pipeline
    batch_id: uuid.UUID
    before: State


class RollbackMachine(RuleBasedStateMachine):
    def __init__(self) -> None:
        super().__init__()
        self.clock = TickClock()
        self.engine: Engine = memory_engine()
        self.source = FakeStorage(clock=self.clock)
        self.docs = self.source.add_container("Docs").source_id
        self.versions = True
        self.dest = FakeStorage(clock=self.clock)
        self.dest_docs: str | None = None
        self.batches: list[Migrated] = []
        self.counter = 0

    @precondition(lambda self: not self.batches)
    @rule(versions=st.booleans())
    def configure_destination(self, versions: bool) -> None:
        """Before any batch: whether the destination keeps versions."""
        caps = FakeStorage.default_capabilities
        self.versions = versions
        self.dest = FakeStorage(
            clock=self.clock, capabilities=caps if versions else caps - {Capability.VERSIONS}
        )
        self.dest_docs = None

    @precondition(lambda self: not self.batches)
    @rule(name=st.sampled_from(NAMES), data=st.binary(min_size=1, max_size=6), shared=st.booleans())
    def add_existing_destination_file(self, name: str, data: bytes, shared: bool) -> None:
        if self.dest_docs is None:
            self.dest_docs = self.dest.add_container("Docs").source_id
        if self.dest.find(f"/Docs/{name}") is None:
            meta = self.dest.add_item(name, data, self.dest_docs)
            if shared:
                self.dest.set_permissions(meta.source_id, [Permission("old@dst", "writer")])

    @rule(name=st.sampled_from(NAMES), data=st.binary(min_size=1, max_size=6), shared=st.booleans())
    def change_source_file(self, name: str, data: bytes, shared: bool) -> None:
        existing = self.source.find(f"/Docs/{name}")
        if existing is None:
            meta = self.source.add_item(name, data, self.docs)
        else:
            meta = self.source.update_item(existing.source_id, data)
        self.source.set_permissions(meta.source_id, [ANYONE] if shared else [])

    @precondition(lambda self: len(self.batches) < 3)
    @rule(notify=st.booleans())
    def migrate_batch(self, notify: bool) -> None:
        before = snapshot(self.dest)
        self.counter += 1
        pipe = Pipeline(
            self.source,
            self.dest,
            clock=self.clock,
            engine=self.engine,
            options={
                "conflict": "overwrite",
                "permissions": True,
                "external_sharing": True,  # "anyone" links count as external
                "notifications": notify,
            },
        )
        pipe.initial_pass()
        self.batches.append(Migrated(pipe, pipe.batch_of_all(f"b{self.counter}"), before))

    @precondition(lambda self: bool(self.batches))
    @rule()
    def roll_back_newest_batch(self) -> None:
        migrated = self.batches.pop()
        service = RollbackService(clock=self.clock)
        pipe = migrated.pipe
        with pipe.session() as session:
            preview = service.preview(session, migrated.batch_id)
        items = {i.id: i for i in pipe.items()}
        # The preview partitions the Batch.
        ids = [p.item_id for p in preview.items]
        assert sorted(ids) == sorted(items) and len(set(ids)) == len(ids)
        rev = {p.item_id for p in preview.reversible}
        irr = {p.item_id for p in preview.irreversible}
        assert rev | irr == set(items) and not rev & irr
        for plan in preview.irreversible:
            assert set(plan.reasons) <= {NO_PRIOR_VERSION, NOTIFICATION_SENT}
        touched = {items[i].dest_path for i in irr}

        with pipe.session() as session:
            report = asyncio.run(
                service.execute(session, migrated.batch_id, pipe.clients[pipe.dest_conn])
            )
        assert report.reversible == len(rev) and report.irreversible == len(irr)
        assert report.counts()["failed"] == 0

        after = snapshot(self.dest)
        for path in set(migrated.before) | set(after):
            if path in touched:
                continue
            assert after.get(path) == migrated.before.get(path), (path, self.versions)
        with pipe.session() as session:
            batch = session.get(Batch, migrated.batch_id)
            assert batch is not None and batch.status is BatchStatus.ROLLED_BACK
            # A second preview finds nothing left to reverse.
            again = service.preview(session, migrated.batch_id)
        assert all(not p.record_ids for p in again.items)

    @invariant()
    def destination_is_consistent(self) -> None:
        for path in self.dest.snapshot():
            parent = path.rsplit("/", 1)[0] or "/"
            assert parent == "/" or self.dest.find(parent) is not None


TestRollback = RollbackMachine.TestCase
TestRollback.settings = settings(max_examples=100, stateful_step_count=10, deadline=None)
