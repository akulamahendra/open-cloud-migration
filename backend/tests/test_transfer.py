"""Unit tests for transfer_item (task 4.9, Req 2.3-2.5, 2.8, 2.11, 8.1, 14.5).

Runs :func:`ocm.engine.transfer.transfer_into` on SQLite with the in-memory fake connectors
wrapped in real ConnectorClients. Items are enumerated with ``enumerate_into`` and claimed
the way the dispatcher will (``status='in_progress'``, ``attempt``) before each transfer.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, select, update
from sqlalchemy.orm import Session

from ocm.celery_app import celery_app
from ocm.config import get_settings
from ocm.connectors.client import ConnectorClient, ConnectorRef
from ocm.connectors.fakes import FakeStorage, SimulatedCrash
from ocm.connectors.interface import (
    Capability,
    ConnectorError,
    DestRef,
    ItemMeta,
    ProviderLimits,
    TokenSet,
    TransientConnectorError,
    WriteOptions,
    WriteResult,
)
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
    WriteAction,
    WriteRecord,
)
from ocm.db.session import get_engine
from ocm.engine import tasks, transfer
from ocm.engine.chunk_buffer import ChunkBuffer
from ocm.engine.control_store import InMemoryControlStore
from ocm.engine.enumerate import ItemSource, enumerate_into
from ocm.engine.format_converter import DOCX, GOOGLE_DOC, XLSX
from ocm.engine.integrity import ExpectedContent, verify_integrity
from ocm.engine.transfer import (
    INTEGRITY_MISMATCH,
    TransferOutcome,
    TransferSource,
    transfer_into,
)

T0 = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
T1 = datetime(2026, 2, 3, 4, 5, 6, tzinfo=UTC)
GOOGLE_FORM = "application/vnd.google-apps.form"
ALL_STORAGE = FakeStorage.default_capabilities | {Capability.EXPORT, Capability.NATIVE_IMPORT}


async def _no_sleep(_: float) -> None:
    return None


def client(fake: FakeStorage) -> ConnectorClient:
    ref = ConnectorRef(DEFAULT_TENANT_ID, uuid.uuid4())
    return ConnectorClient(fake, TokenSet("token"), ref, sleep=_no_sleep)


@pytest.fixture
def db_url(tmp_path: Path) -> str:
    return f"sqlite:///{(tmp_path / 'ocm.db').as_posix()}"


@pytest.fixture
def engine(db_url: str) -> Iterator[Engine]:
    engine = create_engine(db_url)
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            Tenant(id=DEFAULT_TENANT_ID, name=DEFAULT_TENANT_NAME, slug=DEFAULT_TENANT_SLUG)
        )
        session.commit()
    yield engine
    engine.dispose()


class Harness:
    def __init__(
        self,
        engine: Engine,
        source: FakeStorage,
        dest: FakeStorage,
        options: dict[str, Any] | None = None,
    ) -> None:
        self.engine, self.source, self.dest = engine, source, dest
        self.src_client, self.dst_client = client(source), client(dest)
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
                options_json=options or {},
            )
            session.add(job)
            session.commit()
            self.job_id = job.id
            self.conn_ids = (conns[0].id, conns[1].id)

    def enumerate(self) -> None:
        with Session(self.engine) as session:
            job = session.get(MigrationJob, self.job_id)
            assert job is not None
            asyncio.run(enumerate_into(session, job, self.source, commit=True))

    def item(self, source_id: str) -> MigrationItem:
        with Session(self.engine) as session:
            item = session.scalars(
                select(MigrationItem).where(
                    MigrationItem.job_id == self.job_id, MigrationItem.source_id == source_id
                )
            ).one()
            session.expunge(item)
            return item

    def claim(self, source_id: str, attempt: int = 1) -> uuid.UUID:
        item_id = self.item(source_id).id
        with Session(self.engine) as session:
            session.execute(
                update(MigrationItem)
                .where(MigrationItem.id == item_id)
                .values(status=ItemStatus.IN_PROGRESS, attempt=attempt)
            )
            session.commit()
        return item_id

    def transfer(
        self,
        source_id: str,
        attempt: int = 1,
        *,
        claim: bool = True,
        dest: transfer.TransferDestination | None = None,
    ) -> TransferOutcome:
        item_id = self.claim(source_id, attempt) if claim else self.item(source_id).id
        with Session(self.engine) as session:
            return asyncio.run(
                transfer_into(session, item_id, attempt, self.src_client, dest or self.dst_client)
            )

    def transfer_all(self) -> list[TransferOutcome]:
        """Transfer every source node, parents first (enumeration order)."""
        self.enumerate()
        return [self.transfer(meta.source_id) for meta in self.source.snapshot().values()]

    def write_records(self, source_id: str | None = None) -> list[WriteRecord]:
        with Session(self.engine) as session:
            stmt = select(WriteRecord)
            if source_id is not None:
                stmt = stmt.where(WriteRecord.item_id == self.item(source_id).id)
            return list(session.scalars(stmt).all())


def test_preserves_hierarchy_names_content_and_timestamps(engine: Engine) -> None:
    source = FakeStorage()
    docs = source.add_container("Docs")
    sub = source.add_container("Sub", docs.source_id)
    a = source.add_item("a.txt", b"hello", docs.source_id, created_at=T0, modified_at=T1)
    b = source.add_item("b.bin", b"\x00" * 10, sub.source_id, created_at=T0, modified_at=T1)
    h = Harness(engine, source, FakeStorage())

    outcomes = h.transfer_all()

    assert all(o.status is ItemStatus.DONE and o.applied for o in outcomes)
    snapshot = h.dest.snapshot()
    assert set(snapshot) == set(source.snapshot())
    for src in (a, b):
        dst = snapshot[src.path]
        assert h.dest.content(dst.source_id) == source.content(src.source_id)
        assert (dst.created_at, dst.modified_at) == (T0, T1)
        item = h.item(src.source_id)
        assert item.dest_id == dst.source_id
        assert item.dest_path == src.path
        assert item.dest_hash == dst.hash == src.hash
        assert item.error_code is None
    # One "created" WriteRecord per node, pointing at the destination object (Req 8.1).
    records = h.write_records()
    assert len(records) == len(snapshot)
    assert {r.action for r in records} == {WriteAction.CREATED}
    assert {r.dest_id for r in records} == {m.source_id for m in snapshot.values()}


def test_scope_root_parent_outside_job_lands_in_dest_root(engine: Engine) -> None:
    source = FakeStorage()
    docs = source.add_container("Docs")
    a = source.add_item("a.txt", b"a", docs.source_id)
    h = Harness(engine, source, FakeStorage())
    with Session(engine) as session:  # scope only the file, not its folder
        job = session.get(MigrationJob, h.job_id)
        assert job is not None
        job.scope_json = {"root_ids": [a.source_id]}
        session.commit()
    h.enumerate()

    outcome = h.transfer(a.source_id)

    assert outcome.status is ItemStatus.DONE
    assert set(h.dest.snapshot()) == {"/a.txt"}


def test_dest_root_option(engine: Engine) -> None:
    source = FakeStorage()
    a = source.add_item("a.txt", b"a")
    dest = FakeStorage()
    target = dest.add_container("Imported")
    h = Harness(engine, source, dest, {"dest_root": {"id": target.source_id, "path": "/Imported"}})
    h.enumerate()

    assert h.transfer(a.source_id).status is ItemStatus.DONE
    assert set(dest.snapshot()) == {"/Imported", "/Imported/a.txt"}


def test_parent_not_transferred_yet_or_failed(engine: Engine) -> None:
    source = FakeStorage()
    docs = source.add_container("Docs")
    a = source.add_item("a.txt", b"a", docs.source_id)
    h = Harness(engine, source, FakeStorage())
    h.enumerate()

    pending = h.transfer(a.source_id)
    assert (pending.status, pending.error_code) == (ItemStatus.FAILED, transfer.PARENT_PENDING)

    h.dest.faults.fail("write", lambda: ConnectorError(code="FORBIDDEN"), item_id=docs.source_id)
    assert h.transfer(docs.source_id).error_code == "FORBIDDEN"
    failed = h.transfer(a.source_id, attempt=2)
    assert (failed.status, failed.error_code) == (ItemStatus.FAILED, transfer.PARENT_FAILED)
    assert h.dest.snapshot() == {}


def test_google_native_exports_to_office(engine: Engine) -> None:
    source = FakeStorage(capabilities=ALL_STORAGE)
    doc = source.add_item("Plan", b"native", mime_type=GOOGLE_DOC)
    sheet = source.add_item(
        "Budget.xlsx", b"x", mime_type="application/vnd.google-apps.spreadsheet"
    )
    h = Harness(engine, source, FakeStorage())

    outcomes = h.transfer_all()

    assert [o.status for o in outcomes] == [ItemStatus.DONE, ItemStatus.DONE]
    snapshot = h.dest.snapshot()
    assert set(snapshot) == {"/Plan.docx", "/Budget.xlsx"}
    assert snapshot["/Plan.docx"].mime_type == DOCX
    assert snapshot["/Budget.xlsx"].mime_type == XLSX
    exported = h.dest.content(snapshot["/Plan.docx"].source_id)
    assert exported == f"export:{DOCX}\n".encode() + b"native"
    assert h.item(doc.source_id).dest_path == "/Plan.docx"
    assert h.item(sheet.source_id).status is ItemStatus.DONE


def test_unsupported_native_type_fails(engine: Engine) -> None:
    source = FakeStorage(capabilities=ALL_STORAGE)
    form = source.add_item("Survey", b"", mime_type=GOOGLE_FORM)
    h = Harness(engine, source, FakeStorage())
    h.enumerate()

    outcome = h.transfer(form.source_id)

    assert (outcome.status, outcome.error_code) == (ItemStatus.FAILED, transfer.UNSUPPORTED_FORMAT)
    assert h.dest.calls["write"] == 0


@pytest.mark.parametrize(
    ("enabled", "dest_caps", "expected_name", "expected_mime"),
    [
        (True, ALL_STORAGE, "Report", GOOGLE_DOC),
        (False, ALL_STORAGE, "Report.docx", DOCX),
        (True, FakeStorage.default_capabilities, "Report.docx", DOCX),
    ],
)
def test_office_to_google_native_only_when_enabled(
    engine: Engine,
    enabled: bool,
    dest_caps: frozenset[Capability],
    expected_name: str,
    expected_mime: str,
) -> None:
    source = FakeStorage()
    source.add_item("Report.docx", b"office bytes", mime_type=DOCX)
    dest = FakeStorage(capabilities=dest_caps)
    h = Harness(engine, source, dest, {"convert_to_native": enabled})

    [outcome] = h.transfer_all()

    assert outcome.status is ItemStatus.DONE
    [written] = dest.children()
    assert (written.name, written.mime_type) == (expected_name, expected_mime)


def _with_history(source: FakeStorage) -> ItemMeta:
    meta = source.add_item("doc.txt", b"v1")
    source.update_item(meta.source_id, b"v2-longer")
    source.update_item(meta.source_id, b"v3")
    return source.meta(meta.source_id)


def test_versions_transferred_oldest_first(engine: Engine) -> None:
    source = FakeStorage()
    meta = _with_history(source)
    h = Harness(engine, source, FakeStorage(), {"versions": True})

    [outcome] = h.transfer_all()

    assert outcome.status is ItemStatus.DONE
    assert outcome.dest_id is not None
    assert h.dest.version_contents(outcome.dest_id) == [b"v1", b"v2-longer"]
    assert h.dest.content(outcome.dest_id) == b"v3"
    assert h.dest.meta(outcome.dest_id).modified_at == meta.modified_at
    # Rollback needs only the first write: deleting the created object removes all versions.
    [record] = h.write_records(meta.source_id)
    assert (record.action, record.dest_id) == (WriteAction.CREATED, outcome.dest_id)


@pytest.mark.parametrize(
    ("options", "dest_caps"),
    [
        ({"versions": False}, FakeStorage.default_capabilities),
        ({"versions": True}, FakeStorage.default_capabilities - {Capability.VERSIONS}),
    ],
)
def test_versions_skipped_when_disabled_or_unsupported(
    engine: Engine, options: dict[str, Any], dest_caps: frozenset[Capability]
) -> None:
    source = FakeStorage()
    _with_history(source)
    h = Harness(engine, source, FakeStorage(capabilities=dest_caps), options)

    [outcome] = h.transfer_all()

    assert outcome.status is ItemStatus.DONE
    assert outcome.dest_id is not None
    assert h.dest.version_contents(outcome.dest_id) == []
    assert h.dest.content(outcome.dest_id) == b"v3"
    assert source.calls["read_version"] == 0


@pytest.mark.parametrize("op", ["read", "write"])
def test_hash_mismatch_fails_with_integrity_mismatch(engine: Engine, op: str) -> None:
    source = FakeStorage()
    a = source.add_item("a.txt", b"hello")
    h = Harness(engine, source, FakeStorage())
    h.enumerate()
    (source if op == "read" else h.dest).faults.hash_mismatch(op)  # type: ignore[arg-type]

    outcome = h.transfer(a.source_id)

    assert (outcome.status, outcome.error_code) == (ItemStatus.FAILED, INTEGRITY_MISMATCH)
    item = h.item(a.source_id)
    assert (item.status, item.error_code, item.dest_id) == ("failed", INTEGRITY_MISMATCH, None)
    # The object was written, so it is still recorded for rollback.
    [record] = h.write_records(a.source_id)
    assert record.action == WriteAction.CREATED


def test_size_mismatch_fails_with_integrity_mismatch(engine: Engine) -> None:
    source = FakeStorage(capabilities=FakeStorage.default_capabilities - {Capability.HASH})
    a = source.add_item("a.txt", b"hello")
    h = Harness(engine, source, FakeStorage())
    h.enumerate()
    source.update_item(a.source_id, b"changed after enumeration")

    outcome = h.transfer(a.source_id)

    assert (outcome.status, outcome.error_code) == (ItemStatus.FAILED, INTEGRITY_MISMATCH)


def test_hash_not_compared_when_destination_has_none(engine: Engine) -> None:
    source = FakeStorage()
    a = source.add_item("a.txt", b"hello")
    dest = FakeStorage(capabilities=FakeStorage.default_capabilities - {Capability.HASH})
    h = Harness(engine, source, dest)
    h.enumerate()
    dest.faults.hash_mismatch("write")  # same size, different bytes, no destination hash

    assert h.transfer(a.source_id).status is ItemStatus.DONE


def test_overwrite_records_prior_version(engine: Engine) -> None:
    source = FakeStorage()
    a = source.add_item("a.txt", b"new")
    dest = FakeStorage()
    old = dest.add_item("a.txt", b"old")
    h = Harness(engine, source, dest)

    [outcome] = h.transfer_all()

    assert outcome.status is ItemStatus.DONE
    assert dest.content(old.source_id) == b"new"
    [record] = h.write_records(a.source_id)
    assert record.action == WriteAction.OVERWRITTEN
    assert record.dest_id == old.source_id
    assert record.prior_version_id == dest.version_ids(old.source_id)[-1]


def test_conflict_skip_marks_item_skipped_without_write_record(engine: Engine) -> None:
    source = FakeStorage()
    a = source.add_item("a.txt", b"new")
    dest = FakeStorage()
    old = dest.add_item("a.txt", b"old")
    h = Harness(engine, source, dest, {"conflict": "skip"})

    [outcome] = h.transfer_all()

    assert (outcome.status, outcome.dest_id) == (ItemStatus.SKIPPED, old.source_id)
    assert dest.content(old.source_id) == b"old"
    assert h.write_records(a.source_id) == []


def test_keep_both_writes_versions_to_the_renamed_object(engine: Engine) -> None:
    source = FakeStorage()
    _with_history(source)
    dest = FakeStorage()
    existing = dest.add_item("doc.txt", b"theirs")
    h = Harness(engine, source, dest, {"conflict": "keep_both", "versions": True})

    [outcome] = h.transfer_all()

    assert outcome.status is ItemStatus.DONE
    assert outcome.dest_id is not None
    assert dest.meta(outcome.dest_id).name == "doc (1).txt"
    assert dest.version_contents(outcome.dest_id) == [b"v1", b"v2-longer"]
    assert dest.content(existing.source_id) == b"theirs"


def test_path_too_long_and_sanitized_name(engine: Engine) -> None:
    source = FakeStorage()
    bad = source.add_item("a:b.txt", b"x")
    long = source.add_item("x" * 40, b"x")
    limits = ProviderLimits(max_path_length=20, invalid_chars=frozenset(":"))
    h = Harness(engine, source, FakeStorage(limits=limits))
    h.enumerate()

    ok = h.transfer(bad.source_id)
    too_long = h.transfer(long.source_id)

    assert ok.status is ItemStatus.DONE
    item = h.item(bad.source_id)
    assert (item.dest_path, item.original_name) == ("/a_b.txt", "a:b.txt")
    assert (too_long.status, too_long.error_code) == (ItemStatus.FAILED, "PATH_TOO_LONG")
    assert h.item(long.source_id).dest_path == "/" + "x" * 40
    assert h.dest.calls["write"] == 1


def test_connector_error_fails_item_with_its_code(engine: Engine) -> None:
    source = FakeStorage()
    a = source.add_item("a.txt", b"x")
    h = Harness(engine, source, FakeStorage())
    h.enumerate()
    source.faults.fail("read", lambda: ConnectorError(code="FORBIDDEN"))

    outcome = h.transfer(a.source_id)

    assert (outcome.status, outcome.error_code) == (ItemStatus.FAILED, "FORBIDDEN")
    assert h.write_records() == []


def test_transient_failure_mid_stream_retries_the_write_with_fresh_content(
    engine: Engine,
) -> None:
    source = FakeStorage()
    data = bytes(range(256)) * 5
    a = source.add_item("a.bin", data)
    h = Harness(engine, source, FakeStorage(), {"chunk_size": 100})
    h.enumerate()
    # The read fails after 2 chunks; ConnectorClient retries the whole write.
    source.faults.fail("read", TransientConnectorError, after=2)

    outcome = h.transfer(a.source_id)

    assert outcome.status is ItemStatus.DONE
    assert outcome.dest_id is not None
    assert h.dest.content(outcome.dest_id) == data
    assert (source.calls["read"], h.dest.calls["write"]) == (2, 2)


def test_non_retryable_failure_mid_stream_fails_the_item(engine: Engine) -> None:
    source = FakeStorage()
    a = source.add_item("a.bin", b"x" * 500)
    h = Harness(engine, source, FakeStorage(), {"chunk_size": 100})
    h.enumerate()
    source.faults.fail("read", lambda: ConnectorError("boom"), after=2)

    outcome = h.transfer(a.source_id)

    assert (outcome.status, outcome.error_code) == (ItemStatus.FAILED, "CONNECTOR_ERROR")
    assert h.dest.snapshot() == {}


def test_resumable_upload_requires_destination_capability(engine: Engine) -> None:
    source = FakeStorage()
    a = source.add_item("big.bin", b"x" * 64)
    limits = ProviderLimits(max_path_length=400, simple_upload_limit=10)
    dest = FakeStorage(
        limits=limits,
        capabilities=FakeStorage.default_capabilities - {Capability.RESUMABLE_UPLOAD},
    )
    h = Harness(engine, source, dest)
    h.enumerate()

    outcome = h.transfer(a.source_id)

    assert (outcome.status, outcome.error_code) == (ItemStatus.FAILED, "CAPABILITY_NOT_SUPPORTED")


class RecordingDest:
    """Delegates to a real ConnectorClient and records the WriteOptions of each write."""

    def __init__(self, inner: ConnectorClient, on_write: Any = None) -> None:
        self.inner, self.on_write = inner, on_write
        self.opts: list[WriteOptions] = []

    def supports(self, capability: Capability) -> bool:
        return self.inner.supports(capability)

    def limits(self) -> ProviderLimits:
        return self.inner.limits()

    async def write(
        self, parent: DestRef, meta: ItemMeta, data: Any, opts: WriteOptions
    ) -> WriteResult:
        self.opts.append(opts)
        if self.on_write is not None:
            self.on_write()
        return await self.inner.write(parent, meta, data, opts)


def test_resumable_upload_used_above_simple_limit(engine: Engine) -> None:
    source = FakeStorage()
    a = source.add_item("big.bin", b"x" * 64)
    small = source.add_item("small.bin", b"x")
    dest = FakeStorage(limits=ProviderLimits(max_path_length=400, simple_upload_limit=10))
    h = Harness(engine, source, dest)
    h.enumerate()
    recorder = RecordingDest(h.dst_client)

    assert h.transfer(a.source_id, dest=recorder).status is ItemStatus.DONE
    assert h.transfer(small.source_id, dest=recorder).status is ItemStatus.DONE
    assert [o.resumable for o in recorder.opts] == [True, False]


def test_stale_attempt_does_nothing(engine: Engine) -> None:
    source = FakeStorage()
    a = source.add_item("a.txt", b"x")
    h = Harness(engine, source, FakeStorage())
    h.enumerate()
    item_id = h.claim(a.source_id, attempt=2)

    with Session(engine) as session:
        outcome = asyncio.run(transfer_into(session, item_id, 1, h.src_client, h.dst_client))
    not_claimed = h.transfer(a.source_id, claim=False)  # still attempt 2, called with 1

    for o in (outcome, not_claimed):
        assert (o.applied, o.status) == (False, ItemStatus.IN_PROGRESS)
    assert h.dest.calls["write"] == 0
    assert h.item(a.source_id).attempt == 2


def test_conditional_update_loses_to_a_newer_attempt(engine: Engine) -> None:
    source = FakeStorage()
    a = source.add_item("a.txt", b"x")
    h = Harness(engine, source, FakeStorage())
    h.enumerate()

    def reclaim() -> None:  # the lease expired and another worker claimed attempt 2
        with Session(engine) as session:
            session.execute(update(MigrationItem).values(attempt=2))
            session.commit()

    outcome = h.transfer(a.source_id, dest=RecordingDest(h.dst_client, reclaim))

    assert (outcome.applied, outcome.status) == (False, ItemStatus.IN_PROGRESS)
    item = h.item(a.source_id)
    assert (item.status, item.attempt, item.dest_id) == ("in_progress", 2, None)
    assert len(h.write_records(a.source_id)) == 1  # the object exists, so it is recorded


def test_invalid_job_options_fail_the_item(engine: Engine) -> None:
    source = FakeStorage()
    a = source.add_item("a.txt", b"x")
    h = Harness(engine, source, FakeStorage(), {"conflict": "merge"})
    h.enumerate()

    outcome = h.transfer(a.source_id)

    assert (outcome.status, outcome.error_code) == (ItemStatus.FAILED, transfer.INVALID_OPTIONS)


def test_chunk_buffer_released_on_every_terminal_path(
    engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    buffers: list[ChunkBuffer] = []

    class TrackedBuffer(ChunkBuffer):
        def __init__(self, capacity: int) -> None:
            super().__init__(capacity)
            buffers.append(self)

    monkeypatch.setattr(transfer, "ChunkBuffer", TrackedBuffer)
    source = FakeStorage()
    names = ["done", "mismatch", "error", "crash"]
    items = {n: source.add_item(n, b"content" * 10) for n in names}
    h = Harness(engine, source, FakeStorage(), {"chunk_size": 16})
    h.enumerate()
    h.dest.faults.hash_mismatch("write", item_id=items["mismatch"].source_id)
    h.dest.faults.fail("write", ConnectorError, item_id=items["error"].source_id)
    source.faults.crash("read", after=1, item_id=items["crash"].source_id)

    statuses = [h.transfer(items[n].source_id).status for n in names[:3]]
    with pytest.raises(SimulatedCrash):
        h.transfer(items["crash"].source_id)

    assert statuses == [ItemStatus.DONE, ItemStatus.FAILED, ItemStatus.FAILED]
    assert len(buffers) == 4
    assert all(b.released and b.held == 0 and b.peak <= 16 for b in buffers)
    assert h.item(items["crash"].source_id).status == "in_progress"  # for lease reset


def test_verify_integrity_examples() -> None:
    result = WriteResult(
        DestRef("d", "/a"), "created", size=3, hash="abc", hash_algorithm="SHA-256"
    )
    assert verify_integrity(ExpectedContent(3, "abc", "sha256"), result).ok
    assert not verify_integrity(ExpectedContent(4, "abc", "sha256"), result).ok
    mismatch = verify_integrity(ExpectedContent(3, "xyz", "sha256"), result)
    assert (mismatch.ok, mismatch.error_code) == (False, INTEGRITY_MISMATCH)
    other_algorithm = verify_integrity(ExpectedContent(3, "xyz", "md5"), result)
    assert other_algorithm.ok and not other_algorithm.hash_compared
    assert verify_integrity(ExpectedContent(3), result).ok


def test_client_satisfies_transfer_protocols() -> None:
    src: TransferSource = client(FakeStorage())
    dst: transfer.TransferDestination = client(FakeStorage())
    assert src.supports(Capability.HASH) and dst.supports(Capability.HASH)


def test_transfer_item_celery_task(
    engine: Engine, db_url: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = FakeStorage()
    a = source.add_item("a.txt", b"x")
    h = Harness(engine, source, FakeStorage())
    h.enumerate()
    item_id = h.claim(a.source_id)
    clients = {h.conn_ids[0]: h.src_client, h.conn_ids[1]: h.dst_client}

    async def resolver(session: Session, instance: ConnectorInstance) -> ItemSource:
        return clients[instance.id]

    monkeypatch.setenv("OCM_DATABASE_URL", db_url)
    get_settings.cache_clear()
    get_engine.cache_clear()
    tasks.set_connector_resolver(resolver)
    dispatched: list[uuid.UUID] = []
    tasks.set_engine_runtime(
        tasks.EngineRuntime(
            store=InMemoryControlStore(),
            enqueue_transfer=lambda _item, _attempt: None,
            schedule_dispatch=dispatched.append,
        )
    )
    try:
        assert tasks.transfer_item.name in celery_app.tasks
        out = tasks.transfer_item(str(item_id), 1)
        again = tasks.transfer_item(str(item_id), 1)
    finally:
        tasks.set_connector_resolver(None)
        tasks.set_engine_runtime(None)
        get_engine().dispose()
        get_engine.cache_clear()
        get_settings.cache_clear()

    assert out["status"] == "done" and out["applied"] is True
    assert again == {"status": "done", "error_code": None, "dest_id": None, "applied": False}
    assert h.dest.calls["write"] == 1
    assert dispatched == [h.job_id]  # only the applied run schedules the next dispatch


def test_run_transfer_item_requires_connector_clients(engine: Engine) -> None:
    source = FakeStorage()
    a = source.add_item("a.txt", b"x")
    h = Harness(engine, source, FakeStorage())
    h.enumerate()
    item_id = h.claim(a.source_id)

    async def resolver(session: Session, instance: ConnectorInstance) -> ItemSource:
        return source

    with pytest.raises(TypeError, match="ConnectorClient"):
        asyncio.run(tasks.run_transfer_item(item_id, 1, lambda: Session(engine), resolver))
    with pytest.raises(transfer.MigrationItemNotFoundError):
        asyncio.run(tasks.run_transfer_item(uuid.uuid4(), 1, lambda: Session(engine), resolver))
