"""Integration tests: the five Phase 2 Storage_Connectors replay full scenarios (Req 3.1).

Each scenario runs one connector end to end against a cassette in
``tests/cassettes/phase2``, authored from the providers' documented API responses:

* SharePoint Online: OAuth code exchange, site (``hostname:/path``) and library (by URL
  segment) resolution, a delta pass for the cursor (items re-read with
  ``listItem($expand=fields)``), paginated enumerate with list item fields, read through
  the download redirect, simple upload with ``fileSystemInfo``, upload session,
  ``PATCH listItem/fields``, invite, organization link and a mapped and an unmapped site
  group, versions, a delta round, and deletes.
* Dropbox (team space): OAuth code exchange, root namespace discovery
  (``users/get_current_account``, sent without ``Dropbox-API-Path-Root``), then every call
  with ``Dropbox-API-Path-Root``: latest cursor, paginated ``list_folder``, download,
  ``files/upload``, an upload session (``start``, ``append_v2``, ``finish``), file member
  and team link, revisions, ``list_folder/continue``, and deletes.
* Box (``As-User`` on every API and upload call, never on ``dl.boxcloud.com``): OAuth code
  exchange, the first change pass (``events?stream_position=now`` and a marker-paged walk),
  read through the download redirect, preflight and multipart upload, a chunked upload
  session (three parts and commit), collaboration and company shared link, versions, the
  event stream, and deletes (trash).
* Egnyte: OAuth code exchange, the first change pass (``events/cursor``, an
  ``offset``/``count`` walk, and an empty event page), read, simple and chunked uploads, a
  folder with user (email resolved through SCIM) and group permissions, versions,
  ``v1/events``, and deletes (the folder after the file lookup misses).
* ShareFile: OAuth code exchange on the account's control plane, ``$top``/``$skip``
  enumerate, read through the storage-zone redirect, ``Upload2`` with ``Method=Standard``
  and ``Method=Streamed``, a folder with ``AccessControls/BulkSet`` (checked by reading
  the access controls back), versions, and deletes. ShareFile has no change feed.

Replay is strict (see ``tests/cassette.py``): any request the cassette does not expect,
and any interaction left unplayed, fails the test. The strictness, record-path and
placeholder checks are the ones ``test_connector_cassettes.py`` applies to the Phase 1
cassettes.

Record mode (skipped by default) runs a scenario against the live provider and writes a
scrubbed cassette to ``tests/cassettes/phase2/recorded/``, which
``test_phase2_cassette_replays_cleanly`` then replays on every run. Use a dedicated test
account with a small tree that holds at least one regular file; each scenario uploads files
named ``ocm-cassette-*`` (Egnyte and ShareFile also a folder, where permissions live),
shares them, and deletes them at the end. Review a recording before committing it: tokens
and URL credentials are scrubbed, but names, ids and email addresses are kept.
Authorization codes are single use. Every provider needs ``OCM_VCR_RECORD=1`` and::

    OCM_VCR_<P>_CLIENT_ID, OCM_VCR_<P>_CLIENT_SECRET, OCM_VCR_<P>_AUTH_CODE,
    OCM_VCR_<P>_REDIRECT_URI, OCM_VCR_<P>_SHARE_WITH, OCM_VCR_<P>_SHARE_DOMAIN

with ``<P>`` one of ``SHAREPOINT``, ``DROPBOX``, ``BOX``, ``EGNYTE``, ``SHAREFILE``, plus:

    OCM_VCR_SHAREPOINT_SITE (hostname:/sites/name), OCM_VCR_SHAREPOINT_LIBRARY,
    OCM_VCR_SHAREPOINT_TEXT_COLUMN (internal name of a text column in the library),
    OCM_VCR_SHAREPOINT_SITE_GROUP, OCM_VCR_SHAREPOINT_SITE_GROUP_EMAIL (its Entra group)
    OCM_VCR_BOX_AS_USER (numeric id of the managed user the admin token acts as)
    OCM_VCR_EGNYTE_DOMAIN (the ``acme`` of acme.egnyte.com), OCM_VCR_EGNYTE_SHARE_GROUP
    OCM_VCR_SHAREFILE_SUBDOMAIN, OCM_VCR_SHAREFILE_APICP, OCM_VCR_SHAREFILE_APPCP
    (from the OAuth redirect), OCM_VCR_SHAREFILE_SHARE_GROUP

    pytest -m integration tests/test_connector_cassettes_phase2.py -k record
"""

from __future__ import annotations

import asyncio
import copy
import os
import re
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import httpx
import pytest
import yaml

from ocm.connectors import (
    AuthContext,
    Change,
    DestRef,
    ItemMeta,
    ItemType,
    Permission,
    PermissionResult,
    Scope,
    TokenSet,
    VersionMeta,
    WriteOptions,
    WriteResult,
)
from ocm.connectors.box import BoxConnector
from ocm.connectors.dropbox import UPLOAD_CHUNK_UNIT, DropboxConnector
from ocm.connectors.egnyte import MIN_CHUNK as EGNYTE_MIN_CHUNK
from ocm.connectors.egnyte import EgnyteConnector
from ocm.connectors.onedrive import UPLOAD_FRAGMENT_UNIT, tls_context
from ocm.connectors.sharefile import MIN_CHUNK as SHAREFILE_MIN_CHUNK
from ocm.connectors.sharefile import ShareFileConnector
from ocm.connectors.sharepoint import FIELD_PREFIX, LIST_ITEM_ID_KEY, SharePointConnector

from .cassette import (
    ACCESS_TOKEN,
    AUTH_CODE,
    CASSETTE_DIR,
    CLIENT_ID,
    CLIENT_SECRET,
    REFRESH_TOKEN,
    Cassette,
    CassetteMismatchError,
    RecordingTransport,
    ReplayTransport,
    dump_cassette,
    load_cassette,
    record_mode,
)
from .test_connector_cassettes import (
    _TOKEN_SHAPES,
    LARGE_NAME,
    LIVE_SECRETS,
    NOTES,
    REPLAY_CREDENTIALS,
    SMALL,
    SMALL_NAME,
    T0,
    T_LARGE,
    T_SMALL_CREATED,
    T_SMALL_MODIFIED,
    Credentials,
    _assert_scrubbed,
    _upload_meta,
    load_cassette_text,
)

pytestmark = pytest.mark.integration

KIB: Final = 1024
MIB: Final = 1024 * KIB
FEED_CHUNK: Final = MIB
READ_CHUNK: Final = 64 * KIB
PHASE2_DIR: Final = CASSETTE_DIR / "phase2"
RECORDED_DIR: Final = PHASE2_DIR / "recorded"
FOLDER_NAME: Final = "ocm-cassette-folder"
UNMAPPED_SITE_GROUP: Final = "sitegroup:OCM Unmapped Visitors"

SHAREPOINT_LARGE_SIZE: Final = 400 * KIB  # one 320 KiB session fragment plus 80 KiB
DROPBOX_LARGE_SIZE: Final = 2 * UPLOAD_CHUNK_UNIT + 100 * KIB  # start, append_v2, finish
BOX_LARGE_SIZE: Final = 20 * MIB  # the smallest chunked upload: parts of 8, 8 and 4 MiB
EGNYTE_LARGE_SIZE: Final = EGNYTE_MIN_CHUNK + 200 * KIB  # two chunks
SHAREFILE_LARGE_SIZE: Final = SHAREFILE_MIN_CHUNK + 200 * KIB  # two streamed chunks
LARGE_SIZES: Final = {
    "sharepoint": SHAREPOINT_LARGE_SIZE,
    "dropbox": DROPBOX_LARGE_SIZE,
    "box": BOX_LARGE_SIZE,
    "egnyte": EGNYTE_LARGE_SIZE,
    "sharefile": SHAREFILE_LARGE_SIZE,
}
_BLOCK: Final = bytes(range(251))


def pattern(size: int) -> bytes:
    """``bytes(i % 251 for i in range(size))``, built fast enough for 20 MiB."""
    return (_BLOCK * (size // len(_BLOCK) + 1))[:size]


async def feed(data: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(data), FEED_CHUNK):
        yield data[start : start + FEED_CHUNK]


async def no_sleep(_: float) -> None:
    return None


@dataclass
class Outcome:
    tokens: TokenSet
    cursor: str | None
    initial_changes: list[Change]
    items: list[ItemMeta]
    read_item: ItemMeta
    content: bytes
    small: WriteResult
    large: WriteResult
    permissions: list[PermissionResult]
    versions: list[VersionMeta]
    changes: list[Change]
    extra: dict[str, Any] = field(default_factory=dict)


Scenario = Callable[
    [httpx.AsyncBaseTransport, Credentials, Mapping[str, str]], Coroutine[Any, Any, Outcome]
]


def _context(
    creds: Credentials, params: Mapping[str, str], connector_id: str, **extra: str
) -> AuthContext:
    return AuthContext(
        tenant_id="cassette",
        connector_id=connector_id,
        redirect_uri=params["redirect_uri"],
        authorization_code=creds.auth_code,
        params=extra,
    )


def _regular_file(items: list[ItemMeta]) -> ItemMeta:
    """The first file with Content that every provider can download."""
    for item in items:
        if (
            item.type is ItemType.FILE
            and item.size > 0
            and item.extra.get("is_downloadable") != "false"
            and item.mime_type != "application/vnd.box.boxnote"
        ):
            return item
    raise AssertionError("the scenario needs at least one regular file in the account")


def _small_meta() -> ItemMeta:
    return _upload_meta(SMALL_NAME, len(SMALL), "text/plain", T_SMALL_CREATED, T_SMALL_MODIFIED)


def _large_meta(size: int) -> ItemMeta:
    return _upload_meta(LARGE_NAME, size, "application/octet-stream", T_LARGE, T_LARGE)


def _folder_meta() -> ItemMeta:
    return ItemMeta(
        source_id=f"local:{FOLDER_NAME}",
        name=FOLDER_NAME,
        path=f"/{FOLDER_NAME}",
        type=ItemType.FOLDER,
    )


async def _empty() -> AsyncIterator[bytes]:
    return
    yield b""  # pragma: no cover - makes this an async generator


# ----- scenarios ----------------------------------------------------------------------


async def sharepoint_scenario(
    transport: httpx.AsyncBaseTransport, creds: Credentials, params: Mapping[str, str]
) -> Outcome:
    # Bound to a name first: OneDriveConnector.__aenter__ is typed to return the base class.
    sp = SharePointConnector(
        client_id=creds.client_id,
        client_secret=creds.client_secret,
        site=params["site"],
        library=params["library"],
        site_groups={params["site_group"]: params["site_group_email"]},
        org_domains=(params["share_domain"],),
        transport=transport,
        clock=lambda: T0,
        upload_fragment_size=UPLOAD_FRAGMENT_UNIT,
        page_size=1,
    )
    async with sp:
        tokens = await sp.authorize(_context(creds, params, "sharepoint"))
        await sp.prepare()
        resolved = {"site_id": sp.site_id, "drive_id": sp.drive_id, "web_url": sp.drive_web_url}
        initial = [change async for change in sp.changes(None)]
        assert initial, "the initial delta returned no items, so there is no cursor"
        cursor = initial[-1].cursor
        items = [item async for item in sp.enumerate(Scope())]
        source = _regular_file(items)
        content = b"".join([c async for c in sp.read(source, READ_CHUNK)])
        root = DestRef("root", "/")
        small = await sp.write(root, _small_meta(), feed(SMALL), WriteOptions())
        large_data = pattern(SHAREPOINT_LARGE_SIZE)
        large = await sp.write(
            root, _large_meta(len(large_data)), feed(large_data), WriteOptions(resumable=True)
        )
        fields = await sp.write_fields(small.ref, {params["text_column"]: "Finance"})
        permissions = await sp.write_permissions(
            small.ref,
            [
                Permission(params["share_with"], "read", "user"),
                Permission(params["share_domain"], "read", "domain"),
                Permission(f"sitegroup:{params['site_group']}", "write", "group"),
                Permission(UNMAPPED_SITE_GROUP, "read", "group"),
            ],
            notify=False,
        )
        versions = await sp.list_versions(source)
        changes = [change async for change in sp.changes(cursor)]
        for ref in (small.ref, large.ref):
            await sp.delete(ref)
        limits = sp.limits()
    return Outcome(
        tokens,
        cursor,
        initial,
        items,
        source,
        content,
        small,
        large,
        permissions,
        versions,
        changes,
        {"resolved": resolved, "fields": fields, "max_path_length": limits.max_path_length},
    )


async def dropbox_scenario(
    transport: httpx.AsyncBaseTransport, creds: Credentials, params: Mapping[str, str]
) -> Outcome:
    async with DropboxConnector(
        client_id=creds.client_id,
        client_secret=creds.client_secret,
        team_space=True,
        org_domains=(params["share_domain"],),
        transport=transport,
        clock=lambda: T0,
        sleep=no_sleep,
        upload_chunk_size=UPLOAD_CHUNK_UNIT,
        page_size=2,
    ) as dbx:
        tokens = await dbx.authorize(_context(creds, params, "dropbox"))
        cursor = await dbx.latest_cursor()
        items = [item async for item in dbx.enumerate(Scope())]
        source = _regular_file(items)
        content = b"".join([c async for c in dbx.read(source, READ_CHUNK)])
        root = DestRef("", "/")
        small = await dbx.write(root, _small_meta(), feed(SMALL), WriteOptions())
        large_data = pattern(DROPBOX_LARGE_SIZE)
        large = await dbx.write(
            root, _large_meta(len(large_data)), feed(large_data), WriteOptions(resumable=True)
        )
        permissions = await dbx.write_permissions(
            small.ref,
            [
                Permission(params["share_with"], "viewer", "user"),
                Permission(params["share_domain"], "viewer", "domain"),
            ],
            notify=False,
        )
        versions = await dbx.list_versions(source)
        changes = [change async for change in dbx.changes(cursor)]
        for ref in (small.ref, large.ref):
            await dbx.delete(ref)
    return Outcome(
        tokens,
        cursor,
        [],
        items,
        source,
        content,
        small,
        large,
        permissions,
        versions,
        changes,
        {"root_namespace_id": dbx.root_namespace_id, "account_id": dbx.account_id},
    )


async def box_scenario(
    transport: httpx.AsyncBaseTransport, creds: Credentials, params: Mapping[str, str]
) -> Outcome:
    async with BoxConnector(
        client_id=creds.client_id,
        client_secret=creds.client_secret,
        as_user=params["as_user"],
        org_domains=(params["share_domain"],),
        transport=transport,
        clock=lambda: T0,
        sleep=no_sleep,
        page_size=2,
    ) as box:
        tokens = await box.authorize(_context(creds, params, "box"))
        # The first pass reads the stream position, then walks the tree (enumerate).
        initial = [change async for change in box.changes(None)]
        assert initial, "the first change pass found no items"
        cursor = initial[0].cursor
        items = [change.item for change in initial if change.item is not None]
        source = _regular_file(items)
        content = b"".join([c async for c in box.read(source, READ_CHUNK)])
        root = DestRef("0", "/")
        small = await box.write(root, _small_meta(), feed(SMALL), WriteOptions())
        large_data = pattern(BOX_LARGE_SIZE)
        large = await box.write(
            root, _large_meta(len(large_data)), feed(large_data), WriteOptions(resumable=True)
        )
        permissions = await box.write_permissions(
            small.ref,
            [
                Permission(params["share_with"], "viewer", "user"),
                Permission(params["share_domain"], "viewer", "domain"),
            ],
            notify=False,
        )
        versions = await box.list_versions(source)
        changes = [change async for change in box.changes(cursor)]
        for ref in (small.ref, large.ref):
            await box.delete(ref)
    return Outcome(
        tokens,
        cursor,
        initial,
        items,
        source,
        content,
        small,
        large,
        permissions,
        versions,
        changes,
    )


async def egnyte_scenario(
    transport: httpx.AsyncBaseTransport, creds: Credentials, params: Mapping[str, str]
) -> Outcome:
    async with EgnyteConnector(
        domain=params["domain"],
        client_id=creds.client_id,
        client_secret=creds.client_secret,
        org_domains=(params["share_domain"],),
        transport=transport,
        clock=lambda: T0,
        chunk_size=EGNYTE_MIN_CHUNK,
        page_size=2,
    ) as egnyte:
        tokens = await egnyte.authorize(_context(creds, params, "egnyte"))
        # The first pass reads the latest event id, walks the tree, then reads new events.
        initial = [change async for change in egnyte.changes(None)]
        assert initial, "the first change pass found no items"
        cursor = initial[0].cursor
        items = [change.item for change in initial if change.item is not None]
        source = _regular_file(items)
        content = b"".join([c async for c in egnyte.read(source, READ_CHUNK)])
        root = DestRef("root", "/")
        small = await egnyte.write(root, _small_meta(), feed(SMALL), WriteOptions())
        large_data = pattern(EGNYTE_LARGE_SIZE)
        large = await egnyte.write(
            root, _large_meta(len(large_data)), feed(large_data), WriteOptions(resumable=True)
        )
        folder = await egnyte.write(root, _folder_meta(), _empty(), WriteOptions())
        permissions = await egnyte.write_permissions(
            folder.ref,
            [
                Permission(params["share_with"], "Viewer", "user"),
                Permission(params["share_group"], "Editor", "group"),
            ],
            notify=False,
        )
        versions = await egnyte.list_versions(source)
        changes = [change async for change in egnyte.changes(cursor)]
        for ref in (small.ref, large.ref, folder.ref):
            await egnyte.delete(ref)
    return Outcome(
        tokens,
        cursor,
        initial,
        items,
        source,
        content,
        small,
        large,
        permissions,
        versions,
        changes,
        {"folder": folder},
    )


async def sharefile_scenario(
    transport: httpx.AsyncBaseTransport, creds: Credentials, params: Mapping[str, str]
) -> Outcome:
    async with ShareFileConnector(
        client_id=creds.client_id,
        client_secret=creds.client_secret,
        org_domains=(params["share_domain"],),
        transport=transport,
        clock=lambda: T0,
        chunk_size=SHAREFILE_MIN_CHUNK,
        page_size=2,
    ) as sf:
        context = _context(
            creds,
            params,
            "sharefile",
            subdomain=params["subdomain"],
            apicp=params["apicp"],
            appcp=params["appcp"],
        )
        tokens = await sf.authorize(context)
        items = [item async for item in sf.enumerate(Scope())]
        source = _regular_file(items)
        content = b"".join([c async for c in sf.read(source, READ_CHUNK)])
        root = DestRef("home", "/")
        small = await sf.write(root, _small_meta(), feed(SMALL), WriteOptions())
        large_data = pattern(SHAREFILE_LARGE_SIZE)
        large = await sf.write(
            root, _large_meta(len(large_data)), feed(large_data), WriteOptions(resumable=True)
        )
        folder = await sf.write(root, _folder_meta(), _empty(), WriteOptions())
        permissions = await sf.write_permissions(
            folder.ref,
            [
                Permission(params["share_with"], "viewer", "user"),
                Permission(params["share_group"], "editor", "group"),
            ],
            notify=False,
        )
        versions = await sf.list_versions(source)
        for ref in (small.ref, large.ref, folder.ref):
            await sf.delete(ref)
    return Outcome(
        tokens,
        None,
        [],
        items,
        source,
        content,
        small,
        large,
        permissions,
        versions,
        [],
        {"folder": folder, "api_base": sf.api_base},
    )


SCENARIOS: dict[str, Scenario] = {
    "sharepoint": sharepoint_scenario,
    "dropbox": dropbox_scenario,
    "box": box_scenario,
    "egnyte": egnyte_scenario,
    "sharefile": sharefile_scenario,
}


# ----- replay ---------------------------------------------------------------------------


class AuditedReplay(ReplayTransport):
    """A :class:`ReplayTransport` that also keeps every request, to check absent headers."""

    def __init__(self, cassette: Cassette, name: str = "cassette") -> None:
        super().__init__(cassette, name)
        self.sent: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        return await super().handle_async_request(request)


def replay_with(cassette: Cassette, scenario: Scenario, name: str) -> tuple[Outcome, AuditedReplay]:
    """Run ``scenario`` against ``cassette``; fail on any mismatch or unplayed interaction."""
    transport = AuditedReplay(cassette, name)
    try:
        outcome = asyncio.run(scenario(transport, REPLAY_CREDENTIALS, cassette.params))
    except Exception as exc:
        if transport.errors:
            raise CassetteMismatchError(transport.errors[0]) from exc
        raise
    transport.verify()
    return outcome, transport


def replay(cassette: Cassette, scenario: Scenario, name: str) -> Outcome:
    return replay_with(cassette, scenario, name)[0]


def _scenario_for(path: Path) -> Scenario:
    return SCENARIOS[path.stem]


def replay_file(path: Path) -> tuple[Outcome, AuditedReplay]:
    return replay_with(load_cassette(path), _scenario_for(path), path.name)


def _hand_cassettes() -> list[Path]:
    return sorted(PHASE2_DIR.glob("*.yaml"))


def _cassette_files() -> list[Path]:
    files = _hand_cassettes()
    if RECORDED_DIR.is_dir():
        files += sorted(RECORDED_DIR.glob("*.yaml"))
    return files


def _rel(path: Path) -> str:
    return str(path.relative_to(PHASE2_DIR))


def test_every_phase2_connector_has_a_cassette() -> None:
    assert sorted(p.stem for p in _hand_cassettes()) == sorted(SCENARIOS)


@pytest.mark.parametrize("path", _cassette_files(), ids=_rel)
def test_phase2_cassette_replays_cleanly(path: Path) -> None:
    out, _ = replay_file(path)
    assert out.tokens.access_token == ACCESS_TOKEN
    assert out.items, "enumerate returned nothing"
    paths = [item.path for item in out.items]
    assert len(paths) == len(set(paths))
    assert out.content and len(out.content) == out.read_item.size
    assert (out.small.action, out.small.size) == ("created", len(SMALL))
    assert (out.large.action, out.large.size) == ("created", LARGE_SIZES[path.stem])
    applied = [r for r in out.permissions if r.outcome == "applied"]
    assert len(applied) >= 2
    assert all(not r.notification_sent for r in out.permissions)


# ----- per-connector expectations -------------------------------------------------------


def test_sharepoint_cassette_replay() -> None:
    out, _ = replay_file(PHASE2_DIR / "sharepoint.yaml")

    assert out.tokens == TokenSet(
        ACCESS_TOKEN,
        REFRESH_TOKEN,
        T0 + timedelta(seconds=3599),
        (
            "https://graph.microsoft.com/Files.ReadWrite.All",
            "https://graph.microsoft.com/Sites.ReadWrite.All",
            "https://graph.microsoft.com/User.Read",
        ),
    )
    drive = "b!BhZxLHATTEuh9UJlc_2oCsMiIi0aJepJk6g54cOgYP5Jx1c8qHvfRbxGzyTkNPtX"
    assert out.extra["resolved"] == {
        "site_id": (
            "contoso.sharepoint.com,2c712604-1370-44e7-a1f5-426573fda80a,"
            "2d2244c3-251a-49ea-93a8-39e1c3a060fe"
        ),
        "drive_id": drive,
        "web_url": "https://contoso.sharepoint.com/sites/Marketing/Shared%20Documents",
    }
    # 400 characters minus "sites/Marketing/Shared Documents"
    assert out.extra["max_path_length"] == 400 - len("sites/Marketing/Shared Documents")

    contracts = "01LPWRJYTCRDWVZ5KKXVBKYV6UVFNZHVBZ"
    delta = f"https://graph.microsoft.com/v1.0/drives/{drive}/root/delta"
    delta_link = f"{delta}?token=MzslMjM0OyUyMzE7MzsyMzM3Y2Y0NC1zcC1pbml0aWFs"
    assert [(c.kind, c.item.path if c.item else None, c.cursor) for c in out.initial_changes] == [
        ("created", "/Contracts", f"{delta}#ocm-skip=2"),
        ("created", "/brief.txt", f"{delta}#ocm-skip=3"),
        ("created", "/Contracts/MSA.docx", delta_link),
    ]
    assert out.cursor == delta_link

    assert [(i.path, i.type, i.parent_id) for i in out.items] == [
        ("/Contracts", ItemType.FOLDER, None),
        ("/brief.txt", ItemType.FILE, None),
        ("/Contracts/MSA.docx", ItemType.FILE, contracts),
    ]
    brief = out.items[1]
    assert (brief.size, brief.hash, brief.hash_algorithm) == (
        78,
        "amIsW3Kx3PYZubgCUXBWDb3c6+o=",
        "quickXorHash",
    )
    assert brief.owner == "megan@contoso.com"
    assert brief.extra[LIST_ITEM_ID_KEY] == "3"
    assert brief.extra[f"{FIELD_PREFIX}Department"] == "Marketing"
    assert brief.extra[f"{FIELD_PREFIX}ReviewYear"] == "2024"
    assert f"{FIELD_PREFIX}FileLeafRef" not in brief.extra
    msa = out.items[2]
    assert msa.extra[f"{FIELD_PREFIX}Department"] == "Legal"
    assert out.initial_changes[1].item == brief
    assert out.read_item == brief
    assert out.content == NOTES

    small_id = "01LPWRJYSMALLUPL0ADSP6WY2H6CASSET"
    large_id = "01LPWRJYLARGEUPL0ADSP6WY2H6CASSET"
    assert out.small.ref == DestRef(small_id, f"/{SMALL_NAME}")
    assert (out.small.size, out.small.hash) == (33, "fpSBfhHr7FCeUTpORGSY3Rhvoj4=")
    assert out.large.ref == DestRef(large_id, f"/{LARGE_NAME}")
    assert (out.large.size, out.large.hash) == (
        SHAREPOINT_LARGE_SIZE,
        "JR/E11pS/OfZSU/pMIUSIY6A504=",
    )
    assert out.extra["fields"] == {"Department": "Finance"}

    assert out.permissions == [
        PermissionResult(
            "bob@contoso.com", "read", "applied", "aTowIy5mfG1lbWJlcnNoaXB8Ym9iQGNvbnRvc28uY29t"
        ),
        PermissionResult("contoso.com", "read", "applied", "5f1e8a3c-7b2d-4e6f-9a0b-1c2d3e4f5a6b"),
        PermissionResult(
            "sitegroup:Marketing Members",
            "write",
            "applied",
            "aTowIy5mfG1lbWJlcnNoaXB8bWFya2V0aW5nQGNvbnRvc28",
        ),
        PermissionResult(UNMAPPED_SITE_GROUP, "read", "skipped_unmapped"),
    ]
    assert [(v.version_id, v.size) for v in out.versions] == [("1.0", 52)]

    next_delta = f"{delta}?token=MzslMjM0OyUyMzE7MzsyMzM3Y2Y0NC1zcC1yb3VuZDI"
    assert [(c.kind, c.source_id, c.cursor) for c in out.changes] == [
        ("modified", small_id, f"{delta_link}#ocm-skip=2"),
        ("modified", large_id, f"{delta_link}#ocm-skip=3"),
        ("deleted", "01LPWRJYDELETEDSP0ADSP6WY2H6CASSE", next_delta),
    ]
    small_change = out.changes[0].item
    assert small_change is not None
    assert small_change.path == f"/{SMALL_NAME}"
    assert small_change.extra[f"{FIELD_PREFIX}Department"] == "Finance"
    assert small_change.modified_at == T_SMALL_MODIFIED


def test_dropbox_cassette_replay() -> None:
    out, sent = replay_file(PHASE2_DIR / "dropbox.yaml")

    assert out.tokens == TokenSet(
        ACCESS_TOKEN,
        REFRESH_TOKEN,
        T0 + timedelta(seconds=14400),
        (
            "account_info.read",
            "files.content.read",
            "files.content.write",
            "files.metadata.read",
            "sharing.read",
            "sharing.write",
        ),
    )
    assert out.extra == {
        "root_namespace_id": "3235641",
        "account_id": "dbid:AAH4f99T0taONIb-OurWxbNQ6ywGRopQngc",
    }
    # Team space: the root namespace lookup goes without Dropbox-API-Path-Root, every
    # later API and content call carries it (the cassette pins the value).
    roots = [r.headers.get("Dropbox-API-Path-Root") for r in sent.sent[1:]]
    assert sent.sent[1].url.path == "/2/users/get_current_account"
    assert roots[0] is None
    assert roots[1:] == ['{".tag":"root","root":"3235641"}'] * (len(roots) - 1)
    assert out.cursor == "AAGvTeamCursorLatest0001"

    assert [(i.path, i.type, i.parent_id) for i in out.items] == [
        ("/Projects", ItemType.FOLDER, None),
        ("/notes.txt", ItemType.FILE, None),
        ("/Paper doc.paper", ItemType.FILE, None),
        ("/Projects/plan.pdf", ItemType.FILE, "id:a4ayc_80_OEAAAAAAAAAXw"),
    ]
    notes = out.items[1]
    assert (notes.size, notes.hash, notes.hash_algorithm) == (
        78,
        "bfeeb7f34d78f3ae10f4b17636a06ddd822d2b628c0541440563e927a6b1c97c",
        "dropbox_content_hash",
    )
    assert notes.modified_at == datetime(2023, 5, 20, 13, 2, 44, tzinfo=UTC)
    assert notes.extra["rev"] == "a1c10ce0dd78"
    assert out.items[2].extra["is_downloadable"] == "false"
    assert out.items[0].extra["shared_folder_id"] == "84528192421"
    assert out.read_item == notes
    assert out.content == NOTES

    assert out.small.ref == DestRef("id:a4ayc_80_OEAAAAAAAAAYa", f"/{SMALL_NAME}")
    assert out.small.hash == "278e91523a1b53c2e901727145797853b5012a409e5548c7affd2eb2ff5114e5"
    assert out.large.ref == DestRef("id:a4ayc_80_OEAAAAAAAAAYb", f"/{LARGE_NAME}")
    assert out.large.hash == "94161ff2a769783cb42f132cc8998479a8fa9031cfe00c3660ba28aafcd8b899"

    assert out.permissions == [
        PermissionResult("bob@example.com", "viewer", "applied"),
        PermissionResult(
            "example.com",
            "viewer",
            "applied",
            "https://www.dropbox.com/scl/fi/ab12cd34ef56/ocm-cassette-small.txt?rlkey=k1&dl=0",
        ),
    ]
    assert out.versions == [
        VersionMeta(
            "a1c10ce0dd77",
            61,
            "6b1e9c1f2a3d4c5b6a7980f1e2d3c4b5a69788f9e0d1c2b3a4958677a8b9c0d1",
            "dropbox_content_hash",
            datetime(2023, 4, 11, 9, 30, tzinfo=UTC),
        )
    ]
    assert [(c.kind, c.source_id, c.cursor) for c in out.changes] == [
        ("modified", "id:a4ayc_80_OEAAAAAAAAAYa", "AAGvTeamCursorLatest0001#ocm-skip=1"),
        ("modified", "id:a4ayc_80_OEAAAAAAAAAYb", "AAGvTeamCursorLatest0001#ocm-skip=2"),
        ("deleted", "id:a4ayc_80_OEAAAAAAAAAYc", "AAGvTeamCursorAfterUploads2"),
    ]
    small_change = out.changes[0].item
    assert small_change is not None
    assert small_change.modified_at == T_SMALL_MODIFIED


def test_box_cassette_replay() -> None:
    out, sent = replay_file(PHASE2_DIR / "box.yaml")

    assert out.tokens == TokenSet(ACCESS_TOKEN, REFRESH_TOKEN, T0 + timedelta(seconds=3600))
    # As-User reaches every Box API and upload call (the cassette pins it) and never the
    # pre-authenticated download host.
    for request in sent.sent:
        host = request.url.host
        if host == "dl.boxcloud.com":
            assert "As-User" not in request.headers
            assert "Authorization" not in request.headers
        elif host in ("api.box.com", "upload.box.com") and request.url.path != "/oauth2/token":
            assert request.headers["As-User"] == "11446498"
    assert any(r.url.host == "dl.boxcloud.com" for r in sent.sent)

    assert out.cursor == "1152922976252290886"
    assert all(c.kind == "created" and c.cursor == out.cursor for c in out.initial_changes)
    projects = "112233445566"
    assert [(i.path, i.type, i.parent_id) for i in out.items] == [
        ("/Projects", ItemType.FOLDER, None),
        ("/notes.txt", ItemType.FILE, None),
        ("/Roadmap.boxnote", ItemType.FILE, None),
        ("/Projects/plan.pdf", ItemType.FILE, projects),
    ]
    notes = out.items[1]
    assert (notes.size, notes.hash, notes.hash_algorithm) == (
        78,
        "8f3b1233b13fc3965b7ab90ba7338577fdb8771b",
        "sha1",
    )
    assert notes.owner == "ceo@example.com"
    assert notes.version_count == 3
    assert out.items[2].mime_type == "application/vnd.box.boxnote"
    assert out.read_item == notes
    assert out.content == NOTES

    assert out.small.ref == DestRef("1500000000001", f"/{SMALL_NAME}")
    assert out.small.hash == "ed702153f3cb0abfb1294fef5c0668e8f5b3f25a"
    assert out.large.ref == DestRef("1500000000002", f"/{LARGE_NAME}")
    assert out.large.hash == "f4f3a3b925fe91c417c0508c821757f03ca8afe0"

    assert out.permissions == [
        PermissionResult("bob@example.com", "viewer", "applied", "791293"),
        PermissionResult("example.com", "viewer", "applied", "shared_link:1500000000001"),
    ]
    assert out.versions == [
        VersionMeta(
            "1027000000001",
            25,
            "0e6b9e0b3e7f1d6c5a4b3c2d1e0f9a8b7c6d5e4f",
            "sha1",
            datetime(2023, 3, 1, 8, 15, tzinfo=UTC),
        ),
        VersionMeta(
            "1027000000002",
            61,
            "1f7c0f1c4f8a2e7d6b5c4d3e2f1a0b9c8d7e6f5a",
            "sha1",
            datetime(2023, 4, 11, 9, 30, tzinfo=UTC),
        ),
    ]
    assert [(c.kind, c.source_id, c.cursor) for c in out.changes] == [
        ("created", "1500000000001", "1152922976252290886#ocm-skip=1"),
        ("created", "1500000000002", "1152922976252290886#ocm-skip=2"),
        ("deleted", "1400000000099", "1152922976252291000"),
    ]


def test_egnyte_cassette_replay() -> None:
    out, _ = replay_file(PHASE2_DIR / "egnyte.yaml")

    assert out.tokens == TokenSet(
        ACCESS_TOKEN,
        None,
        T0 + timedelta(seconds=2592000),
        ("Egnyte.filesystem", "Egnyte.permission", "Egnyte.user"),
    )
    assert out.cursor == "4501"
    assert all(c.kind == "created" and c.cursor == "4501" for c in out.initial_changes)
    projects = "8f4a1c2e-3b5d-4e6f-9a7b-1c2d3e4f5a6b"
    assert [(i.path, i.type, i.parent_id) for i in out.items] == [
        ("/Projects", ItemType.FOLDER, None),
        ("/notes.txt", ItemType.FILE, None),
        ("/budget.xlsx", ItemType.FILE, None),
        ("/Projects/plan.pdf", ItemType.FILE, projects),
    ]
    notes = out.items[1]
    notes_sha512 = (
        "268b6020547c19129b0b6c42d36d203e6bca793acfac7e5df2b063de1535a677"
        "573229fab7137583ea394f7c442688b5e37adcc0f1b9bab8389ff321c0d55369"
    )
    assert (notes.size, notes.hash, notes.hash_algorithm) == (78, notes_sha512, "sha512")
    assert notes.extra["egnyte_path"] == "/Shared/notes.txt"
    assert notes.owner == "megan"
    assert notes.version_count == 2
    assert notes.modified_at == datetime(2023, 5, 20, 13, 2, 44, tzinfo=UTC)
    assert out.read_item == notes
    assert out.content == NOTES

    small_group = "c1a2b3d4-0001-4e5f-8a9b-0c1d2e3f4a5b"
    large_group = "c1a2b3d4-0002-4e5f-8a9b-0c1d2e3f4a5b"
    assert out.small.ref == DestRef(small_group, f"/{SMALL_NAME}")
    assert out.small.hash_algorithm == "sha512"
    assert out.large.ref == DestRef(large_group, f"/{LARGE_NAME}")
    folder = out.extra["folder"]
    folder_id = "f0a1b2c3-0003-4d5e-8f9a-0b1c2d3e4f5a"
    assert folder == WriteResult(DestRef(folder_id, f"/{FOLDER_NAME}"), "created")

    assert out.permissions == [
        PermissionResult("bob@example.com", "Viewer", "applied", "user:bob"),
        PermissionResult("Finance", "Editor", "applied", "group:Finance"),
    ]
    assert [(v.version_id, v.size) for v in out.versions] == [
        ("e0b1c2d3-0001-4a5b-8c9d-0e1f2a3b4c5d", 61)
    ]
    assert [(c.kind, c.source_id, c.cursor) for c in out.changes] == [
        ("created", small_group, "4502"),
        ("created", large_group, "4503"),
        ("deleted", "c1a2b3d4-0099-4e5f-8a9b-0c1d2e3f4a5b", "4504"),
    ]


def test_sharefile_cassette_replay() -> None:
    out, sent = replay_file(PHASE2_DIR / "sharefile.yaml")

    assert out.tokens == TokenSet(ACCESS_TOKEN, REFRESH_TOKEN, T0 + timedelta(seconds=28800))
    assert out.extra["api_base"] == "https://acme.sf-api.com/sf/v3"
    # The bearer token goes to the API host only, never to a storage zone.
    for request in sent.sent:
        if request.url.host.startswith("storage-"):
            assert "Authorization" not in request.headers
    projects = "fo5f3a2c-8d1e-4b7a-9c6d-0e1f2a3b4c5d"
    assert [(i.path, i.type, i.parent_id) for i in out.items] == [
        ("/Projects", ItemType.FOLDER, None),
        ("/notes.txt", ItemType.FILE, None),
        ("/budget.xlsx", ItemType.FILE, None),
        ("/Projects/plan.pdf", ItemType.FILE, projects),
    ]
    notes = out.items[1]
    assert (notes.size, notes.hash, notes.hash_algorithm) == (
        78,
        "b0b9ad8bc8a3f34f1923277b3a83297a",
        "md5",
    )
    assert notes.created_at == datetime(2023, 3, 1, 8, 15, tzinfo=UTC)
    assert notes.modified_at == datetime(2023, 5, 20, 13, 2, 44, tzinfo=UTC)
    assert out.read_item == notes
    assert out.content == NOTES

    assert out.small.ref == DestRef("fi0a1b2c3d-0001-4e5f-8a9b-0c1d2e3f4a5b", f"/{SMALL_NAME}")
    assert out.small.hash == "943c49c223f20ec1051474a2520ac848"
    assert out.large.ref == DestRef("fi0a1b2c3d-0002-4e5f-8a9b-0c1d2e3f4a5b", f"/{LARGE_NAME}")
    assert out.large.hash == "5f67601101f83fa6ee7e0fcc4b2c71ba"
    folder_id = "fo0a1b2c3d-0003-4e5f-8a9b-0c1d2e3f4a5b"
    assert out.extra["folder"] == WriteResult(DestRef(folder_id, f"/{FOLDER_NAME}"), "created")

    assert out.permissions == [
        PermissionResult(
            "bob@example.com", "viewer", "applied", "u2a3b4c5-6d7e-8f90-a1b2-c3d4e5f6a7b8"
        ),
        PermissionResult("Finance", "editor", "applied", "g9f8e7d6-c5b4-a392-8171-605f4e3d2c1b"),
    ]
    assert out.versions == [
        VersionMeta(
            "fi9c8b7a6d-0001-4e5f-8a9b-0c1d2e3f4a5b",
            61,
            "2f2a8cb3c4dd8ab9a4a8c1bf0d8b3e51",
            "md5",
            datetime(2023, 4, 11, 9, 30, tzinfo=UTC),
        )
    ]
    assert out.cursor is None and out.changes == []


# ----- strictness: replay fails on anything the cassette does not expect ---------------


def _mutations() -> list[tuple[str, int]]:
    return [
        (path.name, index)
        for path in _hand_cassettes()
        for index in range(len(load_cassette(path).interactions))
    ]


@pytest.mark.parametrize(("name", "index"), _mutations())
def test_phase2_replay_fails_when_any_interaction_is_changed(name: str, index: int) -> None:
    path = PHASE2_DIR / name
    mutated = copy.deepcopy(load_cassette(path))
    mutated.interactions[index]["request"]["url"] += "-changed"
    with pytest.raises(CassetteMismatchError, match=f"request #{index + 1} "):
        replay(mutated, _scenario_for(path), name)


@pytest.mark.parametrize("path", _hand_cassettes(), ids=lambda p: p.name)
def test_phase2_replay_fails_on_extra_and_missing_requests(path: Path) -> None:
    cassette = load_cassette(path)
    scenario = _scenario_for(path)
    short = copy.deepcopy(cassette)
    short.interactions.pop()
    with pytest.raises(CassetteMismatchError, match="past the end of the cassette"):
        replay(short, scenario, path.name)
    extra = copy.deepcopy(cassette)
    extra.interactions.append(copy.deepcopy(cassette.interactions[-1]))
    with pytest.raises(CassetteMismatchError, match="1 interaction\\(s\\) not played"):
        replay(extra, scenario, path.name)


_PROVIDER_HEADERS: Final = {
    "dropbox": "Dropbox-API-Path-Root",
    "box": "As-User",
}


@pytest.mark.parametrize("provider", sorted(_PROVIDER_HEADERS))
def test_phase2_replay_checks_provider_headers(provider: str) -> None:
    """Changing a pinned team-space or As-User header value fails the replay."""
    path = PHASE2_DIR / f"{provider}.yaml"
    header = _PROVIDER_HEADERS[provider]
    cassette = load_cassette(path)
    index = next(
        i
        for i, interaction in enumerate(cassette.interactions)
        if header in (interaction["request"].get("headers") or {})
    )
    mutated = copy.deepcopy(cassette)
    mutated.interactions[index]["request"]["headers"][header] += "0"
    with pytest.raises(CassetteMismatchError, match=f"(?i)header {header}"):
        replay(mutated, SCENARIOS[provider], path.name)


# ----- recording scrubs secrets and produces a cassette that replays -------------------

PHASE2_LIVE_SECRETS: Final = {
    **LIVE_SECRETS,
    "REDACTED_DOWNLOAD_TOKEN": "LiveDownloadToken0123456789abcdefABCDEF",
    "REDACTED_SIGNATURE": "LiveSignature0123456789abcdefABCDEF",
}


@pytest.mark.parametrize("path", _hand_cassettes(), ids=lambda p: p.name)
def test_phase2_recording_scrubs_secrets_and_replays(path: Path) -> None:
    """Record a scenario against a stand-in "live" provider that hands out real-looking
    secrets, then check the recording holds none of them and replays cleanly."""
    text = path.read_text(encoding="utf-8")
    for placeholder, secret in PHASE2_LIVE_SECRETS.items():
        text = text.replace(placeholder, secret)
    live = yaml.safe_load(text)
    live_cassette = Cassette("live", live["params"], live["interactions"])
    live_creds = Credentials(
        LIVE_SECRETS[CLIENT_ID], LIVE_SECRETS[CLIENT_SECRET], LIVE_SECRETS[AUTH_CODE]
    )
    scenario = _scenario_for(path)
    upstream = ReplayTransport(live_cassette, f"live {path.name}")
    recorder = RecordingTransport(upstream)
    asyncio.run(scenario(recorder, live_creds, live_cassette.params))
    upstream.verify()

    recorded = recorder.cassette("recorded", live_cassette.params)
    dumped = dump_cassette(recorded)
    for secret in PHASE2_LIVE_SECRETS.values():
        assert secret not in dumped
    _assert_scrubbed(yaml.safe_load(dumped), path.name)
    _assert_no_path_tokens(dumped, path.name)
    replay(load_cassette_text(dumped), scenario, f"recorded {path.name}")


# ----- committed cassettes hold no credentials ------------------------------------------


_BOX_DOWNLOAD_TOKEN: Final = re.compile(r"https://dl\.boxcloud\.com/d/1/([^/?#\s\"']+)")


def _assert_no_path_tokens(text: str, name: str) -> None:
    """Box download URLs carry their token in the path; only the placeholder may appear."""
    for found in _BOX_DOWNLOAD_TOKEN.findall(text):
        assert found == "REDACTED_DOWNLOAD_TOKEN", name


@pytest.mark.parametrize("path", _cassette_files(), ids=_rel)
def test_phase2_cassettes_hold_no_credentials(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert _TOKEN_SHAPES.search(text) is None, path.name
    _assert_scrubbed(yaml.safe_load(text), path.name)
    _assert_no_path_tokens(text, path.name)


# ----- record mode (OCM_VCR_RECORD=1 plus credentials) ----------------------------------

_COMMON_ENV: Final = ("REDIRECT_URI", "SHARE_WITH", "SHARE_DOMAIN")
_CREDENTIAL_ENV: Final = ("CLIENT_ID", "CLIENT_SECRET", "AUTH_CODE")
_PROVIDER_ENV: Final[dict[str, tuple[str, ...]]] = {
    "sharepoint": ("SITE", "LIBRARY", "TEXT_COLUMN", "SITE_GROUP", "SITE_GROUP_EMAIL"),
    "dropbox": (),
    "box": ("AS_USER",),
    "egnyte": ("DOMAIN", "SHARE_GROUP"),
    "sharefile": ("SUBDOMAIN", "APICP", "APPCP", "SHARE_GROUP"),
}


def _record_env(provider: str) -> dict[str, str] | None:
    names = (*_CREDENTIAL_ENV, *_COMMON_ENV, *_PROVIDER_ENV[provider])
    prefix = f"OCM_VCR_{provider.upper()}_"
    values = {n: os.environ.get(prefix + n, "") for n in names}
    return values if all(values.values()) else None


def _record_skip(provider: str) -> pytest.MarkDecorator:
    reason = f"record mode: set OCM_VCR_RECORD=1 and the OCM_VCR_{provider.upper()}_* variables"
    return pytest.mark.skipif(not record_mode() or _record_env(provider) is None, reason=reason)


def _record(provider: str) -> None:
    env = _record_env(provider)
    assert env is not None
    creds = Credentials(env["CLIENT_ID"], env["CLIENT_SECRET"], env["AUTH_CODE"])
    params = {name.lower(): env[name] for name in (*_COMMON_ENV, *_PROVIDER_ENV[provider])}
    recorder = RecordingTransport(httpx.AsyncHTTPTransport(verify=tls_context()))
    asyncio.run(SCENARIOS[provider](recorder, creds, params))
    cassette = recorder.cassette(f"{provider} scenario recorded from the live provider", params)
    RECORDED_DIR.mkdir(exist_ok=True)
    out = RECORDED_DIR / f"{provider}.yaml"
    out.write_text(dump_cassette(cassette), encoding="utf-8")
    replay_file(out)


def test_record_env_names_are_documented() -> None:
    doc = __doc__ or ""
    for provider, names in _PROVIDER_ENV.items():
        for name in names:
            assert f"OCM_VCR_{provider.upper()}_{name}" in doc


@_record_skip("sharepoint")
def test_record_sharepoint_cassette() -> None:
    _record("sharepoint")


@_record_skip("dropbox")
def test_record_dropbox_cassette() -> None:
    _record("dropbox")


@_record_skip("box")
def test_record_box_cassette() -> None:
    _record("box")


@_record_skip("egnyte")
def test_record_egnyte_cassette() -> None:
    _record("egnyte")


@_record_skip("sharefile")
def test_record_sharefile_cassette() -> None:
    _record("sharefile")
