"""Chat connector and chat engine tests (Req 16).

* Slack export ZIP source: channels, DMs, threads, skipped system messages.
* Slack error mapping, ChannelMapper option validation, the Google Chat impersonation rule.
* ``run_chat_pass`` on SQLite: confirmed and valid User_Mappings choose the author, the
  chat message index keeps a re-run from posting twice and lets a later reply find its
  thread.
"""

from __future__ import annotations

import asyncio
import io
import json
import uuid
import zipfile
from datetime import UTC, datetime
from pathlib import Path

import pytest
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.chat.mapping import ChannelMapper, ChannelTarget, PostAs
from ocm.chat.migrator import ChatOptions
from ocm.chat.model import EXTRA_THREAD_PARENT, ChatMessage
from ocm.chat.tasks import run_chat_pass
from ocm.connectors.client import ConnectorClient
from ocm.connectors.google_chat import GoogleChatConnector
from ocm.connectors.interface import (
    AuthExpiredError,
    ConnectorError,
    DestRef,
    ItemNotFoundError,
    ItemType,
    RateLimitedError,
    Scope,
)
from ocm.connectors.slack import SlackExportConnector, _api_error
from ocm.db import DEFAULT_TENANT_ID, ConnectorInstance, JobKind, MigrationJob, UserMapping
from ocm.db.mapping import MappingMethod
from ocm.db.messaging import ChatMessageIndex

from .engine_harness import memory_engine
from .messaging_fakes import MemoryChat, client

T0 = datetime(2025, 3, 1, 9, 0, tzinfo=UTC)


def _export(tmp_path: Path) -> Path:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr(
            "users.json",
            json.dumps(
                [
                    {"id": "U1", "name": "ann", "profile": {"real_name": "Ann", "email": "ann@x"}},
                    {"id": "U2", "name": "bob", "profile": {"real_name": "Bob", "email": "bob@x"}},
                ]
            ),
        )
        zf.writestr("channels.json", json.dumps([{"id": "C1", "name": "general", "created": 1}]))
        zf.writestr("dms.json", json.dumps([{"id": "D1", "members": ["U1", "U2"]}]))
        zf.writestr(
            "general/2025-03-01.json",
            json.dumps(
                [
                    {
                        "type": "message",
                        "user": "U1",
                        "text": "hi",
                        "ts": "1740819600.000100",
                        "thread_ts": "1740819600.000100",
                        "reply_count": 1,
                    },
                    {
                        "type": "message",
                        "user": "U2",
                        "text": "yo",
                        "ts": "1740819660.000200",
                        "thread_ts": "1740819600.000100",
                    },
                    {
                        "type": "message",
                        "subtype": "channel_join",
                        "user": "U2",
                        "ts": "1740819000.000001",
                    },
                ]
            ),
        )
        zf.writestr(
            "D1/2025-03-02.json",
            json.dumps([{"type": "message", "user": "U2", "text": "dm", "ts": "1740906000.0"}]),
        )
    path = tmp_path / "export.zip"
    path.write_bytes(buffer.getvalue())
    return path


def test_slack_export_source(tmp_path: Path) -> None:
    connector = SlackExportConnector(_export(tmp_path))

    async def run() -> list[tuple[ItemType, str, str | None]]:
        await connector.authorize(None)  # type: ignore[arg-type]
        items = [m async for m in connector.enumerate(Scope())]
        reply = next(m for m in items if m.source_id == "C1/1740819660.000200")
        message = ChatMessage.from_json(b"".join([c async for c in connector.read(reply, 64)]))
        assert (message.text, message.author_email) == ("yo", "bob@x")
        return [(m.type, m.source_id, m.extra.get(EXTRA_THREAD_PARENT)) for m in items]

    assert asyncio.run(run()) == [
        (ItemType.CHANNEL, "C1", None),
        (ItemType.POST, "C1/1740819600.000100", None),
        (ItemType.POST, "C1/1740819660.000200", "C1/1740819600.000100"),
        (ItemType.CHANNEL, "D1", None),
        (ItemType.POST, "D1/1740906000.0", None),
    ]


def test_slack_body_errors_map_to_connector_errors() -> None:
    assert isinstance(_api_error("invalid_auth"), AuthExpiredError)
    limited = _api_error("ratelimited", 3.0)
    assert isinstance(limited, RateLimitedError) and limited.retry_after == 3.0
    assert isinstance(_api_error("channel_not_found"), ItemNotFoundError)
    assert _api_error("missing_scope").code == "SLACK_MISSING_SCOPE"


def test_channel_mapper_options() -> None:
    mapper = ChannelMapper.from_options(
        {
            "chat": {
                "channels": [
                    {"source": "C1", "create": True, "team": "T"},
                    {"source": "C2", "dest": "T/19:x"},
                ]
            }
        }
    )
    assert mapper.source_ids() == ("C1", "C2")
    with pytest.raises(ValueError, match="exactly one"):
        ChannelTarget()
    with pytest.raises(ValueError, match="twice"):
        ChannelMapper.from_options({"chat": {"channels": [{"source": "C", "create": True}] * 2}})
    with pytest.raises(ValueError, match="fallback_account"):
        ChatOptions.from_options({"chat": {"channels": []}})


def test_google_chat_import_requires_impersonation_for_other_authors() -> None:
    connector = GoogleChatConnector(client_id="c", account="bot@x")

    async def post(identity: str) -> None:
        message = ChatMessage("s/1", "s", "hi", T0)
        await connector.post_message(
            DestRef("spaces/S", "/S"),
            message,
            text="hi",
            post_as=PostAs(identity),
            parent=None,
            attachments=(),
        )

    with pytest.raises(ConnectorError) as info:
        asyncio.run(post("ann@x"))
    assert info.value.code == "IMPERSONATION_REQUIRED"


def test_run_chat_pass_uses_valid_mappings_and_is_idempotent() -> None:
    engine = memory_engine()
    source, dest = MemoryChat(), MemoryChat()
    general = source.add_channel("C1", "general", T0)
    first = ChatMessage(
        "C1/1", "C1", "hello", T0, author_id="U1", author_name="Ann", author_email="ann@src"
    )
    source.add_post(first, general)
    source.add_post(
        ChatMessage(
            "C1/2",
            "C1",
            "reply",
            T0.replace(minute=5),
            author_id="U2",
            author_name="Bob",
            author_email="bob@src",
            parent_id="C1/1",
        ),
        general,
    )
    with Session(engine) as session:
        conns = [
            ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=n, type="memory")
            for n in ("src", "dst")
        ]
        session.add_all(conns)
        session.flush()
        job = MigrationJob(
            tenant_id=DEFAULT_TENANT_ID,
            kind=JobKind.CHAT,
            source_conn=conns[0].id,
            dest_conn=conns[1].id,
            options_json={
                "chat": {
                    "fallback_account": "bot@dst",
                    "channels": [{"source": "C1", "dest": "team/19:general"}],
                }
            },
        )
        session.add(job)
        session.flush()
        for source_identity, dest_identity, confirmed, valid in (
            ("ann@src", "ann@dst", True, True),
            ("bob@src", "bob@dst", True, False),  # invalid: falls back
        ):
            session.add(
                UserMapping(
                    tenant_id=DEFAULT_TENANT_ID,
                    job_id=job.id,
                    source_identity=source_identity,
                    source_key=source_identity.lower(),
                    dest_identity=dest_identity,
                    method=MappingMethod.MANUAL,
                    confirmed=confirmed,
                    valid=valid,
                )
            )
        session.commit()
        job_id, ids = job.id, {conns[0].id: source, conns[1].id: dest}
    clients: dict[uuid.UUID, ConnectorClient] = {k: client(v) for k, v in ids.items()}

    async def resolve(session: Session, instance: ConnectorInstance) -> ConnectorClient:
        return clients[instance.id]

    def factory() -> Session:
        return Session(engine, expire_on_commit=False)

    result = asyncio.run(run_chat_pass(job_id, factory, resolve))
    assert (result.written, result.fallback_authors) == (2, 1)
    assert [(p.identity, p.text) for p in dest.posted] == [
        ("ann@dst", "hello"),
        ("bot@dst", "Originally posted by Bob\n\nreply"),
    ]
    assert dest.posted[1].parent == dest.posted[0].ref

    # A later reply finds its thread through the persisted index; nothing is posted twice.
    source.add_post(
        ChatMessage(
            "C1/3",
            "C1",
            "late",
            T0.replace(minute=9),
            author_id="U1",
            author_email="ann@src",
            parent_id="C1/1",
        ),
        general,
    )
    again = asyncio.run(run_chat_pass(job_id, factory, resolve))
    assert (again.written, again.duplicates) == (1, 2)
    assert dest.posted[2].parent == dest.posted[0].ref
    with Session(engine) as session:
        rows = session.scalars(select(ChatMessageIndex.source_id)).all()
        assert sorted(rows) == ["C1/1", "C1/2", "C1/3"]
