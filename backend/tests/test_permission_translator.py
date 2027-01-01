"""Unit tests for PermissionTranslator and its use in transfers (task 13.5; Req 6.1-6.5)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import Engine, create_engine, select
from sqlalchemy.orm import Session

from ocm.connectors.fakes import FakeStorage
from ocm.connectors.interface import Permission
from ocm.db import DEFAULT_TENANT_ID, DEFAULT_TENANT_NAME, DEFAULT_TENANT_SLUG, Base, Tenant
from ocm.db.mapping import MappingMethod, UserMapping
from ocm.db.models import ItemStatus
from ocm.db.permissions import PermissionOutcome, PermissionRecord
from ocm.engine.transfer import INVALID_OPTIONS
from ocm.mapping.formats import identity_key
from ocm.mapping.permissions import (
    EXTERNAL_SHARING_DISABLED,
    NO_EQUIVALENT_ROLE,
    PermissionOptions,
    PermissionTranslator,
    PrincipalMap,
    ProviderRoles,
    RoleTable,
)
from tests.test_transfer import Harness


@pytest.fixture
def engine(tmp_path: Path) -> Iterator[Engine]:
    engine = create_engine(f"sqlite:///{(tmp_path / 'ocm.db').as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(
            Tenant(id=DEFAULT_TENANT_ID, name=DEFAULT_TENANT_NAME, slug=DEFAULT_TENANT_SLUG)
        )
        session.commit()
    yield engine
    engine.dispose()


def test_default_google_to_onedrive_table() -> None:
    table = RoleTable.for_pair("google_drive", "onedrive")
    assert table.translate("writer").dest_role == "write"
    assert table.translate("writer").downgraded is False
    assert table.translate("reader").dest_role == "read"
    # No commenter or grantable owner in OneDrive: the highest role at or below, downgraded.
    assert (table.translate("commenter").dest_role, table.translate("commenter").downgraded) == (
        "read",
        True,
    )
    assert table.translate("owner").dest_role == "write"
    assert table.translate("owner").downgraded is True
    # Unknown roles rank as reader.
    assert table.translate("mystery").dest_role == "read"
    assert table.translate("mystery").downgraded is True


def test_unknown_provider_types_use_the_generic_ranked_roles() -> None:
    table = RoleTable.for_pair("my-plugin", None)
    assert table.entries == {
        "reader": "reader",
        "commenter": "commenter",
        "writer": "writer",
        "owner": "owner",
    }


def test_overrides_replace_entries_and_reject_unknown_roles() -> None:
    table = RoleTable.for_pair("google_drive", "onedrive").with_overrides({"writer": "read"})
    result = table.translate("writer")
    assert result.dest_role == "read" and result.downgraded is True  # ranked below the source
    with pytest.raises(ValueError, match="not a destination role"):
        table.with_overrides({"writer": "owner"})


def test_no_role_at_or_below_fails() -> None:
    dest = ProviderRoles({"editor": 3}, ("editor",))
    table = RoleTable.default(ProviderRoles({"reader": 1}, ("reader",)), dest)
    translator = PermissionTranslator(table, PermissionOptions(), PrincipalMap({"a@x": "a@y"}))
    (planned,) = translator.plan([Permission("a@x", "reader")])
    assert planned.outcome is PermissionOutcome.FAILED and planned.reason == NO_EQUIVALENT_ROLE


@pytest.mark.parametrize(
    "options",
    [
        {"external_sharing": "yes"},
        {"notifications": 1},
        {"roles": ["writer"]},
        {"domains": {"a": 1}},
    ],
)
def test_invalid_permission_options(options: dict[str, object]) -> None:
    with pytest.raises(ValueError):
        PermissionOptions.from_json(options)


def test_options_defaults_disable_external_sharing_and_notifications() -> None:
    options = PermissionOptions.from_json({})
    assert options.external_sharing is False and options.notify is False


def _map(engine: Engine, h: Harness, rows: list[tuple[str, str, bool, bool | None]]) -> None:
    with Session(engine) as session:
        for src, dst, confirmed, valid in rows:
            session.add(
                UserMapping(
                    tenant_id=DEFAULT_TENANT_ID,
                    job_id=h.job_id,
                    source_identity=src,
                    source_key=identity_key(src),
                    dest_identity=dst,
                    method=MappingMethod.MANUAL,
                    confirmed=confirmed,
                    valid=valid,
                )
            )
        session.commit()


def _records(engine: Engine) -> dict[str, PermissionRecord]:
    with Session(engine) as session:
        return {r.principal: r for r in session.scalars(select(PermissionRecord))}


def test_transfer_applies_translated_permissions_and_records_results(engine: Engine) -> None:
    source, dest = FakeStorage(), FakeStorage()
    item = source.add_item("a.txt", b"hello")
    source.set_permissions(
        item.source_id,
        [
            Permission("Ann@src.example", "writer"),
            Permission("bob@src.example", "commenter"),
            Permission("unconfirmed@src.example", "reader"),
            Permission("nobody@src.example", "reader"),
            Permission("guest@other.example", "reader", external=True),
            Permission("anyone", "reader", "anyone", external=True),
            Permission("ann@src.example", "reader", inherited=True),
        ],
    )
    h = Harness(engine, source, dest, {"permissions": True})
    _map(
        engine,
        h,
        [
            ("ann@src.example", "ann@dst.example", True, True),
            ("bob@src.example", "bob@dst.example", True, True),
            ("unconfirmed@src.example", "u@dst.example", False, True),
        ],
    )
    h.enumerate()
    outcome = h.transfer(item.source_id)
    assert outcome.status is ItemStatus.DONE

    written = dest.permissions_of(outcome.dest_id or "")
    # Generic roles on both fakes: entries map each role to itself.
    assert sorted((p.principal, p.role) for p in written) == [
        ("ann@dst.example", "writer"),
        ("bob@dst.example", "commenter"),
    ]
    assert dest.calls["write_permissions"] == 1

    records = _records(engine)
    assert set(records) == {
        "Ann@src.example",
        "bob@src.example",
        "unconfirmed@src.example",
        "nobody@src.example",
        "guest@other.example",
        "anyone",
    }
    assert records["Ann@src.example"].outcome is PermissionOutcome.APPLIED
    assert records["Ann@src.example"].dest_principal == "ann@dst.example"
    assert records["unconfirmed@src.example"].outcome is PermissionOutcome.SKIPPED_UNMAPPED
    assert records["nobody@src.example"].outcome is PermissionOutcome.SKIPPED_UNMAPPED
    assert records["guest@other.example"].outcome is PermissionOutcome.SKIPPED_EXTERNAL
    assert records["anyone"].reason == EXTERNAL_SHARING_DISABLED
    assert all(r.notification_sent is False for r in records.values())

    (record,) = h.write_records(item.source_id)
    assert sorted(record.applied_permission_ids) == sorted(
        r.applied_id for r in records.values() if r.applied_id
    )
    assert len(record.applied_permission_ids) == 2
    assert record.notification_sent is False


def test_transfer_with_external_sharing_and_notifications(engine: Engine) -> None:
    source, dest = FakeStorage(), FakeStorage()
    item = source.add_item("a.txt", b"hello")
    source.set_permissions(
        item.source_id, [Permission("guest@other.example", "reader", external=True)]
    )
    h = Harness(
        engine, source, dest, {"permissions": True, "external_sharing": True, "notifications": True}
    )
    h.enumerate()
    outcome = h.transfer(item.source_id)
    assert [(p.principal, p.role) for p in dest.permissions_of(outcome.dest_id or "")] == [
        ("guest@other.example", "reader")
    ]
    record = _records(engine)["guest@other.example"]
    assert record.outcome is PermissionOutcome.APPLIED and record.notification_sent is True
    assert h.write_records(item.source_id)[0].notification_sent is True


def test_no_permission_work_when_the_option_is_off(engine: Engine) -> None:
    source, dest = FakeStorage(), FakeStorage()
    item = source.add_item("a.txt", b"hello")
    source.set_permissions(item.source_id, [Permission("a@src.example", "reader")])
    h = Harness(engine, source, dest)
    h.enumerate()
    h.transfer(item.source_id)
    assert _records(engine) == {}
    assert source.calls["read_permissions"] == 0


def test_invalid_permission_options_fail_the_item(engine: Engine) -> None:
    source = FakeStorage()
    item = source.add_item("a.txt", b"hello")
    h = Harness(engine, source, FakeStorage(), {"permissions": True, "roles": {"writer": "boss"}})
    h.enumerate()
    outcome = h.transfer(item.source_id)
    assert outcome.status is ItemStatus.FAILED and outcome.error_code == INVALID_OPTIONS
