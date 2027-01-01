"""Unit tests for SharePoint metadata columns (task 10.8, Req 3.4).

``MetadataColumnMapper.map`` is pure, so the mapping rules (identity, renames, null
exclusions, type conversions, duplicate and system column targets, ``meta:``/``extra:``
sources) are checked on ``ItemMeta`` values directly, and the unmapped policy through
``plan_fallbacks``. The last tests run ``transfer_into`` on SQLite between two
``SharePointConnector`` instances backed by ``httpx.MockTransport`` and check the exact
``PATCH listItem/fields`` body, the sidecar and the recorded fallbacks.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy import Engine, create_engine, select, update
from sqlalchemy.orm import Session

from ocm.connectors.client import ConnectorClient, ConnectorRef
from ocm.connectors.interface import Capability, ItemMeta, ItemType, TokenSet
from ocm.connectors.sharepoint import FIELD_PREFIX, SharePointConnector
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
from ocm.engine.feature_fallback import FeatureRequest, plan_fallbacks
from ocm.engine.format_converter import Conversion, ConversionKind
from ocm.engine.metadata_columns import (
    ColumnType,
    MetadataColumnMapper,
    MetadataOptions,
    sidecar_document,
)
from ocm.engine.transfer import SIDECAR_SUFFIX, transfer_into

ALL = frozenset(Capability)
T0 = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)


def item(fields: dict[str, Any] | None = None, **kwargs: Any) -> ItemMeta:
    """A source file whose SharePoint columns are ``fields``, encoded as the connector does."""
    extra = dict(kwargs.pop("extra", {}))
    for name, value in (fields or {}).items():
        extra[FIELD_PREFIX + name] = value if isinstance(value, str) else json.dumps(value)
    return ItemMeta(
        source_id="s1", name="plan.txt", path="/plan.txt", type=ItemType.FILE, extra=extra, **kwargs
    )


def mapper(**metadata: Any) -> MetadataColumnMapper:
    return MetadataColumnMapper(MetadataOptions.from_json({"enabled": True, **metadata}))


# ----- identity, renames, exclusions ----------------------------------------------------


def test_identity_copies_user_columns_under_their_internal_names() -> None:
    plan = mapper().map(item({"Department": "Finance", "Budget": 1200.5, "Tags": ["A", "B"]}))
    assert plan.fields == {"Budget": 1200.5, "Department": "Finance", "Tags": ["A", "B"]}
    assert (plan.unmapped, plan.incompatible) == ({}, {})


def test_without_identity_only_mapped_columns_are_written() -> None:
    plan = mapper(identity=False, map={"Department": "Dept"}).map(
        item({"Department": "Finance", "Notes": "hello"})
    )
    assert plan.fields == {"Dept": "Finance"}
    assert plan.unmapped == {"Notes": "hello"}


def test_explicit_rename_replaces_the_identity_target() -> None:
    plan = mapper(map={"Department": "Dept", "Budget": {"column": "Cost"}}).map(
        item({"Department": "Finance", "Budget": 12, "Notes": "n"})
    )
    assert plan.fields == {"Dept": "Finance", "Cost": 12, "Notes": "n"}


def test_null_rule_excludes_a_column_without_recording_it() -> None:
    plan = mapper(unmapped="sidecar", map={"Scratch": None, "meta:name": None}).map(
        item({"Scratch": "tmp", "Department": "Finance"})
    )
    assert plan.fields == {"Department": "Finance"}
    assert "Scratch" not in plan.values and "meta:name" not in plan.values
    assert (plan.unmapped, plan.incompatible, plan.leftover) == ({}, {}, {})


# ----- type conversions -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("column_type", "encoded", "expected"),
    [
        ("auto", "Finance", "Finance"),
        ("auto", "12", 12),
        ("auto", "true", True),
        ("auto", '["A", "B"]', ["A", "B"]),
        ("text", '["A", "B"]', "A; B"),
        ("text", "12", "12"),
        ("number", "12", 12),
        ("number", "1200.5", 1200.5),
        ("number", "3.0", 3),
        ("number", "1e3", 1000),
        ("boolean", "true", True),
        ("boolean", "Yes", True),
        ("boolean", "0", False),
        ("datetime", "2024-03-01T10:00:00+02:00", "2024-03-01T08:00:00Z"),
        ("datetime", "2024-03-01T08:00:00Z", "2024-03-01T08:00:00Z"),
        ("datetime", "2024-03-01T08:00:00", "2024-03-01T08:00:00Z"),
        ("multichoice", '["A", "B"]', ["A", "B"]),
        ("multichoice", "A; B ;", ["A", "B"]),
    ],
)
def test_type_conversion_success(column_type: str, encoded: str, expected: object) -> None:
    plan = mapper(map={"Value": {"column": "Target", "type": column_type}}).map(
        item({"Value": encoded})
    )
    assert plan.incompatible == {}
    assert plan.fields == {"Target": expected}
    assert type(plan.fields["Target"]) is type(expected)


@pytest.mark.parametrize(
    ("column_type", "encoded", "reason"),
    [
        ("number", "abc", "not a number"),
        ("number", "true", "not a number"),
        ("number", '["1"]', "not a number"),
        ("number", "NaN", "not a finite number"),
        ("boolean", "maybe", "not a boolean"),
        ("boolean", "2", "not a boolean"),
        ("datetime", "yesterday", "not an ISO 8601 date-time"),
        ("datetime", "12", "not an ISO 8601 date-time"),
        ("multichoice", "[1, 2]", "choices must be text"),
        ("multichoice", '{"a": 1}', "not a list of choices"),
    ],
)
def test_type_conversion_incompatible(column_type: str, encoded: str, reason: str) -> None:
    plan = mapper(map={"Value": {"column": "Target", "type": column_type}}).map(
        item({"Value": encoded, "Other": "kept"})
    )
    assert plan.fields == {"Other": "kept"}  # the value is not sent, the others are
    assert plan.incompatible == {"Value": f"type:{column_type}:{reason}"}
    assert plan.leftover == {"Value": encoded}


def test_unknown_type_is_rejected_in_options() -> None:
    with pytest.raises(ValueError, match="type must be one of"):
        MetadataOptions.from_json({"map": {"A": {"column": "B", "type": "currency"}}})
    assert {t.value for t in ColumnType} == {
        "auto",
        "text",
        "number",
        "boolean",
        "datetime",
        "multichoice",
    }


# ----- duplicate and system targets -----------------------------------------------------


def test_duplicate_target_keeps_the_first_source_in_key_order() -> None:
    plan = mapper(map={"A": "X", "B": "X"}).map(item({"A": "1", "B": "2"}))
    assert plan.fields == {"X": 1}
    assert plan.incompatible == {"B": "duplicate_column"}


def test_rename_onto_an_identity_column_is_a_duplicate() -> None:
    # "Department" sorts before "Dept", so the rename wins and the identity copy is refused.
    plan = mapper(map={"Department": "Dept"}).map(item({"Department": "Finance", "Dept": "Ops"}))
    assert plan.fields == {"Dept": "Finance"}
    assert plan.incompatible == {"Dept": "duplicate_column"}


@pytest.mark.parametrize("target", ["Created", "FileLeafRef", "ContentType", "_Hidden", "@odata.x"])
def test_system_column_target_is_incompatible(target: str) -> None:
    plan = mapper(map={"Title": target}).map(item({"Title": "Plan"}))
    assert plan.fields == {}
    assert plan.incompatible == {"Title": "read_only_column"}


def test_identity_does_not_write_a_system_column_from_the_source() -> None:
    plan = mapper().map(item({"Modified": "2024-01-01", "Department": "Finance"}))
    assert plan.fields == {"Department": "Finance"}
    assert plan.incompatible == {"Modified": "read_only_column"}


# ----- meta: and extra: sources ---------------------------------------------------------


def test_meta_and_extra_sources_are_copied_only_when_listed() -> None:
    meta = item(
        {"Department": "Finance"},
        owner="ann@contoso.com",
        created_at=T0,
        extra={"rev": "42", "etag": "e1"},
    )
    plan = mapper(
        map={
            "meta:owner": {"column": "SourceOwner", "type": "text"},
            "meta:created_at": {"column": "SourceCreated", "type": "datetime"},
            "meta:source_path": "SourcePath",
            "extra:rev": {"column": "SourceRevision", "type": "number"},
        }
    ).map(meta)
    assert plan.fields == {
        "Department": "Finance",
        "SourceOwner": "ann@contoso.com",
        "SourceCreated": "2026-01-02T03:04:05Z",
        "SourcePath": "/plan.txt",
        "SourceRevision": 42,
    }
    assert "extra:etag" not in plan.values  # identity applies to SharePoint columns only


def test_missing_meta_and_extra_values_are_ignored() -> None:
    plan = mapper(map={"meta:owner": "SourceOwner", "extra:rev": "Rev"}).map(item())
    assert (plan.fields, plan.values) == ({}, {})


def test_unknown_meta_attribute_is_rejected() -> None:
    with pytest.raises(ValueError, match="unknown attribute"):
        MetadataOptions.from_json({"map": {"meta:secret": "X"}})


# ----- unmapped policy ------------------------------------------------------------------


def _plan(unmapped: str, meta: ItemMeta) -> Any:
    options = MetadataOptions.from_json(
        {
            "enabled": True,
            "identity": False,
            "unmapped": unmapped,
            "map": {"Department": "Dept", "Budget": {"column": "Budget", "type": "number"}},
        }
    )
    conversion = Conversion(ConversionKind.NONE, meta.name, meta.mime_type)
    request = FeatureRequest(metadata=options)
    return plan_fallbacks(meta, conversion, request, ALL, ALL, dest_fields=True)


@pytest.mark.parametrize(("policy", "action"), [("sidecar", "sidecar"), ("drop", "dropped")])
def test_unmapped_and_incompatible_columns_follow_the_policy(policy: str, action: str) -> None:
    meta = item({"Department": "Finance", "Budget": "n/a", "Notes": "hello"})
    plan = _plan(policy, meta)
    assert plan.fields == {"Dept": "Finance"}
    assert plan.to_json() == [
        {
            "feature": "metadata",
            "action": action,
            "reason": "unmapped",
            "detail": {"columns": "Notes"},
        },
        {
            "feature": "metadata",
            "action": action,
            "reason": "incompatible",
            "detail": {"columns": "Budget", "reason:Budget": "type:number:not a number"},
        },
    ]
    expected = {"Budget": "n/a", "Notes": "hello"} if policy == "sidecar" else None
    assert plan.sidecar == expected


def test_fully_mapped_item_has_no_fallbacks_or_sidecar() -> None:
    plan = _plan("sidecar", item({"Department": "Finance", "Budget": 3}))
    assert plan.fields == {"Dept": "Finance", "Budget": 3}
    assert (plan.fallbacks, plan.sidecar) == ((), None)


# ----- SharePoint to SharePoint through transfer_into -----------------------------------

QXH = "qx-plan"


class Graph:
    """One library's Microsoft Graph: routes (method, path) and records every request."""

    def __init__(self, drive_id: str) -> None:
        self.drive_id = drive_id
        self.drive = f"/v1.0/drives/{drive_id}"
        self.requests: list[httpx.Request] = []
        self.routes: dict[tuple[str, str], Callable[[httpx.Request], httpx.Response]] = {}
        library = {
            "id": drive_id,
            "name": "Documents",
            "webUrl": "https://contoso.sharepoint.com/sites/Team/Shared%20Documents",
            "driveType": "documentLibrary",
        }
        self.on("GET", "", lambda _: httpx.Response(200, json=library))

    def on(
        self, method: str, path: str, handler: Callable[[httpx.Request], httpx.Response]
    ) -> None:
        self.routes[(method, f"{self.drive}{path}")] = handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        handler = self.routes.get((request.method, request.url.path))
        if handler is None:
            return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
        return handler(request)

    def connector(self) -> SharePointConnector:
        return SharePointConnector(
            client_id="cid",
            drive_id=self.drive_id,
            tokens=TokenSet("token", "refresh"),
            transport=httpx.MockTransport(self),
        )


def _sp_item(item_id: str, name: str, size: int, fields: dict[str, Any] | None = None) -> Any:
    raw: dict[str, Any] = {
        "id": item_id,
        "name": name,
        "size": size,
        "file": {"mimeType": "text/plain", "hashes": {"quickXorHash": QXH}},
    }
    if fields is not None:
        raw["listItem"] = {"id": "7", "fields": fields}
    return raw


class Library:
    """A source library with one file and a destination library that accepts uploads."""

    BODY = b"plan"

    def __init__(self, fields: dict[str, Any]) -> None:
        self.source = Graph("b!src")
        self.dest = Graph("b!dst")
        self.uploads: dict[str, bytes] = {}
        self.patches: list[Any] = []
        listing = {"value": [_sp_item("f1", "plan.txt", len(self.BODY), fields)]}
        self.source.on("GET", "/items/root/children", lambda _: httpx.Response(200, json=listing))
        self.source.on("GET", "/items/f1/content", lambda _: httpx.Response(200, content=self.BODY))
        for dest_id, name in (("f1", "plan.txt"), ("s1", "plan.txt" + SIDECAR_SUFFIX)):
            self.dest.on("PUT", f"/items/root:/{name}:/content", self._upload(dest_id, name))
        self.patch_status = 200
        self.dest.on("PATCH", "/items/f1/listItem/fields", self._patch)

    def _upload(self, dest_id: str, name: str) -> Callable[[httpx.Request], httpx.Response]:
        def handle(request: httpx.Request) -> httpx.Response:
            self.uploads[name] = request.content
            return httpx.Response(201, json=_sp_item(dest_id, name, len(request.content)))

        return handle

    def _patch(self, request: httpx.Request) -> httpx.Response:
        self.patches.append(json.loads(request.content))
        if self.patch_status != 200:
            error = {"error": {"code": "invalidRequest", "message": "Field type mismatch"}}
            return httpx.Response(self.patch_status, json=error)
        return httpx.Response(200, json={"id": "7", **self.patches[-1]})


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


def _run(engine: Engine, library: Library, options: dict[str, Any]) -> MigrationItem:
    """Enumerate the source library and transfer its one file; returns the item row."""
    with Session(engine) as session:
        conns = [
            ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=name, type="sharepoint")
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
                graph.connector(),
                TokenSet("token"),
                ConnectorRef(DEFAULT_TENANT_ID, conn.id),
                sleep=_no_sleep,
            )
            for graph, conn in zip((library.source, library.dest), conns, strict=True)
        )
        asyncio.run(enumerate_into(session, job, src, commit=True))
        (item_id,) = session.scalars(
            select(MigrationItem.id).where(MigrationItem.job_id == job.id)
        ).all()
        session.execute(
            update(MigrationItem)
            .where(MigrationItem.id == item_id)
            .values(status=ItemStatus.IN_PROGRESS, attempt=1)
        )
        session.commit()
        asyncio.run(transfer_into(session, item_id, 1, src, dst))
        row = session.get(MigrationItem, item_id, populate_existing=True)
        assert row is not None
        session.expunge(row)
        return row


SOURCE_FIELDS: dict[str, Any] = {
    # Built-in and hidden fields, never copied.
    "id": "7",
    "Created": "2024-01-01T00:00:00Z",
    "FileLeafRef": "plan.txt",
    "@odata.etag": '"1"',
    "_UIVersionString": "1.0",
    # User columns.
    "Department": "Finance",
    "Budget": 1200.5,
    "Approved": "Yes",
    "Due": "2024-03-01T10:00:00+02:00",
    "Tags": ["Q1", "Plan"],
    "Cost": "n/a",
    "Title": "Plan",
    "Notes": "hello",
    "Scratch": "tmp",
}
OPTIONS: dict[str, Any] = {
    "metadata": {
        "enabled": True,
        "identity": False,
        "unmapped": "sidecar",
        "map": {
            "Department": "Dept",
            "Budget": {"column": "Budget", "type": "number"},
            "Approved": {"column": "Approved", "type": "boolean"},
            "Due": {"column": "Due", "type": "datetime"},
            "Tags": {"column": "Tags", "type": "multichoice"},
            "Cost": {"column": "Cost", "type": "number"},
            "Title": "FileLeafRef",
            "Scratch": None,
            "meta:source_path": "SourcePath",
            "extra:sp_list_item_id": {"column": "SourceItemId", "type": "number"},
        },
    }
}


def test_sharepoint_to_sharepoint_writes_mapped_columns_and_sidecar(engine: Engine) -> None:
    library = Library(SOURCE_FIELDS)

    row = _run(engine, library, OPTIONS)

    assert (row.status, row.dest_id, row.error_code) == (ItemStatus.DONE, "f1", None)
    assert library.uploads["plan.txt"] == Library.BODY
    assert library.patches == [
        {
            "Dept": "Finance",
            "Budget": 1200.5,
            "Approved": True,
            "Due": "2024-03-01T08:00:00Z",
            "Tags": ["Q1", "Plan"],
            "SourcePath": "/plan.txt",
            "SourceItemId": 7,
        }
    ]
    (patch,) = [r for r in library.dest.requests if r.method == "PATCH"]
    assert patch.url.path == "/v1.0/drives/b!dst/items/f1/listItem/fields"
    assert row.fallbacks_json == [
        {
            "feature": "metadata",
            "action": "sidecar",
            "reason": "unmapped",
            "detail": {"columns": "Notes"},
        },
        {
            "feature": "metadata",
            "action": "sidecar",
            "reason": "incompatible",
            "detail": {
                "columns": "Cost,Title",
                "reason:Cost": "type:number:not a number",
                "reason:Title": "read_only_column",
            },
        },
    ]
    sidecar = library.uploads["plan.txt" + SIDECAR_SUFFIX]
    assert json.loads(sidecar) == {
        "fields": {"Cost": "n/a", "Notes": "hello", "Title": "Plan"},
        "source_id": "f1",
        "source_path": "/plan.txt",
    }
    assert sidecar == sidecar_document(
        ItemMeta(source_id="f1", name="plan.txt", path="/plan.txt", type=ItemType.FILE),
        {"Cost": "n/a", "Notes": "hello", "Title": "Plan"},
    )
    # The source library is only read.
    assert {r.method for r in library.source.requests} == {"GET"}


def test_write_fields_failure_leaves_the_item_done_with_write_failed(engine: Engine) -> None:
    library = Library({"Department": "Finance"})
    library.patch_status = 400

    row = _run(engine, library, {"metadata": {"enabled": True}})

    assert library.patches == [{"Department": "Finance"}]
    assert (row.status, row.dest_id, row.error_code) == (ItemStatus.DONE, "f1", None)
    assert library.uploads == {"plan.txt": Library.BODY}  # Content kept, no sidecar
    assert row.fallbacks_json == [
        {
            "feature": "metadata",
            "action": "write_failed",
            "reason": "INVALID_REQUEST",
            "detail": {"target": "columns"},
        }
    ]
