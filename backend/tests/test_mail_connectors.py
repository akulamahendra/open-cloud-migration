"""Mail_Connector and mail engine tests (Req 15.1-15.6).

* IMAP source against an in-process IMAP4rev1 server over TLS (``tests/imap_server.py``):
  folders, message metadata, read-only fetch, UIDVALIDITY checks, the UID change cursor,
  XOAUTH2, and refusal of plaintext servers.
* LabelStrategy, filter and Message-ID examples.
* ``run_mail_pass`` on SQLite: the persisted Message-ID index makes the second pass a no-op.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ocm.connectors.client import ConnectorClient
from ocm.connectors.imap import (
    ImapConnector,
    decode_mutf7,
    encode_mutf7,
    format_source_id,
    parse_source_id,
)
from ocm.connectors.interface import (
    AuthContext,
    AuthExpiredError,
    ConnectorError,
    DestRef,
    ItemMeta,
    ItemType,
    Scope,
    TransientConnectorError,
    WriteOptions,
)
from ocm.db import DEFAULT_TENANT_ID, AuditEntry, ConnectorInstance, JobKind, MigrationJob
from ocm.db.messaging import MailMessageIndex
from ocm.mail.dedupe import normalize_message_id
from ocm.mail.filters import MailFilter, folder_matches
from ocm.mail.labels import LabelStrategy, Placement, folder_for_label, place_message
from ocm.mail.migrator import MailOptions
from ocm.mail.model import MessageInfo, message_info
from ocm.mail.tasks import run_mail_pass

from .engine_harness import memory_engine
from .imap_server import FakeImapServer, Message, client_context, make_certificate
from .messaging_fakes import MemoryMailbox, client

RAW1 = (
    b"Message-ID: <one@example.com>\r\nFrom: Ann <ann@example.com>\r\nTo: bob@example.com\r\n"
    b"Cc: cy@example.com\r\nDate: Wed, 01 Jan 2025 09:59:00 +0000\r\nSubject: hi\r\n\r\nHello\r\n"
)
RAW2 = (
    b"Message-ID: <two@example.com>\r\nFrom: bob@example.com\r\nTo: ann@example.com\r\n"
    b"Date: Thu, 02 Jan 2025 08:00:00 +0000\r\n\r\nSecond\r\n"
)


@pytest.fixture
def certificate(tmp_path: Path) -> tuple[Path, Path]:
    return make_certificate(tmp_path)


@pytest.fixture
def imap(certificate: tuple[Path, Path]) -> Iterator[FakeImapServer]:
    server = FakeImapServer(*certificate)
    server.add("INBOX", 7, Message(3, RAW1, ("\\Seen",)), Message(5, RAW2))
    server.add("Sent Items", 9, Message(1, RAW2, ("\\Seen",), "02-Jan-2025 08:00:00 +0000"))
    with server:
        yield server


def _connector(server: FakeImapServer, cert: Path, **kwargs: object) -> ImapConnector:
    return ImapConnector(
        host="127.0.0.1",
        port=server.port,
        username="ann",
        password="pw",  # noqa: S106
        ssl_context=client_context(cert),
        timeout=10,
        **kwargs,  # type: ignore[arg-type]
    )


async def _all(connector: ImapConnector) -> list[ItemMeta]:
    return [m async for m in connector.enumerate(Scope())]


async def _read(connector: ImapConnector, meta: ItemMeta) -> bytes:
    return b"".join([c async for c in connector.read(meta, 7)])


def test_imap_enumerates_folders_and_message_metadata_over_tls(
    imap: FakeImapServer, certificate: tuple[Path, Path]
) -> None:
    connector = _connector(imap, certificate[0])
    items = asyncio.run(_all(connector))
    folders = [m.path for m in items if m.type is ItemType.FOLDER]
    assert folders == ["/Inbox", "/Sent Items"]
    messages = {m.source_id: m for m in items if m.type is ItemType.MESSAGE}
    assert set(messages) == {
        "imap:INBOX;UIDVALIDITY=7;UID=3",
        "imap:INBOX;UIDVALIDITY=7;UID=5",
        "imap:Sent Items;UIDVALIDITY=9;UID=1",
    }
    first = message_info(messages["imap:INBOX;UIDVALIDITY=7;UID=3"])
    assert first == MessageInfo(
        message_id="<one@example.com>",
        sender="ann@example.com",
        recipients=("bob@example.com",),
        cc=("cy@example.com",),
        sent_at=datetime(2025, 1, 1, 9, 59, tzinfo=UTC),
        received_at=datetime(2025, 1, 1, 10, 0, tzinfo=UTC),
        read=True,
        folder="/Inbox",
    )
    assert message_info(messages["imap:INBOX;UIDVALIDITY=7;UID=5"]).read is False
    assert asyncio.run(_read(connector, messages["imap:INBOX;UIDVALIDITY=7;UID=3"])) == RAW1
    # Folders are opened read-only and bodies fetched with BODY.PEEK (no \Seen change).
    assert all(not c.startswith("SELECT") for c in imap.commands)
    assert any("BODY.PEEK[]" in c for c in imap.commands)


def test_imap_read_fails_when_uidvalidity_changes(
    imap: FakeImapServer, certificate: tuple[Path, Path]
) -> None:
    connector = _connector(imap, certificate[0])
    items = asyncio.run(_all(connector))
    target = next(m for m in items if m.source_id.endswith("UID=3"))
    imap.folders["INBOX"].uidvalidity = 8
    with pytest.raises(ConnectorError) as info:
        asyncio.run(_read(connector, target))
    assert info.value.code == "UIDVALIDITY_CHANGED"


def test_imap_change_cursor_tracks_uids_per_uidvalidity(
    imap: FakeImapServer, certificate: tuple[Path, Path]
) -> None:
    connector = _connector(imap, certificate[0])
    cursor = asyncio.run(connector.latest_cursor())
    assert json.loads(cursor) == {"folders": {"INBOX": [7, 5], "Sent Items": [9, 1]}}

    async def changes(c: str) -> list[str]:
        return [ch.source_id async for ch in connector.changes(c)]

    assert asyncio.run(changes(cursor)) == []
    imap.add("INBOX", 7, Message(6, RAW1.replace(b"one@", b"three@")))
    assert asyncio.run(changes(cursor)) == ["imap:INBOX;UIDVALIDITY=7;UID=6"]
    imap.folders["Sent Items"].uidvalidity = 10  # renumbered: the whole folder again
    assert asyncio.run(changes(cursor)) == [
        "imap:INBOX;UIDVALIDITY=7;UID=6",
        "imap:Sent Items;UIDVALIDITY=10;UID=1",
    ]
    with pytest.raises(ConnectorError):
        asyncio.run(changes("not json"))


def test_imap_xoauth2_and_bad_credentials(
    imap: FakeImapServer, certificate: tuple[Path, Path]
) -> None:
    from ocm.connectors.interface import TokenSet

    imap.token = "tok-123"  # noqa: S105 - test token
    oauth = ImapConnector(
        host="127.0.0.1",
        port=imap.port,
        username="ann",
        tokens=TokenSet("tok-123"),
        ssl_context=client_context(certificate[0]),
    )
    assert asyncio.run(oauth.authorize(_ctx())).access_token == "tok-123"  # noqa: S105
    bad = ImapConnector(
        host="127.0.0.1",
        port=imap.port,
        username="ann",
        password="wrong",  # noqa: S106
        ssl_context=client_context(certificate[0]),
    )
    with pytest.raises(AuthExpiredError):
        asyncio.run(bad.authorize(_ctx()))


def _ctx() -> AuthContext:
    return AuthContext(tenant_id="t", connector_id="c")


def test_imap_refuses_plaintext_servers(certificate: tuple[Path, Path]) -> None:
    with FakeImapServer(None, None) as plain:
        connector = _connector(plain, certificate[0])
        with pytest.raises(TransientConnectorError):
            asyncio.run(_all(connector))


def test_imap_is_source_only(imap: FakeImapServer, certificate: tuple[Path, Path]) -> None:
    connector = _connector(imap, certificate[0])

    async def write() -> None:
        async def data() -> object:
            yield b""

        meta = ItemMeta("x", "x", "/x", ItemType.MESSAGE)
        await connector.write(DestRef("", "/"), meta, data(), WriteOptions())  # type: ignore[arg-type]

    with pytest.raises(ConnectorError) as info:
        asyncio.run(write())
    assert info.value.code == "READ_ONLY"


def test_modified_utf7_round_trip_and_source_ids() -> None:
    for name in ("INBOX", "Entwürfe", "日本語", "A&B", "Café/Été"):
        assert decode_mutf7(encode_mutf7(name)) == name
    assert encode_mutf7("A&B") == "A&-B"
    assert encode_mutf7("Entwürfe") == "Entw&APw-rfe"
    ref = parse_source_id("imap:Sent Items;UIDVALIDITY=9;UID=12")
    assert (ref.folder, ref.uidvalidity, ref.uid) == ("Sent Items", 9, 12)
    assert format_source_id(ref) == "imap:Sent Items;UIDVALIDITY=9;UID=12"


# ----- label strategy, filters, Message-ID examples --------------------------------------


@pytest.mark.parametrize(
    ("strategy", "labels", "expected"),
    [
        (LabelStrategy.NESTED_PATH, ["Work/Clients", "INBOX"], Placement("/Work/Clients")),
        (LabelStrategy.NESTED_PATH, ["b", "a", "UNREAD"], Placement("/a", ("b",))),
        (LabelStrategy.FIRST_LABEL_AS_FOLDER, ["Work/Clients"], Placement("/Work - Clients")),
        (LabelStrategy.CATEGORY_PLUS_INBOX, ["INBOX", "Work"], Placement("/Inbox", ("Work",))),
        (LabelStrategy.CATEGORY_PLUS_INBOX, ["Work"], Placement("/Archive", ("Work",))),
        (LabelStrategy.NESTED_PATH, ["SENT", "STARRED"], Placement("/Sent Items")),
    ],
)
def test_label_strategy_examples(
    strategy: LabelStrategy, labels: list[str], expected: Placement
) -> None:
    assert place_message(labels, strategy) == expected


def test_label_to_folder_examples() -> None:
    assert folder_for_label("INBOX", LabelStrategy.FIRST_LABEL_AS_FOLDER) == "/Inbox"
    assert folder_for_label("UNREAD", LabelStrategy.NESTED_PATH) is None
    assert folder_for_label("Work", LabelStrategy.CATEGORY_PLUS_INBOX) is None


def test_filters_and_options() -> None:
    assert folder_matches("/Projects/2024", "projects")
    assert not folder_matches("/Projects-old", "Projects")
    flt = MailFilter.from_options(
        {
            "received_after": "2025-01-01T00:00:00Z",
            "received_before": "2025-02-01T00:00:00Z",
            "include_folders": ["/Inbox"],
            "exclude_folders": ["/Inbox/Spam"],
        }
    )
    inside = datetime(2025, 1, 15, tzinfo=UTC)
    assert flt.matches(inside, ["/Inbox/Team"])
    assert not flt.matches(inside, ["/Inbox/Spam"])
    assert not flt.matches(datetime(2025, 2, 1, tzinfo=UTC), ["/Inbox"])  # before is exclusive
    assert not flt.matches(None, ["/Inbox"])
    with pytest.raises(ValueError, match="earlier"):
        MailFilter.from_options({"received_after": "2025-02-01", "received_before": "2025-01-01"})
    options = MailOptions.from_options({"mail": {"label_strategy": "category_plus_inbox"}})
    assert options.strategy is LabelStrategy.CATEGORY_PLUS_INBOX
    assert normalize_message_id(" <AbC@Example.com> ") == "abc@example.com"
    assert normalize_message_id("   ") is None


# ----- run_mail_pass on SQLite ----------------------------------------------------------


def test_run_mail_pass_records_index_and_second_pass_is_a_noop() -> None:
    engine = memory_engine()
    source, dest = MemoryMailbox(), MemoryMailbox()
    source.add_folder("/Inbox")
    for i in range(3):
        info = MessageInfo(
            message_id=f"<m{i}@x>",
            sender="ann@x",
            recipients=("bob@x",),
            cc=(),
            sent_at=None,
            received_at=datetime(2025, 1, 1 + i, tzinfo=UTC),
            read=i % 2 == 0,
            folder="/Inbox",
        )
        source.add_message(info, f"Message-ID: <m{i}@x>\r\n\r\n{i}".encode())
    source.add_document("event", "uid-1", b'{"kind": "event", "uid": "uid-1"}')
    with Session(engine) as session:
        conns = [
            ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=n, type="memory")
            for n in ("src", "dst")
        ]
        session.add_all(conns)
        session.flush()
        job = MigrationJob(
            tenant_id=DEFAULT_TENANT_ID,
            kind=JobKind.MAIL,
            source_conn=conns[0].id,
            dest_conn=conns[1].id,
            options_json={"mail": {"received_after": "2025-01-02T00:00:00Z"}},
        )
        session.add(job)
        session.commit()
        job_id, ids = job.id, {conns[0].id: source, conns[1].id: dest}

    clients: dict[uuid.UUID, ConnectorClient] = {k: client(v) for k, v in ids.items()}

    async def resolve(session: Session, instance: ConnectorInstance) -> ConnectorClient:
        return clients[instance.id]

    def factory() -> Session:
        return Session(engine, expire_on_commit=False)

    first = asyncio.run(run_mail_pass(job_id, factory, resolve))
    assert (first.written, first.filtered) == (3, 1)  # two messages and the event
    second = asyncio.run(run_mail_pass(job_id, factory, resolve))
    assert (second.written, second.duplicates) == (0, 3)
    with Session(engine) as session:
        keys = set(session.scalars(select(MailMessageIndex.message_key)))
        assert keys == {"m1@x", "m2@x", "event:uid-1"}
        audits = session.scalar(
            select(func.count()).select_from(AuditEntry).where(AuditEntry.action == "mail.pass")
        )
        assert audits == 2
    assert [m.folder for m in dest.messages] == ["/Inbox", "/Inbox"]


def test_run_mail_pass_rejects_other_job_kinds() -> None:
    engine = memory_engine()
    with Session(engine) as session:
        conns = [
            ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=n, type="memory")
            for n in ("s", "d")
        ]
        session.add_all(conns)
        session.flush()
        job = MigrationJob(
            tenant_id=DEFAULT_TENANT_ID,
            kind=JobKind.STORAGE,
            source_conn=conns[0].id,
            dest_conn=conns[1].id,
        )
        session.add(job)
        session.commit()
        job_id = job.id

    async def resolve(session: Session, instance: ConnectorInstance) -> ConnectorClient:
        raise AssertionError("not reached")

    with pytest.raises(ValueError, match="not mail"):
        asyncio.run(run_mail_pass(job_id, lambda: Session(engine), resolve))
