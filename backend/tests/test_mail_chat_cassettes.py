"""Integration tests: Mail_Connectors and Chat connectors replay recorded scenarios (Req 15-16).

Each scenario runs one connector against a cassette in ``tests/cassettes/phase78``, authored
from the providers' documented API responses (see each file's header):

* Gmail (Req 15.1, 15.2): labels, paged messages with metadata, calendar events, contacts,
  raw read; as a destination a new label, ``messages.import`` with
  ``internalDateSource=dateHeader`` and the parent, category and ``UNREAD`` labels,
  ``events.import``, ``people.createContact``, and a delete.
* Exchange Online (Req 15.1, 15.2): breadth-first folders with ``@odata.nextLink`` paging,
  MIME read; as a destination the well-known Inbox, a created child folder, MIME import plus
  the PATCH with ``isRead``, categories and the PR_MESSAGE_FLAGS / delivery / submit time
  extended properties, an event and a contact.
* Slack (Req 16.1): OAuth v2, users, paged conversations, history, thread replies, a file
  download, an uncached re-read, and a body-level ``channel_not_found``.
* Teams (Req 16.1, 16.4, 16.7): the export API as a source, and the ChatMigrator importing
  into a migration-mode channel (``channelCreationMode=migration``, ``startMigration``,
  ``completeMigration``) with the original author and time, an attachment in the channel's
  SharePoint folder, and a fallback-author reply.
* Google Chat (Req 16.1, 16.5): spaces and messages with Directory email lookups as a
  source, and the ChatMigrator importing into an ``importMode`` space, through
  ``completeImport``.

Replay is strict (``tests/cassette.py``): an unexpected request or an unplayed interaction
fails the test. The IMAP connector is tested against an in-process IMAP server instead
(``tests/test_mail_connectors.py``).

Record mode (skipped by default) runs each provider's read-only source scenario against a
live account and writes a scrubbed cassette to ``tests/cassettes/phase78/recorded/``, which
``test_recorded_cassettes_replay`` then replays. It needs ``OCM_VCR_RECORD=1`` and::

    OCM_VCR_<P>_CLIENT_ID, OCM_VCR_<P>_CLIENT_SECRET, OCM_VCR_<P>_AUTH_CODE,
    OCM_VCR_<P>_REDIRECT_URI

for ``<P>`` in ``GMAIL``, ``SLACK``, ``GOOGLE_CHAT``, and for the app-only Graph providers
``OCM_VCR_<P>_CLIENT_ID``, ``OCM_VCR_<P>_CLIENT_SECRET``, ``OCM_VCR_<P>_TENANT`` plus
``OCM_VCR_EXCHANGE_MAILBOX`` and ``OCM_VCR_TEAMS_TEAM`` (``<P>`` = ``EXCHANGE``, ``TEAMS``)::

    pytest -m integration tests/test_mail_chat_cassettes.py -k record
"""

from __future__ import annotations

import asyncio
import copy
import os
import uuid
from collections.abc import AsyncIterator, Callable, Coroutine
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import httpx
import pytest

from ocm.chat.mapping import AuthorResolver, ChannelMapper, ChannelTarget
from ocm.chat.migrator import ChatMigrator, ChatOptions, InMemoryChatIndex
from ocm.chat.model import EXTRA_THREAD_PARENT, ChatMessage
from ocm.connectors.client import ConnectorClient, ConnectorRef
from ocm.connectors.exchange import ExchangeConnector
from ocm.connectors.gmail import GmailConnector
from ocm.connectors.google_chat import GoogleChatConnector
from ocm.connectors.interface import (
    AuthContext,
    Connector,
    DestRef,
    ItemMeta,
    ItemNotFoundError,
    ItemType,
    Scope,
    TokenSet,
    WriteOptions,
)
from ocm.connectors.slack import SlackConnector
from ocm.connectors.teams import TeamsConnector
from ocm.db import DEFAULT_TENANT_ID
from ocm.mail.model import EXTRA_CATEGORIES, CalendarEvent, Contact, encode_list, message_info

from .cassette import (
    ACCESS_TOKEN,
    AUTH_CODE,
    CASSETTE_DIR,
    CLIENT_ID,
    CLIENT_SECRET,
    Cassette,
    CassetteMismatchError,
    RecordingTransport,
    ReplayTransport,
    dump_cassette,
    load_cassette,
    record_mode,
)
from .messaging_fakes import MemoryChat, client

pytestmark = pytest.mark.integration

PHASE78_DIR: Final = CASSETTE_DIR / "phase78"
RECORDED_DIR: Final = PHASE78_DIR / "recorded"
PROVIDERS: Final = ("gmail", "exchange", "slack", "teams", "google_chat")
REDIRECT: Final = "http://localhost:8000/api/v1/oauth/callback"
REPORT: Final = b"quarterly report\n"


def _ctx(**params: str) -> AuthContext:
    return AuthContext(
        tenant_id="t",
        connector_id="c",
        redirect_uri=REDIRECT,
        authorization_code=AUTH_CODE if not params else None,
        params=params,
    )


async def _items(connector: Connector) -> list[ItemMeta]:
    return [m async for m in connector.enumerate(Scope())]


async def _bytes(stream: AsyncIterator[bytes]) -> bytes:
    return b"".join([c async for c in stream])


async def _once(data: bytes) -> AsyncIterator[bytes]:
    yield data


def _replay(name: str) -> tuple[ReplayTransport, Cassette]:
    cassette = load_cassette(PHASE78_DIR / f"{name}.yaml")
    return ReplayTransport(cassette, name), cassette


async def _no_sleep(_: float) -> None:
    return None


def _wrap(connector: Connector) -> ConnectorClient:
    return ConnectorClient(
        connector,
        TokenSet(ACCESS_TOKEN),
        ConnectorRef(DEFAULT_TENANT_ID, uuid.uuid4()),
        sleep=_no_sleep,
    )


# ----- source scenarios (shared by replay and record) -----------------------------------


async def gmail_source(connector: GmailConnector) -> tuple[list[ItemMeta], dict[str, bytes]]:
    await connector.authorize(_ctx())
    items = await _items(connector)
    content: dict[str, bytes] = {}
    for kind in (ItemType.MESSAGE, "event", "contact"):
        first = next(
            (
                m
                for m in items
                if m.type is kind or (isinstance(kind, str) and m.extra.get("mail_kind") == kind)
            ),
            None,
        )
        if first is not None:
            content[first.source_id] = await _bytes(connector.read(first, 64))
    return items, content


async def exchange_source(
    connector: ExchangeConnector,
) -> tuple[list[ItemMeta], dict[str, bytes]]:
    await connector.authorize(_ctx(grant_type="client_credentials"))
    items = await _items(connector)
    content: dict[str, bytes] = {}
    for kind in (ItemType.MESSAGE, "event", "contact"):
        first = next(
            (
                m
                for m in items
                if m.type is kind or (isinstance(kind, str) and m.extra.get("mail_kind") == kind)
            ),
            None,
        )
        if first is not None:
            content[first.source_id] = await _bytes(connector.read(first, 64))
    return items, content


async def chat_source(
    connector: SlackConnector | TeamsConnector | GoogleChatConnector, ctx: AuthContext
) -> tuple[list[ItemMeta], bytes | None]:
    await connector.authorize(ctx)
    items = await _items(connector)
    file = next((m for m in items if m.type is ItemType.FILE), None)
    data = await _bytes(connector.read(file, 8)) if file is not None else None
    return items, data


# ----- Gmail ----------------------------------------------------------------------------


def test_gmail_cassette_replay() -> None:
    transport, _ = _replay("gmail")
    gmail = GmailConnector(
        client_id=CLIENT_ID, client_secret=CLIENT_SECRET, page_size=2, transport=transport
    )

    async def scenario() -> None:
        items, content = await gmail_source(gmail)
        assert gmail.tokens is not None and gmail.tokens.refresh_token is not None
        assert [(m.type, m.path) for m in items] == [
            (ItemType.FOLDER, "/Work/Clients"),
            (ItemType.MESSAGE, "/Messages/18c1a.eml"),
            (ItemType.MESSAGE, "/Messages/18c1b.eml"),
            (ItemType.FILE, "/Calendar/ev1.json"),
            (ItemType.FILE, "/Contacts/c1.json"),
        ]
        m1, m2 = items[1], items[2]
        info = message_info(m1)
        assert info.message_id == "<m1@example.com>" and info.sender == "ann@example.com"
        assert info.recipients == ("bob@example.com",) and info.read is False
        assert info.labels == ("INBOX", "Work/Clients")
        assert info.received_at == datetime(2025, 1, 1, 9, 0, tzinfo=UTC)
        assert info.sent_at == datetime(2025, 1, 1, 9, 0, tzinfo=UTC)
        info2 = message_info(m2)
        assert info2.recipients == ("bob@example.com", "cy@example.com")
        assert info2.cc == ("dee@example.com",) and info2.read is True
        raw = content[m1.source_id]
        assert raw.startswith(b"Message-ID: <m1@example.com>") and len(raw) == 145
        event = CalendarEvent.from_json(content["event:ev1"])
        assert (event.uid, event.summary, event.attendees) == (
            "ev1@google.com",
            "Standup",
            ("bob@example.com",),
        )
        contact = Contact.from_json(content["contact:people/c1"])
        assert contact.emails == ("bob@example.com",)

        # as a destination
        root = DestRef("", "/")
        inbox = await gmail.write(root, _folder("Inbox"), _once(b""), WriteOptions())
        assert (inbox.ref.dest_id, inbox.action) == ("INBOX", "skipped")
        existing = await gmail.write(
            DestRef("", "/Work"), _folder("Clients"), _once(b""), WriteOptions()
        )
        assert (existing.ref.dest_id, existing.action) == ("Label_1", "skipped")
        projects = await gmail.write(root, _folder("Projects"), _once(b""), WriteOptions())
        assert (projects.ref.dest_id, projects.action) == ("Label_2", "created")
        meta = replace(m1, extra={**m1.extra, EXTRA_CATEGORIES: encode_list(["Work/Clients"])})
        imported = await gmail.write(projects.ref, meta, _once(raw), WriteOptions())
        assert (imported.ref.dest_id, imported.size) == ("19d2c", 145)
        ev = await gmail.write(root, items[3], _once(content["event:ev1"]), WriteOptions())
        assert ev.ref.dest_id == "event:imp77"
        ct = await gmail.write(root, items[4], _once(content["contact:people/c1"]), WriteOptions())
        assert ct.ref.dest_id == "contact:people/c99"
        await gmail.delete(imported.ref)
        await gmail.aclose()

    asyncio.run(scenario())
    transport.verify()


def _folder(name: str) -> ItemMeta:
    return ItemMeta(source_id=f"f:{name}", name=name, path="/" + name, type=ItemType.FOLDER)


# ----- Exchange -------------------------------------------------------------------------


def test_exchange_cassette_replay() -> None:
    transport, _ = _replay("exchange")
    exchange = ExchangeConnector(
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        tenant="contoso.onmicrosoft.com",
        user_id="adele@contoso.com",
        page_size=2,
        transport=transport,
    )

    async def scenario() -> None:
        items, content = await exchange_source(exchange)
        assert [(m.type, m.path) for m in items] == [
            (ItemType.FOLDER, "/Inbox"),
            (ItemType.MESSAGE, "/Inbox/AAMsg1.eml"),
            (ItemType.FOLDER, "/Inbox/Projects"),
            (ItemType.FILE, "/Calendar/AAEv.json"),
            (ItemType.FILE, "/Contacts/AACt.json"),
        ]
        message = items[1]
        info = message_info(message)
        assert (info.sender, info.recipients, info.read, info.folder) == (
            "adele@contoso.com",
            ("alex@contoso.com",),
            False,
            "/Inbox",
        )
        assert info.categories == ("Blue category",)
        mime = content[message.source_id]
        assert mime.startswith(b"Message-ID: <e1@contoso.com>")
        event = CalendarEvent.from_json(content["event:AAEv"])
        assert event.uid == "040000008200E00074C5B7101A82E008"
        assert event.attendees == ("alex@contoso.com",)

        root = DestRef("", "/")
        inbox = await exchange.write(root, _folder("Inbox"), _once(b""), WriteOptions())
        assert (inbox.ref, inbox.action) == (DestRef("AAInboxDst", "/Inbox"), "skipped")
        archive = await exchange.write(
            inbox.ref, _folder("Archive 2024"), _once(b""), WriteOptions()
        )
        assert (archive.ref.dest_id, archive.action) == ("AAArch", "created")
        imported = await exchange.write(archive.ref, message, _once(mime), WriteOptions())
        assert imported.ref == DestRef("AAMsgNew", "/Inbox/Archive 2024/AAMsgNew.eml")
        ev = await exchange.write(root, items[3], _once(content["event:AAEv"]), WriteOptions())
        assert ev.ref.dest_id == "event:AAEvNew"
        ct = await exchange.write(root, items[4], _once(content["contact:AACt"]), WriteOptions())
        assert ct.ref.dest_id == "contact:AACtNew"
        await exchange.delete(imported.ref)
        await exchange.aclose()

    asyncio.run(scenario())
    transport.verify()


# ----- Slack ----------------------------------------------------------------------------


def test_slack_cassette_replay() -> None:
    transport, _ = _replay("slack")
    slack = SlackConnector(
        client_id=CLIENT_ID, client_secret=CLIENT_SECRET, page_size=2, transport=transport
    )

    async def scenario() -> None:
        items, data = await chat_source(slack, _ctx())
        assert data == REPORT
        channels = [
            (m.source_id, m.name, m.extra["channel_type"])
            for m in items
            if m.type is ItemType.CHANNEL
        ]
        assert channels == [
            ("C1", "general", "public"),
            ("D1", "dm-bobby", "dm"),
            ("G1", "secret-plans", "private"),
        ]
        posts = {m.source_id: m for m in items if m.type is ItemType.POST}
        assert list(posts) == [
            "C1/1735725600.000200",
            "C1/1735729200.000300",
            "D1/1735812000.000100",
        ]
        reply = posts["C1/1735729200.000300"]
        assert reply.extra[EXTRA_THREAD_PARENT] == "C1/1735725600.000200"
        assert reply.extra["author_email"] == "bob@acme.example"
        parent = ChatMessage.from_json(await _bytes(slack.read(posts["C1/1735725600.000200"], 64)))
        assert parent.text == "Thanks @bobby" and parent.reactions[0].name == "tada"
        assert parent.attachment_ids == ("file:F1",)
        slack._content.clear()  # re-read through conversations.replies
        again = ChatMessage.from_json(await _bytes(slack.read(reply, 64)))
        assert (again.text, again.parent_id) == ("You're welcome", "C1/1735725600.000200")
        with pytest.raises(ItemNotFoundError):
            await slack._call("conversations.history", {"channel": "CGONE", "limit": "2"})
        await slack.aclose()

    asyncio.run(scenario())
    transport.verify()


# ----- Teams ----------------------------------------------------------------------------

T_DEC1 = datetime(2024, 12, 1, 9, 0, tzinfo=UTC)


def test_teams_cassette_replay() -> None:
    transport, _ = _replay("teams")
    teams = TeamsConnector(
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        tenant="contoso.onmicrosoft.com",
        team_id="T1",
        page_size=2,
        transport=transport,
    )

    async def scenario() -> None:
        items, data = await chat_source(teams, _ctx(grant_type="client_credentials"))
        assert data == REPORT
        kinds = [(m.type, m.source_id) for m in items]
        assert kinds == [
            (ItemType.CHANNEL, "T1/19:gen@thread.tacv2"),
            (ItemType.CHANNEL, "T1/19:priv@thread.tacv2"),
            (ItemType.POST, "T1/19:gen@thread.tacv2/1733133600000"),
            (ItemType.FILE, "T1/19:gen@thread.tacv2/1733133600000/attachment:a1"),
            (ItemType.POST, "T1/19:priv@thread.tacv2/1733140800000"),
            (ItemType.POST, "T1/19:gen@thread.tacv2/1733133900000"),
        ]
        reply = items[5]
        assert reply.extra[EXTRA_THREAD_PARENT] == "T1/19:gen@thread.tacv2/1733133600000"
        assert items[2].extra["author_email"] == "adele@contoso.com"

        # destination: the ChatMigrator imports into team T2 in migration mode
        source = MemoryChat()
        general = source.add_channel("C1", "General", T_DEC1)
        source.add_channel("C2", "Ops", datetime(2024, 11, 1, 8, 0, tzinfo=UTC))
        p1 = source.add_post(
            ChatMessage(
                "C1/p1",
                "C1",
                "Report attached",
                datetime(2024, 12, 2, 10, 0, tzinfo=UTC),
                author_id="ua",
                author_name="Adele Vance",
                author_email="adele@contoso.com",
            ),
            general,
        )
        source.add_file(p1, "report.txt", REPORT)
        source.add_post(
            ChatMessage(
                "C1/p2",
                "C1",
                "Thanks!",
                datetime(2024, 12, 2, 10, 5, tzinfo=UTC),
                author_id="ux",
                author_name="Alex Wilber",
                author_email="alex@contoso.com",
                parent_id="C1/p1",
            ),
            general,
        )
        mapper = ChannelMapper(
            {
                "C1": ChannelTarget(team_id="T2", create=True),
                "C2": ChannelTarget(dest_id="T2/19:old@thread.tacv2"),
            }
        )
        options = ChatOptions(mapper=mapper, fallback_account="migration-bot@contoso.com")
        authors = AuthorResolver(
            {"adele@contoso.com": "adele@contoso.com"}, options.fallback_account
        )
        index = InMemoryChatIndex()
        result = await ChatMigrator(client(source), _wrap(teams), options, authors, index).run()
        assert (result.channels, result.written, result.attachments, result.fallback_authors) == (
            2,
            2,
            1,
            1,
        )
        assert result.destinations["C1"] == DestRef("T2/19:new@thread.tacv2", "/General")
        assert index.get("C1/p2") == DestRef(
            "T2/19:new@thread.tacv2/1733133900111", "/General/1733133900111"
        )
        await teams.aclose()

    asyncio.run(scenario())
    transport.verify()


# ----- Google Chat ----------------------------------------------------------------------


def test_google_chat_cassette_replay() -> None:
    transport, _ = _replay("google_chat")
    acting: list[str] = []

    async def user_token(identity: str) -> str:
        acting.append(identity)
        return ACCESS_TOKEN

    chat = GoogleChatConnector(
        client_id=CLIENT_ID,
        client_secret=CLIENT_SECRET,
        resolve_emails=True,
        user_token=user_token,
        page_size=2,
        transport=transport,
    )

    async def scenario() -> None:
        items, data = await chat_source(chat, _ctx())
        assert data == REPORT
        assert [(m.type, m.source_id) for m in items] == [
            (ItemType.CHANNEL, "spaces/AAA"),
            (ItemType.CHANNEL, "spaces/DM1"),
            (ItemType.POST, "spaces/AAA/messages/M1"),
            (ItemType.FILE, "spaces/AAA/messages/M1/attachments/ATT1"),
            (ItemType.POST, "spaces/AAA/messages/M2"),
            (ItemType.POST, "spaces/AAA/messages/M3"),
        ]
        assert items[1].extra["channel_type"] == "dm"
        m1, m2, m3 = items[2], items[4], items[5]
        assert m1.extra["author_email"] == "ann@example.com"
        assert "author_email" not in m2.extra  # sender no longer in the directory
        assert m2.extra[EXTRA_THREAD_PARENT] == m1.source_id
        assert EXTRA_THREAD_PARENT not in m3.extra

        source = MemoryChat()
        eng = source.add_channel("C1", "Eng", datetime(2024, 5, 1, 8, 0, tzinfo=UTC))
        p1 = source.add_post(
            ChatMessage(
                "C1/p1",
                "C1",
                "Design review",
                datetime(2024, 5, 2, 10, 0, tzinfo=UTC),
                author_id="users/111",
                author_name="Ann",
                author_email="ann@example.com",
            ),
            eng,
        )
        source.add_file(p1, "notes.txt", REPORT)
        source.add_post(
            ChatMessage(
                "C1/p2",
                "C1",
                "Looks good",
                datetime(2024, 5, 2, 10, 5, tzinfo=UTC),
                author_id="users/222",
                author_name="Bob",
                parent_id="C1/p1",
            ),
            eng,
        )
        options = ChatOptions(
            mapper=ChannelMapper({"C1": ChannelTarget(create=True)}),
            fallback_account="bot@dest.example",
        )
        authors = AuthorResolver({"ann@example.com": "ann@dest.example"}, options.fallback_account)
        result = await ChatMigrator(
            client(source), _wrap(chat), options, authors, InMemoryChatIndex()
        ).run()
        assert (result.written, result.attachments, result.fallback_authors) == (2, 1, 1)
        assert acting == ["ann@dest.example", "bot@dest.example"]
        await chat.aclose()

    asyncio.run(scenario())
    transport.verify()


# ----- strictness and hygiene -----------------------------------------------------------


def test_every_phase78_provider_has_a_cassette() -> None:
    assert {p.stem for p in PHASE78_DIR.glob("*.yaml")} == set(PROVIDERS)


@pytest.mark.parametrize("name", PROVIDERS)
def test_phase78_cassettes_hold_no_credentials(name: str) -> None:
    text = (PHASE78_DIR / f"{name}.yaml").read_text(encoding="utf-8")
    for line in text.splitlines():
        if "Bearer " in line:
            assert "Bearer REDACTED_ACCESS_TOKEN" in line
        for key in ("access_token:", "refresh_token:", "client_secret:", "code:"):
            if line.strip().startswith(key):
                assert "REDACTED_" in line, line


@pytest.mark.parametrize("name", ["gmail", "exchange"])
def test_phase78_replay_fails_on_a_changed_request(name: str) -> None:
    cassette = load_cassette(PHASE78_DIR / f"{name}.yaml")
    changed = copy.deepcopy(cassette)
    changed.interactions[1]["request"]["url"] += "x"
    transport = ReplayTransport(changed, name)

    async def run() -> None:
        connector: GmailConnector | ExchangeConnector
        if name == "gmail":
            connector = GmailConnector(
                client_id=CLIENT_ID, client_secret=CLIENT_SECRET, transport=transport
            )
            await connector.authorize(_ctx())
        else:
            connector = ExchangeConnector(
                client_id=CLIENT_ID,
                client_secret=CLIENT_SECRET,
                tenant="contoso.onmicrosoft.com",
                user_id="adele@contoso.com",
                transport=transport,
            )
            await connector.authorize(_ctx(grant_type="client_credentials"))
        await _items(connector)

    with pytest.raises(CassetteMismatchError):
        asyncio.run(run())
    with pytest.raises(CassetteMismatchError):
        transport.verify()


# ----- record mode ----------------------------------------------------------------------

_GRAPH: Final = frozenset({"exchange", "teams"})
_EXTRA_ENV: Final = {"exchange": ("MAILBOX",), "teams": ("TEAM",)}


def _record_env(provider: str) -> dict[str, str] | None:
    base = ("CLIENT_ID", "CLIENT_SECRET") + (
        ("TENANT",) if provider in _GRAPH else ("AUTH_CODE", "REDIRECT_URI")
    )
    names = base + _EXTRA_ENV.get(provider, ())
    values = {n: os.environ.get(f"OCM_VCR_{provider.upper()}_{n}", "") for n in names}
    return values if all(values.values()) else None


def _record_skip(provider: str) -> pytest.MarkDecorator:
    return pytest.mark.skipif(
        not record_mode() or _record_env(provider) is None,
        reason=f"set OCM_VCR_RECORD=1 and the OCM_VCR_{provider.upper()}_* variables",
    )


def _source_connector(
    provider: str, env: dict[str, str], transport: httpx.AsyncBaseTransport
) -> tuple[Connector, Callable[[], Coroutine[Any, Any, Any]]]:
    if provider == "gmail":
        gmail = GmailConnector(
            client_id=env["CLIENT_ID"], client_secret=env["CLIENT_SECRET"], transport=transport
        )
        return gmail, lambda: gmail_source(gmail)
    if provider == "exchange":
        exchange = ExchangeConnector(
            client_id=env["CLIENT_ID"],
            client_secret=env["CLIENT_SECRET"],
            tenant=env["TENANT"],
            user_id=env["MAILBOX"],
            transport=transport,
        )
        return exchange, lambda: exchange_source(exchange)
    if provider == "teams":
        teams = TeamsConnector(
            client_id=env["CLIENT_ID"],
            client_secret=env["CLIENT_SECRET"],
            tenant=env["TENANT"],
            team_id=env["TEAM"],
            transport=transport,
        )
        return teams, lambda: chat_source(teams, _ctx(grant_type="client_credentials"))
    chat: SlackConnector | GoogleChatConnector
    if provider == "slack":
        chat = SlackConnector(
            client_id=env["CLIENT_ID"], client_secret=env["CLIENT_SECRET"], transport=transport
        )
    else:
        chat = GoogleChatConnector(
            client_id=env["CLIENT_ID"], client_secret=env["CLIENT_SECRET"], transport=transport
        )
    ctx = AuthContext(
        tenant_id="t",
        connector_id="c",
        redirect_uri=env["REDIRECT_URI"],
        authorization_code=env["AUTH_CODE"],
    )
    return chat, lambda: chat_source(chat, ctx)


def _record(provider: str) -> None:
    env = _record_env(provider)
    assert env is not None
    recorder = RecordingTransport(httpx.AsyncHTTPTransport())
    connector, scenario = _source_connector(provider, env, recorder)

    async def run() -> None:
        await scenario()
        await connector.aclose()  # type: ignore[attr-defined]

    asyncio.run(run())
    params = {"redirect_uri": env.get("REDIRECT_URI", REDIRECT)}
    params |= {k.lower(): env[k] for k in ("TENANT", "MAILBOX", "TEAM") if k in env}
    cassette = recorder.cassette(f"{provider} source scenario (recorded)", params)
    RECORDED_DIR.mkdir(parents=True, exist_ok=True)
    (RECORDED_DIR / f"{provider}.yaml").write_text(dump_cassette(cassette), encoding="utf-8")


@pytest.mark.parametrize(
    "path", sorted(RECORDED_DIR.glob("*.yaml")) if RECORDED_DIR.exists() else [], ids=str
)
def test_recorded_cassettes_replay(path: Path) -> None:
    provider = path.stem
    cassette = load_cassette(path)
    transport = ReplayTransport(cassette, provider)
    env = {
        "CLIENT_ID": CLIENT_ID,
        "CLIENT_SECRET": CLIENT_SECRET,
        "AUTH_CODE": AUTH_CODE,
        **{k.upper(): v for k, v in cassette.params.items()},
    }
    connector, scenario = _source_connector(provider, env, transport)
    asyncio.run(scenario())
    transport.verify()
    del connector


@_record_skip("gmail")
def test_record_gmail_cassette() -> None:
    _record("gmail")


@_record_skip("exchange")
def test_record_exchange_cassette() -> None:
    _record("exchange")


@_record_skip("slack")
def test_record_slack_cassette() -> None:
    _record("slack")


@_record_skip("teams")
def test_record_teams_cassette() -> None:
    _record("teams")


@_record_skip("google_chat")
def test_record_google_chat_cassette() -> None:
    _record("google_chat")
