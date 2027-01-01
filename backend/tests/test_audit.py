"""Tests for the hash-chained Audit_Log writer (task 2.4, Req 12.4, 12.5).

Runs on SQLite. Entries are re-read through a fresh session so hashes are checked against
stored values, not the objects the writer built.
"""

from __future__ import annotations

import hashlib
import itertools
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, delete, update
from sqlalchemy.orm import Session

from ocm.audit import (
    AuditLog,
    AuditLogAppendOnlyError,
    canonical_json,
    compute_entry_hash,
    entry_body,
    verify_chain,
)
from ocm.db import DEFAULT_TENANT_ID, AuditEntry, Base, Tenant

OTHER_TENANT_ID = uuid.UUID("00000000-0000-0000-0000-000000000002")


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    eng = create_engine(f"sqlite:///{(tmp_path / 'audit.db').as_posix()}")
    Base.metadata.create_all(eng)
    with Session(eng) as session:
        session.add_all(
            [
                Tenant(id=DEFAULT_TENANT_ID, name="Default", slug="default"),
                Tenant(id=OTHER_TENANT_ID, name="Other", slug="other"),
            ]
        )
        session.commit()
    yield eng
    eng.dispose()


def _record_many(engine: Engine, n: int, tenant_id: uuid.UUID = DEFAULT_TENANT_ID) -> list[int]:
    with Session(engine) as session:
        audit = AuditLog(session)
        ids = [audit.record("job.state", "admin@x", tenant_id=tenant_id, n=i).id for i in range(n)]
        session.commit()
    return ids


def test_first_entry_hash_matches_formula(engine: Engine) -> None:
    ts = datetime(2026, 1, 2, 3, 4, 5, 6, tzinfo=UTC)
    with Session(engine) as session:
        entry = AuditLog(session).record("plugin.install", "admin@x", ts=ts, name="p", ok=True)
        session.commit()
        expected_json = (
            '{"action":"plugin.install","actor":"admin@x",'
            '"details":{"name":"p","ok":true},'
            f'"tenant_id":"{DEFAULT_TENANT_ID}","ts":"2026-01-02T03:04:05.000006+00:00"}}'
        )
        assert entry.prev_hash is None
        assert entry.entry_hash == hashlib.sha256(expected_json.encode()).hexdigest()


def test_entries_link_to_predecessor(engine: Engine) -> None:
    _record_many(engine, 3)
    with Session(engine) as session:
        entries = list(AuditLog(session).entries())
        assert [e.details_json["n"] for e in entries] == [0, 1, 2]
        assert entries[0].prev_hash is None
        for prev, cur in itertools.pairwise(entries):
            assert cur.prev_hash == prev.entry_hash
            body = entry_body(
                tenant_id=cur.tenant_id,
                ts=cur.ts,
                actor=cur.actor,
                action=cur.action,
                details=cur.details_json,
            )
            assert (
                cur.entry_hash
                == hashlib.sha256((prev.entry_hash + canonical_json(body)).encode()).hexdigest()
            )
        result = verify_chain(session)
    assert result.ok
    assert result.entries_checked == 3
    assert result.head_hash == entries[-1].entry_hash


def test_chains_are_per_tenant(engine: Engine) -> None:
    _record_many(engine, 2)
    _record_many(engine, 2, OTHER_TENANT_ID)
    _record_many(engine, 1)
    with Session(engine) as session:
        audit = AuditLog(session)
        assert audit.count() == 3
        assert audit.count(OTHER_TENANT_ID) == 2
        assert next(audit.entries(OTHER_TENANT_ID)).prev_hash is None
        assert audit.verify().ok
        assert audit.verify(OTHER_TENANT_ID).ok


def test_empty_chain_verifies(engine: Engine) -> None:
    with Session(engine) as session:
        result = verify_chain(session)
    assert (result.ok, result.entries_checked, result.head_hash) == (True, 0, None)


@pytest.mark.parametrize(
    "values",
    [
        {"actor": "intruder@x"},
        {"action": "rollback"},
        {"details_json": {"n": 999}},
        {"ts": datetime(2000, 1, 1, tzinfo=UTC)},
        {"prev_hash": None},
    ],
)
def test_tampered_field_is_detected(engine: Engine, values: dict[str, Any]) -> None:
    ids = _record_many(engine, 3)
    with Session(engine) as session:
        # Core UPDATE bypasses the ORM guard, as a direct database edit would.
        session.execute(update(AuditEntry).where(AuditEntry.id == ids[1]).values(**values))
        session.commit()
    with Session(engine) as session:
        result = verify_chain(session)
    assert not result.ok
    assert result.first_bad_id == ids[1]
    assert result.entries_checked == 1


def test_entry_moved_to_another_tenant_is_detected(engine: Engine) -> None:
    ids = _record_many(engine, 3)
    with Session(engine) as session:
        session.execute(
            update(AuditEntry).where(AuditEntry.id == ids[1]).values(tenant_id=OTHER_TENANT_ID)
        )
        session.commit()
        assert verify_chain(session).first_bad_id == ids[2]
        assert verify_chain(session, OTHER_TENANT_ID).first_bad_id == ids[1]


def test_deleted_middle_entry_is_detected(engine: Engine) -> None:
    ids = _record_many(engine, 3)
    with Session(engine) as session:
        session.execute(delete(AuditEntry).where(AuditEntry.id == ids[1]))
        session.commit()
        result = verify_chain(session)
    assert (result.ok, result.first_bad_id, result.reason) == (
        False,
        ids[2],
        "prev_hash does not link",
    )


def test_expected_head_detects_truncated_tail(engine: Engine) -> None:
    ids = _record_many(engine, 3)
    with Session(engine) as session:
        head = verify_chain(session).head_hash
        session.execute(delete(AuditEntry).where(AuditEntry.id == ids[2]))
        session.commit()
        assert verify_chain(session).ok
        result = verify_chain(session, expected_head=head)
    assert not result.ok
    assert result.reason == "chain head does not match"


def test_orm_update_and_delete_are_rejected(engine: Engine) -> None:
    with Session(engine) as session:
        entry = AuditLog(session).record("login", "admin@x")
        session.commit()
        entry.actor = "someone-else"
        with pytest.raises(AuditLogAppendOnlyError):
            session.flush()
        session.rollback()
        session.delete(entry)
        with pytest.raises(AuditLogAppendOnlyError):
            session.flush()
        session.rollback()
        assert AuditLog(session).verify().entries_checked == 1


def test_repository_exposes_no_mutation_methods() -> None:
    public = {name for name in dir(AuditLog) if not name.startswith("_")}
    assert public == {"record", "entries", "count", "verify"}


@pytest.mark.parametrize(
    "details",
    [
        {"big": 1e20, "frac": 0.1, "neg_zero": -0.0, "int": 2**63, "tiny": 1.5e-10},
        {"text": 'naïve ✓ 日本語 "quoted" \\ \n', "empty": "", "none": None},
        {"nested": {"b": [1, {"z": True, "a": [None]}], "a": ()}},
        {"action": "shadowed-name", "actor": "also-ok"},
    ],
)
def test_details_round_trip_keeps_chain_valid(engine: Engine, details: dict[str, Any]) -> None:
    with Session(engine) as session:
        AuditLog(session).record("ai_request", "admin@x", **details)
        AuditLog(session).record("ai_request", "admin@x", **details)
        session.commit()
    with Session(engine) as session:
        assert verify_chain(session).ok


@pytest.mark.parametrize(
    ("details", "error"),
    [
        ({"x": float("nan")}, ValueError),
        ({"x": float("inf")}, ValueError),
        ({"x": {1: "int key"}}, TypeError),
        ({"x": {1, 2}}, TypeError),
        ({"x": b"bytes"}, TypeError),
    ],
)
def test_non_json_details_are_rejected(
    engine: Engine, details: dict[str, Any], error: type[Exception]
) -> None:
    with Session(engine) as session:
        with pytest.raises(error):
            AuditLog(session).record("x", "admin@x", **details)
        assert AuditLog(session).count() == 0


def test_invalid_arguments_are_rejected(engine: Engine) -> None:
    with Session(engine) as session:
        audit = AuditLog(session)
        with pytest.raises(ValueError, match="action"):
            audit.record("", "admin@x")
        with pytest.raises(ValueError, match="actor"):
            audit.record("x", "")
        with pytest.raises(ValueError, match="timezone"):
            audit.record("x", "admin@x", ts=datetime(2026, 1, 1))


def test_ts_is_normalized_to_utc(engine: Engine) -> None:
    local = datetime(2026, 3, 1, 12, 0, tzinfo=timezone(timedelta(hours=5, minutes=30)))
    with Session(engine) as session:
        AuditLog(session).record("x", "admin@x", ts=local)
        session.commit()
    with Session(engine) as session:
        entry = next(AuditLog(session).entries())
        assert entry.ts.replace(tzinfo=UTC) == local
        assert verify_chain(session).ok


def test_entries_time_range(engine: Engine) -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    with Session(engine) as session:
        audit = AuditLog(session)
        for day in range(3):
            audit.record("x", "admin@x", ts=base + timedelta(days=day), day=day)
        session.commit()
        selected = audit.entries(since=base + timedelta(days=1), until=base + timedelta(days=2))
        assert [e.details_json["day"] for e in selected] == [1]


def test_canonical_json_is_order_independent() -> None:
    assert canonical_json({"b": 1, "a": {"y": 2, "x": 1}}) == '{"a":{"x":1,"y":2},"b":1}'
    body = {"tenant_id": "t", "ts": "s", "actor": "a", "action": "x", "details": {}}
    assert compute_entry_hash(None, body) == compute_entry_hash("", body)
    assert compute_entry_hash("0" * 64, body) != compute_entry_hash(None, body)
