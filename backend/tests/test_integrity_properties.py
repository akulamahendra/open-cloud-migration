"""Property test for integrity verification (task 4.10, design Property 8).

Feature: open-cloud-migration, Property 8: Integrity verification

For any transfer result, the item is marked done only if destination size equals source
size and, when both hashes exist, the hashes are equal.

**Validates: Requirements 2.8**

The pure :func:`ocm.engine.integrity.verify_integrity` is checked against an oracle built
from how the inputs were generated (algorithm names are spelled variants of known canonical
names). An end-to-end check runs :func:`ocm.engine.transfer.transfer_into` on in-memory
SQLite with the fake connectors and their ``hash_mismatch`` faults.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Literal

from hypothesis import given
from hypothesis import strategies as st
from sqlalchemy import create_engine, select, update
from sqlalchemy.orm import Session

from ocm.connectors.client import ConnectorClient, ConnectorRef
from ocm.connectors.fakes import FakeStorage
from ocm.connectors.interface import Capability, DestRef, TokenSet, WriteResult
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
from ocm.engine.enumerate import enumerate_into
from ocm.engine.integrity import INTEGRITY_MISMATCH, ExpectedContent, verify_integrity
from ocm.engine.transfer import transfer_into

# Canonical algorithm names; no two collide once case and -/_ are ignored.
ALGORITHMS = ["sha256", "sha1", "md5", "quickxorhash", "crc32c"]


@st.composite
def spelled(draw: st.DrawFn, canonical: str) -> str:
    """A spelling of ``canonical`` with random case and ``-``/``_`` separators."""
    out = []
    for ch in canonical:
        out.append(draw(st.sampled_from(["", "", "-", "_"])))
        out.append(ch.upper() if draw(st.booleans()) else ch)
    out.append(draw(st.sampled_from(["", "-", "_"])))
    return "".join(out)


# (canonical name or None, spelling as sent)
algorithm = st.one_of(
    st.just((None, None)),
    st.sampled_from(ALGORITHMS).flatmap(lambda c: spelled(c).map(lambda s: (c, s))),
)
# Small alphabets so equal values come up often.
hashes = st.one_of(st.none(), st.text(alphabet="ab", min_size=1, max_size=3))
sizes = st.integers(min_value=0, max_value=4)


def result(size: int, hash: str | None, algo: str | None) -> WriteResult:
    return WriteResult(DestRef("d", "/x"), "created", size=size, hash=hash, hash_algorithm=algo)


@given(sizes, hashes, algorithm, sizes, hashes, algorithm)
def test_verify_integrity_matches_oracle(
    exp_size: int,
    exp_hash: str | None,
    exp_algo: tuple[str | None, str | None],
    act_size: int,
    act_hash: str | None,
    act_algo: tuple[str | None, str | None],
) -> None:
    expected = ExpectedContent(exp_size, exp_hash, exp_algo[1])
    check = verify_integrity(expected, result(act_size, act_hash, act_algo[1]))

    comparable = exp_hash is not None and act_hash is not None and exp_algo[0] == act_algo[0]
    should_pass = exp_size == act_size and (not comparable or exp_hash == act_hash)
    assert check.hash_compared == comparable
    assert check.ok == should_pass
    assert check.error_code == (None if should_pass else INTEGRITY_MISMATCH)


@given(sizes, sizes, hashes, algorithm)
def test_converted_file_compares_streamed_size_only(
    streamed: int, act_size: int, act_hash: str | None, act_algo: tuple[str | None, str | None]
) -> None:
    # A converted file's expectation is the bytes streamed with no hash.
    check = verify_integrity(ExpectedContent(streamed), result(act_size, act_hash, act_algo[1]))

    assert not check.hash_compared
    assert check.ok == (streamed == act_size)


def _client(fake: FakeStorage) -> ConnectorClient:
    async def no_sleep(_: float) -> None:
        return None

    ref = ConnectorRef(DEFAULT_TENANT_ID, uuid.uuid4())
    return ConnectorClient(fake, TokenSet("token"), ref, sleep=no_sleep)


def _storage(hashed: bool) -> FakeStorage:
    caps = FakeStorage.default_capabilities
    return FakeStorage(capabilities=caps if hashed else caps - {Capability.HASH})


Fault = Literal["none", "read", "write"]


@given(
    content=st.binary(max_size=64),
    fault=st.sampled_from(["none", "read", "write"]),
    source_hashed=st.booleans(),
    dest_hashed=st.booleans(),
)
def test_transfer_done_only_when_integrity_holds(
    content: bytes, fault: Fault, source_hashed: bool, dest_hashed: bool
) -> None:
    source, dest = _storage(source_hashed), _storage(dest_hashed)
    meta = source.add_item("a.bin", content)
    engine = create_engine("sqlite://")
    try:
        Base.metadata.create_all(engine)
        with Session(engine) as session:
            session.add(
                Tenant(id=DEFAULT_TENANT_ID, name=DEFAULT_TENANT_NAME, slug=DEFAULT_TENANT_SLUG)
            )
            conns = [
                ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=n, type="f")
                for n in ("src", "dst")
            ]
            session.add_all(conns)
            session.flush()
            job = MigrationJob(
                tenant_id=DEFAULT_TENANT_ID,
                kind=JobKind.STORAGE,
                source_conn=conns[0].id,
                dest_conn=conns[1].id,
                options_json={},
            )
            session.add(job)
            session.commit()
            asyncio.run(enumerate_into(session, job, source, commit=True))
            item_id = session.scalars(
                select(MigrationItem.id).where(MigrationItem.source_id == meta.source_id)
            ).one()
            session.execute(
                update(MigrationItem)
                .where(MigrationItem.id == item_id)
                .values(status=ItemStatus.IN_PROGRESS, attempt=1)
            )
            session.commit()

        if fault != "none":
            (source if fault == "read" else dest).faults.hash_mismatch(fault)
        with Session(engine) as session:
            outcome = asyncio.run(
                transfer_into(session, item_id, 1, _client(source), _client(dest))
            )
    finally:
        engine.dispose()

    # Corruption flips the first byte (same size) or turns empty content into one byte.
    corrupted = fault != "none"
    detectable = corrupted and ((source_hashed and dest_hashed) or not content)
    if detectable:
        assert (outcome.status, outcome.error_code) == (ItemStatus.FAILED, INTEGRITY_MISMATCH)
    else:
        assert (outcome.status, outcome.error_code) == (ItemStatus.DONE, None)
    if outcome.status is ItemStatus.DONE:
        assert outcome.dest_id is not None
        stored = dest.content(outcome.dest_id)
        assert len(stored) == len(content)
        if not corrupted:
            assert stored == content
