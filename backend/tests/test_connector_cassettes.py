"""Integration tests: both Storage_Connectors replay full provider scenarios (Req 1.2, 2.1).

Each scenario runs one connector end to end against a cassette in ``tests/cassettes``:
OAuth code exchange, change-feed cursor, paginated enumerate, read, a small upload, a
resumable upload, permission writes, versions, a changes/delta round, and cleanup deletes.
Replay is strict (see ``tests/cassette.py``): any request the cassette does not expect, and
any interaction left unplayed, fails the test.

Record mode (skipped by default) runs the same scenarios against the live providers and
writes scrubbed cassettes to ``tests/cassettes/recorded/``, which
``test_cassette_replays_cleanly`` then replays on every run. Use a dedicated test account
with a small tree (at least one regular file at any depth); the scenario uploads two files
named ``ocm-cassette-*`` to the drive root, shares one, and deletes both at the end.
Review a recording before committing it: tokens are scrubbed, but names, ids and email
addresses from the account are kept. Authorization codes are single use. ::

    OCM_VCR_RECORD=1
    OCM_VCR_GOOGLE_CLIENT_ID, OCM_VCR_GOOGLE_CLIENT_SECRET, OCM_VCR_GOOGLE_AUTH_CODE,
    OCM_VCR_GOOGLE_REDIRECT_URI, OCM_VCR_GOOGLE_SHARE_WITH, OCM_VCR_GOOGLE_SHARE_DOMAIN
    OCM_VCR_ONEDRIVE_CLIENT_ID, OCM_VCR_ONEDRIVE_CLIENT_SECRET, OCM_VCR_ONEDRIVE_AUTH_CODE,
    OCM_VCR_ONEDRIVE_REDIRECT_URI, OCM_VCR_ONEDRIVE_SHARE_WITH, OCM_VCR_ONEDRIVE_SHARE_DOMAIN
    pytest -m integration tests/test_connector_cassettes.py -k record
"""

from __future__ import annotations

import asyncio
import copy
import os
import re
from collections.abc import AsyncIterator, Callable, Coroutine, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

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
from ocm.connectors.google_drive import GoogleDriveConnector, tls_context
from ocm.connectors.onedrive import UPLOAD_FRAGMENT_UNIT, OneDriveConnector

from .cassette import (
    ACCESS_TOKEN,
    AUTH_CODE,
    CASSETTE_DIR,
    CLIENT_ID,
    CLIENT_SECRET,
    REFRESH_TOKEN,
    SECRET_FORM_FIELDS,
    SECRET_JSON_FIELDS,
    SECRET_QUERY_PARAMS,
    Cassette,
    CassetteMismatchError,
    RecordingTransport,
    ReplayTransport,
    dump_cassette,
    load_cassette,
    record_mode,
)

pytestmark = pytest.mark.integration

T0 = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
T_SMALL_CREATED = datetime(2023, 5, 6, 7, 8, 9, tzinfo=UTC)
T_SMALL_MODIFIED = datetime(2023, 6, 7, 8, 9, 10, tzinfo=UTC)
T_LARGE = datetime(2023, 7, 8, 9, 10, 11, tzinfo=UTC)
KIB = 1024
FEED_CHUNK = 64 * KIB
READ_CHUNK = 64 * KIB
SMALL_NAME = "ocm-cassette-small.txt"
LARGE_NAME = "ocm-cassette-large.bin"
SMALL = b"Hello from Open Cloud Migration.\n"
NOTES = b"Quarterly planning notes\n- migrate shared drives first\n- keep version history\n"
GOOGLE_LARGE_SIZE = 300 * KIB  # one 256 KiB resumable chunk plus a final 44 KiB chunk
ONEDRIVE_LARGE_SIZE = 400 * KIB  # one 320 KiB session fragment plus a final 80 KiB one
RECORDED_DIR = CASSETTE_DIR / "recorded"


def pattern(size: int) -> bytes:
    return bytes(i % 251 for i in range(size))


async def feed(data: bytes) -> AsyncIterator[bytes]:
    for start in range(0, len(data), FEED_CHUNK):
        yield data[start : start + FEED_CHUNK]


@dataclass(frozen=True)
class Credentials:
    client_id: str
    client_secret: str
    auth_code: str


REPLAY_CREDENTIALS = Credentials(CLIENT_ID, CLIENT_SECRET, AUTH_CODE)


@dataclass
class Outcome:
    tokens: TokenSet
    cursor: str
    initial_changes: list[Change]
    items: list[ItemMeta]
    read_item: ItemMeta
    content: bytes
    small: WriteResult
    large: WriteResult
    permissions: list[PermissionResult]
    versions: list[VersionMeta]
    changes: list[Change]


Scenario = Callable[
    [httpx.AsyncBaseTransport, Credentials, Mapping[str, str]], Coroutine[Any, Any, Outcome]
]


def _upload_meta(
    name: str, size: int, mime: str, created: datetime, modified: datetime
) -> ItemMeta:
    return ItemMeta(
        source_id=f"local:{name}",
        name=name,
        path=f"/{name}",
        type=ItemType.FILE,
        size=size,
        mime_type=mime,
        created_at=created,
        modified_at=modified,
    )


def _first_regular_file(items: list[ItemMeta]) -> ItemMeta:
    for item in items:
        native = (item.mime_type or "").startswith("application/vnd.google-apps.")
        if item.type is ItemType.FILE and item.size > 0 and not native:
            return item
    raise AssertionError("the scenario needs at least one regular file in the drive")


def _auth_context(creds: Credentials, params: Mapping[str, str], connector_id: str) -> AuthContext:
    return AuthContext(
        tenant_id="cassette",
        connector_id=connector_id,
        redirect_uri=params["redirect_uri"],
        authorization_code=creds.auth_code,
    )


async def google_scenario(
    transport: httpx.AsyncBaseTransport, creds: Credentials, params: Mapping[str, str]
) -> Outcome:
    async with (
        httpx.AsyncClient(transport=transport, follow_redirects=False) as http,
        GoogleDriveConnector(
            client_id=creds.client_id,
            client_secret=creds.client_secret,
            redirect_uri=params["redirect_uri"],
            org_domains=(params["share_domain"],),
            http=http,
            clock=lambda: T0,
            upload_chunk_size=256 * KIB,
            simple_upload_limit=256 * KIB,
            page_size=2,
        ) as drive,
    ):
        tokens = await drive.authorize(_auth_context(creds, params, "google-drive"))
        cursor = await drive.start_cursor()
        items = [item async for item in drive.enumerate(Scope())]
        source = _first_regular_file(items)
        content = b"".join([c async for c in drive.read(source, READ_CHUNK)])
        small = await drive.write(
            drive.root,
            _upload_meta(SMALL_NAME, len(SMALL), "text/plain", T_SMALL_CREATED, T_SMALL_MODIFIED),
            feed(SMALL),
            WriteOptions(),
        )
        large_data = pattern(GOOGLE_LARGE_SIZE)
        large = await drive.write(
            drive.root,
            _upload_meta(LARGE_NAME, len(large_data), "application/octet-stream", T_LARGE, T_LARGE),
            feed(large_data),
            WriteOptions(resumable=True),
        )
        permissions = await drive.write_permissions(
            small.ref,
            [
                Permission(params["share_with"], "reader", "user"),
                Permission(params["share_domain"], "reader", "domain"),
            ],
            notify=False,
        )
        versions = await drive.list_versions(source)
        changes = [change async for change in drive.changes(cursor)]
        for ref in (small.ref, large.ref):
            await drive.delete(ref)
    return Outcome(
        tokens, cursor, [], items, source, content, small, large, permissions, versions, changes
    )


async def onedrive_scenario(
    transport: httpx.AsyncBaseTransport, creds: Credentials, params: Mapping[str, str]
) -> Outcome:
    async with OneDriveConnector(
        client_id=creds.client_id,
        client_secret=creds.client_secret,
        org_domains=(params["share_domain"],),
        transport=transport,
        clock=lambda: T0,
        upload_fragment_size=UPLOAD_FRAGMENT_UNIT,
        page_size=2,
    ) as drive:
        tokens = await drive.authorize(_auth_context(creds, params, "onedrive"))
        initial = [change async for change in drive.changes(None)]
        assert initial, "the initial delta returned no items, so there is no cursor"
        cursor = initial[-1].cursor
        items = [item async for item in drive.enumerate(Scope())]
        source = _first_regular_file(items)
        content = b"".join([c async for c in drive.read(source, READ_CHUNK)])
        root = DestRef("root", "/")
        small = await drive.write(
            root,
            _upload_meta(SMALL_NAME, len(SMALL), "text/plain", T_SMALL_CREATED, T_SMALL_MODIFIED),
            feed(SMALL),
            WriteOptions(),
        )
        large_data = pattern(ONEDRIVE_LARGE_SIZE)
        large = await drive.write(
            root,
            _upload_meta(LARGE_NAME, len(large_data), "application/octet-stream", T_LARGE, T_LARGE),
            feed(large_data),
            WriteOptions(resumable=True),
        )
        permissions = await drive.write_permissions(
            small.ref,
            [
                Permission(params["share_with"], "read", "user"),
                Permission(params["share_domain"], "read", "domain"),
            ],
            notify=False,
        )
        versions = await drive.list_versions(source)
        changes = [change async for change in drive.changes(cursor)]
        for ref in (small.ref, large.ref):
            await drive.delete(ref)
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


SCENARIOS: dict[str, Scenario] = {"google_drive": google_scenario, "onedrive": onedrive_scenario}


def replay(cassette: Cassette, scenario: Scenario, name: str) -> Outcome:
    """Run ``scenario`` against ``cassette``; fail on any mismatch or unplayed interaction."""
    transport = ReplayTransport(cassette, name)
    try:
        outcome = asyncio.run(scenario(transport, REPLAY_CREDENTIALS, cassette.params))
    except Exception as exc:
        if transport.errors:
            raise CassetteMismatchError(transport.errors[0]) from exc
        raise
    transport.verify()
    return outcome


def replay_file(path: Path) -> Outcome:
    return replay(load_cassette(path), SCENARIOS[path.stem], path.name)


def _cassette_files() -> list[Path]:
    files = sorted(CASSETTE_DIR.glob("*.yaml"))
    if RECORDED_DIR.is_dir():
        files += sorted(RECORDED_DIR.glob("*.yaml"))
    return files


# ----- replay of every committed cassette ---------------------------------------------


@pytest.mark.parametrize("path", _cassette_files(), ids=lambda p: str(p.relative_to(CASSETTE_DIR)))
def test_cassette_replays_cleanly(path: Path) -> None:
    outcome = replay_file(path)
    assert outcome.tokens.access_token == ACCESS_TOKEN
    assert outcome.items, "enumerate returned nothing"
    paths = [item.path for item in outcome.items]
    assert len(paths) == len(set(paths))
    assert outcome.content and len(outcome.content) == outcome.read_item.size
    assert outcome.small.size == len(SMALL)
    assert outcome.large.size in (GOOGLE_LARGE_SIZE, ONEDRIVE_LARGE_SIZE)
    assert [r.outcome for r in outcome.permissions] == ["applied", "applied"]
    assert all(not r.notification_sent for r in outcome.permissions)


def test_google_drive_cassette_replay() -> None:
    out = replay_file(CASSETTE_DIR / "google_drive.yaml")

    assert out.tokens == TokenSet(
        ACCESS_TOKEN,
        REFRESH_TOKEN,
        T0 + timedelta(seconds=3599),
        ("https://www.googleapis.com/auth/drive",),
    )
    assert out.cursor == "1047"
    projects = "1Qm3c5yVbT7nJk2Xw9pLhGd4sFzRaEoUi"
    assert [(i.path, i.type, i.parent_id) for i in out.items] == [
        ("/Projects", ItemType.FOLDER, None),
        ("/Budget 2024", ItemType.FILE, None),
        ("/notes.txt", ItemType.FILE, None),
        ("/Projects/plan.pdf", ItemType.FILE, projects),
    ]
    notes = out.items[2]
    assert (notes.size, notes.hash, notes.hash_algorithm) == (
        78,
        "b0b9ad8bc8a3f34f1923277b3a83297a",
        "md5",
    )
    assert notes.owner == "adele@example.com"
    assert out.items[1].mime_type == "application/vnd.google-apps.spreadsheet"
    assert out.read_item == notes
    assert out.content == NOTES

    assert out.small.action == "created"
    assert out.small.ref == DestRef("1Sm4LlUpL0aDeDfIlE7xQ2wE9rT3yU6iO", f"/{SMALL_NAME}")
    assert (out.small.size, out.small.hash) == (33, "943c49c223f20ec1051474a2520ac848")
    assert out.large.ref == DestRef("1Lg8RgUpL0aDeDfIlE2xQ5wE1rT7yU4iP", f"/{LARGE_NAME}")
    assert (out.large.size, out.large.hash) == (
        GOOGLE_LARGE_SIZE,
        "b79ea70797fef4f144daad8687c5a2fd",
    )

    assert out.permissions == [
        PermissionResult("bob@example.com", "reader", "applied", "08734198213587463125"),
        PermissionResult("example.com", "reader", "applied", "13527468790123456789k"),
    ]
    assert out.versions == [
        VersionMeta(
            "0B4nM7kQ2pL9vSmJrZ0ZCa0xQbW5vPQ",
            50,
            "2f2a8cb3c4dd8ab9a4a8c1bf0d8b3e51",
            "md5",
            datetime(2023, 3, 1, 8, 15, tzinfo=UTC),
        )
    ]

    assert [(c.kind, c.source_id, c.cursor) for c in out.changes] == [
        ("modified", "1Sm4LlUpL0aDeDfIlE7xQ2wE9rT3yU6iO", "1047:1"),
        ("created", "1Lg8RgUpL0aDeDfIlE2xQ5wE1rT7yU4iP", "1049"),
        ("deleted", "1Rm6oVeDfIlE9xQ3wE5rT2yU8iO4pA7sD", "1051"),
    ]
    small_change = out.changes[0].item
    assert small_change is not None
    assert (small_change.path, small_change.parent_id) == (f"/{SMALL_NAME}", None)
    assert small_change.modified_at == T_SMALL_MODIFIED
    assert out.changes[2].item is None


def test_onedrive_cassette_replay() -> None:
    out = replay_file(CASSETTE_DIR / "onedrive.yaml")

    assert out.tokens == TokenSet(
        ACCESS_TOKEN,
        REFRESH_TOKEN,
        T0 + timedelta(seconds=4565),
        (
            "https://graph.microsoft.com/Files.ReadWrite.All",
            "https://graph.microsoft.com/User.Read",
        ),
    )
    delta = "https://graph.microsoft.com/v1.0/me/drive/root/delta"
    page1 = delta
    page2 = (
        f"{delta}?token=MzslMjM0OyUyMzE7MzsyMzM3Y2Y0NC0xMjM0LTRhNWItOWM4ZC0x"
        "ZTJmM2E0YjVjNmQ7NjM4MzcyMTk5NTU3MzM2MDAwOzE7"
    )
    delta_link = f"{delta}?token=aTE09NjM4MzcyMTk5NTU3MzM2MDAwOzM7MjMzN2NmNDQ"
    documents = "01BYE5RZ4D5HQS2LYW7RFJ4G7WXQZ2HYMV"
    assert [(c.kind, c.item.path if c.item else None, c.cursor) for c in out.initial_changes] == [
        ("created", "/Documents", f"{page1}#ocm-skip=2"),
        ("created", "/Photos", page2),
        ("created", "/Documents/Report.docx", f"{page2}#ocm-skip=1"),
        ("created", "/notes.txt", delta_link),
    ]
    assert out.cursor == delta_link

    assert [(i.path, i.type, i.parent_id) for i in out.items] == [
        ("/Documents", ItemType.FOLDER, None),
        ("/notes.txt", ItemType.FILE, None),
        ("/Photos", ItemType.FOLDER, None),
        ("/Documents/Report.docx", ItemType.FILE, documents),
    ]
    notes = out.items[1]
    assert (notes.size, notes.hash, notes.hash_algorithm) == (
        78,
        "amIsW3Kx3PYZubgCUXBWDb3c6+o=",
        "quickXorHash",
    )
    assert notes.owner == "adele@contoso.com"
    assert notes.modified_at == datetime(2023, 5, 20, 13, 2, 44, tzinfo=UTC)
    assert out.read_item == notes
    assert out.content == NOTES

    assert out.small.action == "created"
    assert out.small.ref == DestRef("01BYE5RZ3SMALLUPL0ADQZ6WY2H6CASSET", f"/{SMALL_NAME}")
    assert (out.small.size, out.small.hash) == (33, "fpSBfhHr7FCeUTpORGSY3Rhvoj4=")
    assert out.large.ref == DestRef("01BYE5RZ5LARGEUPL0ADQZ6WY2H6CASSET", f"/{LARGE_NAME}")
    assert (out.large.size, out.large.hash) == (
        ONEDRIVE_LARGE_SIZE,
        "JR/E11pS/OfZSU/pMIUSIY6A504=",
    )

    assert out.permissions == [
        PermissionResult(
            "bob@contoso.com", "read", "applied", "aTowIy5mfG1lbWJlcnNoaXB8Ym9iQGNvbnRvc28uY29t"
        ),
        PermissionResult("contoso.com", "read", "applied", "c3f9a8e1-2b4d-4c6e-8f0a-1b2c3d4e5f60"),
    ]
    assert [(v.version_id, v.size) for v in out.versions] == [("1.0", 25), ("2.0", 61)]

    next_delta = f"{delta}?token=aTE09NjM4MzcyMjA1MDAwMDAwMDAwOzU7MjMzN2NmNDQ"
    assert [(c.kind, c.source_id, c.cursor) for c in out.changes] == [
        ("modified", "01BYE5RZ3SMALLUPL0ADQZ6WY2H6CASSET", f"{delta_link}#ocm-skip=2"),
        ("modified", "01BYE5RZ5LARGEUPL0ADQZ6WY2H6CASSET", f"{delta_link}#ocm-skip=3"),
        ("deleted", "01BYE5RZ3DELETEDITEMQZ6WY2H6CASSE", next_delta),
    ]
    large_change = out.changes[1].item
    assert large_change is not None
    assert (large_change.path, large_change.parent_id) == (f"/{LARGE_NAME}", None)
    assert large_change.created_at == T_LARGE


# ----- strictness: replay fails on anything the cassette does not expect ---------------


def _hand_cassettes() -> list[Path]:
    return sorted(CASSETTE_DIR.glob("*.yaml"))


def _mutations() -> list[tuple[str, int]]:
    return [
        (path.name, index)
        for path in _hand_cassettes()
        for index in range(len(load_cassette(path).interactions))
    ]


@pytest.mark.parametrize(("name", "index"), _mutations())
def test_replay_fails_when_any_interaction_is_changed(name: str, index: int) -> None:
    cassette = load_cassette(CASSETTE_DIR / name)
    mutated = copy.deepcopy(cassette)
    mutated.interactions[index]["request"]["url"] += "-changed"
    with pytest.raises(CassetteMismatchError, match=f"request #{index + 1} "):
        replay(mutated, SCENARIOS[Path(name).stem], name)


@pytest.mark.parametrize("path", _hand_cassettes(), ids=lambda p: p.name)
def test_replay_fails_on_extra_and_missing_requests(path: Path) -> None:
    cassette = load_cassette(path)
    scenario = SCENARIOS[path.stem]
    short = copy.deepcopy(cassette)
    short.interactions.pop()
    with pytest.raises(CassetteMismatchError, match="past the end of the cassette"):
        replay(short, scenario, path.name)
    extra = copy.deepcopy(cassette)
    extra.interactions.append(copy.deepcopy(cassette.interactions[-1]))
    with pytest.raises(CassetteMismatchError, match="1 interaction\\(s\\) not played"):
        replay(extra, scenario, path.name)


def test_replay_checks_query_body_and_authorization() -> None:
    cassette = Cassette(
        "unit",
        interactions=[
            {
                "request": {
                    "method": "POST",
                    "url": "https://api.example.test/items",
                    "query": {"fields": "id"},
                    "json": {"name": "a"},
                },
                "response": {"status": 200, "json": {"id": "1"}},
            }
        ],
    )

    async def send(**kwargs: Any) -> ReplayTransport:
        transport = ReplayTransport(cassette)
        async with httpx.AsyncClient(transport=transport) as client:
            with pytest.raises(CassetteMismatchError):
                await client.post("https://api.example.test/items", **kwargs)
        return transport

    cases: list[dict[str, Any]] = [
        {"params": {"fields": "name"}, "json": {"name": "a"}},
        {"params": {"fields": "id", "extra": "1"}, "json": {"name": "a"}},
        {"params": {"fields": "id"}, "json": {"name": "b"}},
        {"params": {"fields": "id"}, "content": b"raw"},
        {"params": {"fields": "id"}, "json": {"name": "a"}, "headers": {"Authorization": "x"}},
    ]
    for kwargs in cases:
        transport = asyncio.run(send(**kwargs))
        assert transport.errors and transport.played == 0


# ----- recording scrubs secrets and produces a cassette that replays -------------------

LIVE_SECRETS = {
    ACCESS_TOKEN: "ya29.a0AfB_byLiveAccessToken-0123456789abcdefghij",
    REFRESH_TOKEN: "1//0gLiveRefreshToken-0123456789abcdefghijklmnop",
    CLIENT_ID: "123456789012-live0client0id.apps.googleusercontent.com",
    CLIENT_SECRET: "GOCSPX-LiveClientSecret0123456789",
    AUTH_CODE: "4/0AeaYSHLiveAuthorizationCode0123456789",
    "REDACTED_UPLOAD_ID": "ADPycdtLiveUploadSessionId0123456789abcdef",
    "REDACTED_TEMPAUTH": "eyJ0eXAiOiJKV1QiLCJhbGciOiJub25lIn0.eyJhdWQiOiJsaXZlIn0.",
}


@pytest.mark.parametrize("path", _hand_cassettes(), ids=lambda p: p.name)
def test_recording_scrubs_secrets_and_replays(path: Path) -> None:
    """Record a scenario against a stand-in "live" provider that hands out real-looking
    secrets, then check the recording holds none of them and replays cleanly."""
    text = path.read_text(encoding="utf-8")
    for placeholder, secret in LIVE_SECRETS.items():
        text = text.replace(placeholder, secret)
    live = yaml.safe_load(text)
    live_cassette = Cassette("live", live["params"], live["interactions"])
    live_creds = Credentials(
        LIVE_SECRETS[CLIENT_ID], LIVE_SECRETS[CLIENT_SECRET], LIVE_SECRETS[AUTH_CODE]
    )
    scenario = SCENARIOS[path.stem]
    upstream = ReplayTransport(live_cassette, f"live {path.name}")
    recorder = RecordingTransport(upstream)
    asyncio.run(scenario(recorder, live_creds, live_cassette.params))
    upstream.verify()

    recorded = recorder.cassette("recorded", live_cassette.params)
    dumped = dump_cassette(recorded)
    for secret in LIVE_SECRETS.values():
        assert secret not in dumped
    _assert_scrubbed(yaml.safe_load(dumped), path.name)
    replay(load_cassette_text(dumped), scenario, f"recorded {path.name}")


def load_cassette_text(text: str) -> Cassette:
    raw = yaml.safe_load(text)
    return Cassette(raw["scenario"], raw["params"], raw["interactions"])


def test_recording_refuses_to_keep_an_unscrubbed_secret() -> None:
    token = "ya29.a0AfB_secretThatEndsUpInABody"  # noqa: S105 - test value

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"note": f"your token is {token}"})

    async def run() -> RecordingTransport:
        recorder = RecordingTransport(httpx.MockTransport(handler))
        async with httpx.AsyncClient(transport=recorder) as client:
            await client.get(
                "https://api.example.test/x", headers={"Authorization": f"Bearer {token}"}
            )
        return recorder

    recorder = asyncio.run(run())
    with pytest.raises(AssertionError, match="survived scrubbing"):
        recorder.cassette("leak", {})


# ----- committed cassettes hold no credentials ------------------------------------------

_TOKEN_SHAPES = re.compile(
    r"ya29\.|1//0[\w-]{10,}|GOCSPX-|\beyJ[\w-]{10,}\.|\bEw[A-Za-z0-9+/]{100,}"
)


def _assert_scrubbed(data: Any, name: str) -> None:
    for interaction in data["interactions"]:
        request = interaction["request"]
        auth = (request.get("headers") or {}).get("Authorization")
        assert auth in (None, f"Bearer {ACCESS_TOKEN}"), name
        for key, value in (request.get("form") or {}).items():
            if key in SECRET_FORM_FIELDS:
                assert value == SECRET_FORM_FIELDS[key], (name, key)
        for key, value in (request.get("query") or {}).items():
            if key in SECRET_QUERY_PARAMS:
                assert value == SECRET_QUERY_PARAMS[key], (name, key)
    stack: list[Any] = [data]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            for key, value in node.items():
                if key in SECRET_JSON_FIELDS and isinstance(value, str):
                    assert value == SECRET_JSON_FIELDS[key], (name, key)
                stack.append(value)
        elif isinstance(node, list):
            stack.extend(node)
        elif isinstance(node, str) and "?" in node:
            for key in SECRET_QUERY_PARAMS:
                for found in re.findall(rf"[?&]{key}=([^&#]*)", node):
                    assert found == SECRET_QUERY_PARAMS[key], (name, key)


@pytest.mark.parametrize("path", _cassette_files(), ids=lambda p: str(p.relative_to(CASSETTE_DIR)))
def test_cassettes_hold_no_credentials(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert _TOKEN_SHAPES.search(text) is None, path.name
    _assert_scrubbed(yaml.safe_load(text), path.name)


# ----- record mode (OCM_VCR_RECORD=1 plus credentials) ----------------------------------


def _record_env(provider: str) -> dict[str, str] | None:
    names = (
        "CLIENT_ID",
        "CLIENT_SECRET",
        "AUTH_CODE",
        "REDIRECT_URI",
        "SHARE_WITH",
        "SHARE_DOMAIN",
    )
    values = {n: os.environ.get(f"OCM_VCR_{provider}_{n}", "") for n in names}
    return values if all(values.values()) else None


def _record_skip(provider: str) -> pytest.MarkDecorator:
    reason = f"record mode: set OCM_VCR_RECORD=1 and the OCM_VCR_{provider}_* variables"
    return pytest.mark.skipif(not record_mode() or _record_env(provider) is None, reason=reason)


def _record(name: str, provider: str) -> None:
    env = _record_env(provider)
    assert env is not None
    creds = Credentials(env["CLIENT_ID"], env["CLIENT_SECRET"], env["AUTH_CODE"])
    params = {
        "redirect_uri": env["REDIRECT_URI"],
        "share_with": env["SHARE_WITH"],
        "share_domain": env["SHARE_DOMAIN"],
    }
    recorder = RecordingTransport(httpx.AsyncHTTPTransport(verify=tls_context()))
    asyncio.run(SCENARIOS[name](recorder, creds, params))
    cassette = recorder.cassette(f"{name} scenario recorded from the live provider", params)
    RECORDED_DIR.mkdir(exist_ok=True)
    out = RECORDED_DIR / f"{name}.yaml"
    out.write_text(dump_cassette(cassette), encoding="utf-8")
    replay_file(out)


@_record_skip("GOOGLE")
def test_record_google_drive_cassette() -> None:
    _record("google_drive", "GOOGLE")


@_record_skip("ONEDRIVE")
def test_record_onedrive_cassette() -> None:
    _record("onedrive", "ONEDRIVE")
