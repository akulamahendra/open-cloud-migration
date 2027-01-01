"""Unit tests for FeatureFallback decisions and their transfer_item wiring (task 10.6, Req 3.3).

``plan_fallbacks`` is pure, so most cases call it directly. The last tests run
``transfer_into`` on SQLite with fake connectors to check that the decision is applied and
stored in ``migration_items.fallbacks_json``.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Iterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import Engine, create_engine, select, update
from sqlalchemy.orm import Session

from ocm.connectors.box import BOX_NOTE_MIME
from ocm.connectors.client import ConnectorClient, ConnectorRef
from ocm.connectors.fakes import FakeStorage
from ocm.connectors.interface import Capability, ItemMeta, ItemType, TokenSet, WriteOptions
from ocm.connectors.sharepoint import FIELD_PREFIX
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
    WriteRecord,
)
from ocm.engine.enumerate import enumerate_into
from ocm.engine.feature_fallback import (
    FallbackRules,
    FeatureRequest,
    ItemAction,
    ProprietaryKind,
    plan_fallbacks,
)
from ocm.engine.format_converter import UNSUPPORTED_FORMAT, Conversion, ConversionKind
from ocm.engine.metadata_columns import MetadataOptions
from ocm.engine.transfer import INVALID_OPTIONS, SIDECAR_SUFFIX, transfer_into

T0 = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
ALL = frozenset(Capability)
BASIC = frozenset({Capability.HASH})
GOOGLE_FORM = "application/vnd.google-apps.form"


def file(name: str = "a.txt", **kwargs: Any) -> ItemMeta:
    return ItemMeta(source_id="s1", name=name, path=f"/{name}", type=ItemType.FILE, **kwargs)


def same(meta: ItemMeta) -> Conversion:
    return Conversion(ConversionKind.NONE, meta.name, meta.mime_type)


def recorded(plan: Any) -> list[tuple[str, str, str]]:
    return [(f["feature"], f["action"], f["reason"]) for f in plan.to_json()]


# ----- proprietary formats --------------------------------------------------------------


def test_box_note_is_skipped_by_default_and_recorded() -> None:
    meta = file("Ideas.boxnote", mime_type=BOX_NOTE_MIME)
    plan = plan_fallbacks(meta, same(meta), FeatureRequest(), ALL, ALL)
    assert plan.action is ItemAction.SKIP
    assert recorded(plan) == [("format", "skipped", "box_note")]


def test_box_note_is_copied_as_is_to_a_destination_that_stores_it() -> None:
    meta = file("Ideas.boxnote", mime_type=BOX_NOTE_MIME)
    plan = plan_fallbacks(
        meta,
        same(meta),
        FeatureRequest(),
        ALL,
        ALL,
        dest_formats=frozenset({ProprietaryKind.BOX_NOTE}),
    )
    assert plan.action is ItemAction.COPY and plan.fallbacks == ()


def test_dropbox_paper_exports_to_its_export_format_when_the_source_can() -> None:
    meta = file("Spec.paper", extra={"is_downloadable": "false", "export_as": "markdown"})
    plan = plan_fallbacks(meta, same(meta), FeatureRequest(), ALL, ALL)
    assert plan.action is ItemAction.COPY
    assert plan.conversion == Conversion(ConversionKind.EXPORT, "Spec.md", "text/markdown")
    assert plan.to_json() == [
        {
            "feature": "format",
            "action": "exported",
            "reason": "dropbox_paper",
            "detail": {"mime_type": "text/markdown"},
        }
    ]


def test_dropbox_paper_is_skipped_when_the_source_cannot_export() -> None:
    meta = file("Spec.paper", extra={"is_downloadable": "false", "export_as": "html"})
    plan = plan_fallbacks(meta, same(meta), FeatureRequest(), BASIC, ALL)
    assert plan.action is ItemAction.SKIP
    (fallback,) = plan.to_json()
    assert fallback["detail"] == {"cause": "source_cannot_export", "mime_type": "text/html"}


def test_configured_rules_override_defaults() -> None:
    rules = FallbackRules.from_json({"box_note": "export:application/pdf", "google_native": "skip"})
    note = file("N.boxnote", mime_type=BOX_NOTE_MIME)
    plan = plan_fallbacks(note, same(note), FeatureRequest(), ALL, ALL, rules=rules)
    assert plan.conversion == Conversion(ConversionKind.EXPORT, "N.pdf", "application/pdf")

    form = file("Survey", mime_type=GOOGLE_FORM)
    unsupported = Conversion(ConversionKind.UNSUPPORTED, "Survey", GOOGLE_FORM)
    assert plan_fallbacks(form, unsupported, FeatureRequest(), ALL, ALL).error_code == (
        UNSUPPORTED_FORMAT
    )
    skipped = plan_fallbacks(form, unsupported, FeatureRequest(), ALL, ALL, rules=rules)
    assert skipped.action is ItemAction.SKIP


@pytest.mark.parametrize("raw", [{"box_note": "copy"}, {"nope": "skip"}, {"box_note": "export:"}])
def test_invalid_rules_are_rejected(raw: Mapping[str, str]) -> None:
    with pytest.raises(ValueError):
        FallbackRules.from_json(raw)


# ----- capabilities ---------------------------------------------------------------------


def test_missing_capabilities_record_versions_timestamps_and_permissions() -> None:
    meta = file(version_count=3, modified_at=T0)
    request = FeatureRequest(versions=True, timestamps=True, permissions=True)
    plan = plan_fallbacks(meta, same(meta), request, ALL, BASIC)
    assert recorded(plan) == [
        ("versions", "current_version_only", "destination_unsupported"),
        ("timestamps", "dropped", "destination_unsupported"),
        ("permissions", "dropped", "destination_unsupported"),
    ]
    assert not plan.copy_versions and not plan.write_permissions

    full = plan_fallbacks(meta, same(meta), request, ALL, ALL)
    assert full.fallbacks == () and full.copy_versions and full.write_permissions


def test_no_fallback_when_the_feature_is_not_requested() -> None:
    meta = file(version_count=3, modified_at=T0)
    request = FeatureRequest(versions=False, timestamps=False, permissions=False)
    assert plan_fallbacks(meta, same(meta), request, BASIC, BASIC).fallbacks == ()


def test_metadata_without_destination_columns_goes_to_sidecar() -> None:
    meta = file(extra={f"{FIELD_PREFIX}Department": "Finance", f"{FIELD_PREFIX}Budget": "12"})
    options = MetadataOptions.from_json({"enabled": True, "unmapped": "sidecar"})
    plan = plan_fallbacks(meta, same(meta), FeatureRequest(metadata=options), ALL, ALL)
    assert plan.to_json() == [
        {
            "feature": "metadata",
            "action": "sidecar",
            "reason": "destination_has_no_columns",
            "detail": {"columns": "Budget,Department"},
        }
    ]
    assert plan.sidecar == {"Budget": "12", "Department": "Finance"}
    assert plan.fields == {}


# ----- transfer_item wiring -------------------------------------------------------------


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


async def _no_sleep(_: float) -> None:
    return None


def add_with_extra(fake: FakeStorage, name: str, data: bytes, extra: dict[str, str]) -> str:
    """Create a source file whose ItemMeta.extra is ``extra`` (fake writes keep it)."""

    async def stream() -> AsyncIterator[bytes]:
        yield data

    meta = ItemMeta(source_id="new", name=name, path=f"/{name}", type=ItemType.FILE, extra=extra)
    result = asyncio.run(fake.write(fake.root, meta, stream(), WriteOptions()))
    return result.ref.dest_id


def _run_job(
    engine: Engine, source: FakeStorage, dest: FakeStorage, options: dict[str, Any]
) -> dict[str, MigrationItem]:
    """Enumerate the source and transfer every item in order; items keyed by source path."""
    with Session(engine) as session:
        conns = [
            ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=name, type="fake")
            for name in ("src", "dst")
        ]
        session.add_all(conns)
        session.flush()
        job = MigrationJob(
            tenant_id=DEFAULT_TENANT_ID,
            kind=JobKind.STORAGE,
            source_conn=conns[0].id,
            dest_conn=conns[1].id,
            options_json=options,
        )
        session.add(job)
        session.commit()
        src, dst = (
            ConnectorClient(
                fake, TokenSet(f"t-{c.id}"), ConnectorRef(DEFAULT_TENANT_ID, c.id), sleep=_no_sleep
            )
            for fake, c in zip((source, dest), conns, strict=True)
        )
        asyncio.run(enumerate_into(session, job, src, commit=True))
        item_ids = session.scalars(
            select(MigrationItem.id).where(MigrationItem.job_id == job.id)
        ).all()
        for item_id in item_ids:
            session.execute(
                update(MigrationItem)
                .where(MigrationItem.id == item_id)
                .values(status=ItemStatus.IN_PROGRESS, attempt=1)
            )
            session.commit()
            asyncio.run(transfer_into(session, item_id, 1, src, dst))
        items = session.scalars(select(MigrationItem).where(MigrationItem.job_id == job.id)).all()
        return {i.source_path: i for i in items}


def test_transfer_records_fallbacks_on_the_item(engine: Engine) -> None:
    source = FakeStorage()
    source.add_item("Ideas.boxnote", b"{}", mime_type=BOX_NOTE_MIME)
    first = source.add_item("a.txt", b"hello", modified_at=T0)
    source.update_item(first.source_id, b"hello v2")  # a prior version
    dest = FakeStorage(capabilities={Capability.HASH})  # no versions, timestamps, permissions

    items = _run_job(engine, source, dest, {"versions": True, "permissions": True})

    note, a = items["/Ideas.boxnote"], items["/a.txt"]
    assert (note.status, note.dest_id) == (ItemStatus.SKIPPED, None)
    assert note.fallbacks_json == [{"feature": "format", "action": "skipped", "reason": "box_note"}]
    assert a.status is ItemStatus.DONE
    assert [(f["feature"], f["action"]) for f in a.fallbacks_json or []] == [
        ("versions", "current_version_only"),
        ("timestamps", "dropped"),
        ("permissions", "dropped"),
    ]
    assert set(dest.snapshot()) == {"/a.txt"}
    assert dest.content(dest.snapshot()["/a.txt"].source_id) == b"hello v2"


def test_transfer_writes_metadata_sidecar_and_records_it_for_rollback(engine: Engine) -> None:
    source = FakeStorage()
    node_id = add_with_extra(source, "plan.txt", b"plan", {f"{FIELD_PREFIX}Department": "Finance"})
    options = {"metadata": {"enabled": True, "unmapped": "sidecar"}}
    dest = FakeStorage()  # FakeStorage has no library columns

    items = _run_job(engine, source, dest, options)

    item = items["/plan.txt"]
    assert item.status is ItemStatus.DONE
    assert item.fallbacks_json == [
        {
            "feature": "metadata",
            "action": "sidecar",
            "reason": "destination_has_no_columns",
            "detail": {"columns": "Department"},
        }
    ]
    sidecar = dest.find("/plan.txt" + SIDECAR_SUFFIX)
    assert sidecar is not None
    body = json.loads(dest.content(sidecar.source_id))
    assert body == {
        "fields": {"Department": "Finance"},
        "source_id": node_id,
        "source_path": "/plan.txt",
    }
    with Session(engine) as session:
        dest_ids = set(session.scalars(select(WriteRecord.dest_id)).all())
    assert dest_ids == {item.dest_id, sidecar.source_id}


def test_invalid_fallback_options_fail_the_item(engine: Engine) -> None:
    source = FakeStorage()
    source.add_item("a.txt", b"x")
    items = _run_job(engine, source, FakeStorage(), {"fallbacks": {"box_note": "maybe"}})
    assert items["/a.txt"].error_code == INVALID_OPTIONS
