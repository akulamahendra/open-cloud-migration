"""Self-healing properties (tasks 34.2, 34.3).

- Property 45: Self-healing executes only allowlisted actions, bounded (Req 23.1, 23.3, 23.6).
- Property 37: Allowlist versioning and remediation safety (Req 18.8, 23.4, 23.7).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from ocm.ai.allowlist import AllowlistStore
from ocm.db import DEFAULT_TENANT_ID, AuditEntry, Base, ConnectorInstance, Tenant
from ocm.db.automation import Remediation, RemediationStatus
from ocm.db.models import ItemStatus, JobKind, MigrationItem, MigrationJob
from ocm.engine.retry import HandoffEvent
from ocm.healing.allowlist import (
    ACTION_EFFECTS,
    DEFAULT_ENTRIES,
    FORBIDDEN_EFFECTS,
    KNOWN_EFFECTS,
    InvalidRemediationAllowlistError,
    RemediationAllowlistStore,
    validate_entries,
)
from ocm.healing.classifier import UNCLASSIFIED, classify_by_rules
from ocm.healing.controller import ACTOR, MAX_ATTEMPTS, SelfHealingController

ERROR_CODES = (
    "INVALID_NAME",
    "PATH_TOO_LONG",
    "RATE_LIMITED",
    "HTTP_503",
    "AUTH_EXPIRED",
    "TRANSIENT",
    "LEASE_EXPIRED",
    "FILE_TOO_LARGE",
    "CONFLICT",
    "SOMETHING_ODD",
    None,
)


@contextmanager
def _db() -> Iterator[Session]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    try:
        with Session(engine) as session:
            session.add(Tenant(id=DEFAULT_TENANT_ID, name="Default", slug="default"))
            session.flush()
            yield session
    finally:
        engine.dispose()


def _failed_item(session: Session, error_code: str | None, self_healing: bool) -> MigrationItem:
    conns = [
        ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=f"c{n}-{uuid.uuid4().hex[:6]}",
                          type="fake")
        for n in range(2)
    ]  # fmt: skip
    session.add_all(conns)
    session.flush()
    job = MigrationJob(
        tenant_id=DEFAULT_TENANT_ID,
        kind=JobKind.STORAGE,
        source_conn=conns[0].id,
        dest_conn=conns[1].id,
        self_healing=self_healing,
    )
    session.add(job)
    session.flush()
    item = MigrationItem(
        tenant_id=DEFAULT_TENANT_ID,
        job_id=job.id,
        source_id="s1",
        source_path="/a/b.txt",
        type="file",
        size=10,
        status=ItemStatus.FAILED,
        error_code=error_code,
        failure_count=3,
    )
    session.add(item)
    session.flush()
    return item


def _event(item: MigrationItem) -> HandoffEvent:
    return HandoffEvent(DEFAULT_TENANT_ID, item.job_id, item.id, item.attempt, item.error_code)


def _healing_audit(session: Session) -> list[AuditEntry]:
    return list(
        session.scalars(
            select(AuditEntry)
            .where(AuditEntry.action.like("remediation.%"))
            .order_by(AuditEntry.id)
        )
    )


# ----- Property 45 ------------------------------------------------------------------------


@settings(max_examples=100, deadline=None)
@given(
    st.sampled_from(ERROR_CODES),
    st.lists(st.sampled_from([e.error_class for e in DEFAULT_ENTRIES]), unique=True),
    st.booleans(),
    st.integers(1, 7),
)
def test_property_45_only_allowlisted_actions_run_and_are_bounded(
    error_code: str | None, allowed: list[str], enabled: bool, failures: int
) -> None:
    """Feature: open-cloud-migration, Property 45: Self-healing executes only allowlisted
    actions, bounded."""
    with _db() as session:
        entries = [e for e in DEFAULT_ENTRIES if e.error_class in allowed]
        if entries != list(DEFAULT_ENTRIES):
            RemediationAllowlistStore(session).save(DEFAULT_TENANT_ID, entries, actor="admin")
        item = _failed_item(session, error_code, enabled)
        controller = SelfHealingController(session)
        error_class = classify_by_rules(error_code) or UNCLASSIFIED
        entry = next((e for e in entries if e.error_class == error_class), None)

        statuses = []
        for _ in range(failures):
            # The item failed (again); the engine hands it to self-healing.
            item.status, item.error_code = ItemStatus.FAILED, error_code
            session.flush()
            outcome = controller.handle(_event(item))
            statuses.append(outcome.status)
            if outcome.status == "executed":
                assert outcome.action == (entry.action if entry else None)
                assert item.status is ItemStatus.PENDING  # re-queued by the action

        rows = session.scalars(select(Remediation).where(Remediation.item_id == item.id)).all()
        audit = _healing_audit(session)
        if not enabled:
            assert set(statuses) == {"skipped"} and rows == [] and audit == []
            return
        assert all(e.actor == ACTOR for e in audit)
        assert all(e.details_json["item_id"] == str(item.id) for e in audit)
        if entry is None:
            # Not allowlisted: held once for confirmation, never executed (23.3).
            assert statuses[0] == "held" and set(statuses[1:]) <= {"skipped"}
            assert [r.status for r in rows] == [RemediationStatus.HELD]
            assert item.status is ItemStatus.FAILED
            assert [e.action for e in audit] == ["remediation.held"]
            return
        executed = min(failures, MAX_ATTEMPTS)
        assert statuses[:executed] == ["executed"] * executed
        assert len(rows) == 1 and rows[0].action == entry.action
        assert rows[0].attempts == executed
        if failures > MAX_ATTEMPTS:
            # The same action failed 3 times: stopped, the item stays failed (23.6).
            assert statuses[MAX_ATTEMPTS] == "exhausted"
            assert set(statuses[MAX_ATTEMPTS + 1 :]) <= {"skipped"}
            assert rows[0].status is RemediationStatus.FAILED
            assert item.status is ItemStatus.FAILED
            assert len(audit) == MAX_ATTEMPTS + 1
        else:
            assert rows[0].status is RemediationStatus.EXECUTED
            assert len(audit) == executed
        for entry_ in audit:
            assert entry_.details_json["error_class"] == error_class


def test_held_remediation_executes_after_confirmation_and_rejection_stops() -> None:
    with _db() as session:
        item = _failed_item(session, "SOMETHING_ODD", True)
        controller = SelfHealingController(session)
        held = controller.handle(_event(item))
        assert held.status == "held" and held.action == "retry_transient"
        row = session.get(Remediation, held.remediation_id)
        assert row is not None
        controller.confirm(row, "admin@example.com", approve=True)
        assert row.status is RemediationStatus.EXECUTED and item.status is ItemStatus.PENDING
        other = _failed_item(session, "SOMETHING_ODD", True)
        second = controller.handle(_event(other))
        row2 = session.get(Remediation, second.remediation_id)
        assert row2 is not None
        controller.confirm(row2, "admin@example.com", approve=False)
        assert row2.status is RemediationStatus.REJECTED and other.status is ItemStatus.FAILED
        assert controller.handle(_event(other)).status == "skipped"


# ----- Property 37 ------------------------------------------------------------------------

_entry = st.fixed_dictionaries(
    {
        "error_class": st.sampled_from(["throttled", "path_too_long", "conflict", "quota"]),
        "action": st.sampled_from([*ACTION_EFFECTS, "delete_destination_item"]),
    },
    optional={"effects": st.lists(st.sampled_from(sorted(KNOWN_EFFECTS)), max_size=4, unique=True)},
)
_edit = st.one_of(
    st.tuples(
        st.just("metadata"), st.lists(st.sampled_from(["a.id", "b.email", "tz"]), max_size=3)
    ),
    st.tuples(st.just("remediation"), st.lists(_entry, max_size=3)),
)


def _expected_valid(entries: list[dict[str, Any]]) -> bool:
    classes = [e["error_class"] for e in entries]
    if len(set(classes)) != len(classes):
        return False
    for e in entries:
        own = ACTION_EFFECTS.get(e["action"])
        if own is None:
            return False
        effects = set(e.get("effects", own))
        if (effects | own) & FORBIDDEN_EFFECTS or not own <= effects:
            return False
    return True


@settings(max_examples=100, deadline=None)
@given(st.lists(_edit, min_size=1, max_size=6))
def test_property_37_allowlist_versions_and_remediation_safety(
    edits: list[tuple[str, list[Any]]],
) -> None:
    """Feature: open-cloud-migration, Property 37: Allowlist versioning and remediation
    safety."""
    with _db() as session:
        seen: dict[str, list[int]] = {"metadata": [0], "remediation": [0]}
        for kind, payload in edits:
            audit_before = len(session.scalars(select(AuditEntry)).all())
            if kind == "metadata":
                version = (
                    AllowlistStore(session)
                    .save(DEFAULT_TENANT_ID, payload, 1024, actor="admin")
                    .version
                )
                action = "ai.allowlist_updated"
            else:
                store = RemediationAllowlistStore(session)
                if not _expected_valid(payload):
                    with pytest.raises(InvalidRemediationAllowlistError):
                        store.save(DEFAULT_TENANT_ID, payload, actor="admin")
                    assert len(session.scalars(select(AuditEntry)).all()) == audit_before
                    assert store.active(DEFAULT_TENANT_ID).version == seen[kind][-1]
                    continue
                version = store.save(DEFAULT_TENANT_ID, payload, actor="admin").version
                action = "self_healing.allowlist_updated"
                active = store.active(DEFAULT_TENANT_ID)
                for e in active.entries:
                    assert not set(e.effects) & FORBIDDEN_EFFECTS
            assert version > max(seen[kind])
            seen[kind].append(version)
            new = session.scalars(select(AuditEntry).order_by(AuditEntry.id)).all()[audit_before:]
            assert [e.action for e in new] == [action]
            assert new[0].details_json["version"] == version


def test_validator_rejects_delete_and_permission_effects() -> None:
    for effect in sorted(FORBIDDEN_EFFECTS):
        with pytest.raises(InvalidRemediationAllowlistError):
            validate_entries(
                [{"error_class": "x", "action": "retry_transient", "effects": ["requeue", effect]}]
            )
    assert [e.action for e in validate_entries(DEFAULT_ENTRIES)] == [
        "rename_invalid_chars",
        "shorten_path",
        "requeue_with_backoff",
        "refresh_token",
        "retry_transient",
    ]
