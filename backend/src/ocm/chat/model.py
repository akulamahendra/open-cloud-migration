"""Chat items shared by the Chat connectors and the ChatMigrator (Req 16).

Every Chat connector enumerates:

* channels, spaces and direct-message conversations as ``ItemType.CHANNEL`` items, with
  ``extra["channel_type"]`` one of ``public``, ``private``, ``dm`` and ``group_dm``;
* messages as ``ItemType.POST`` items whose ``parent_id`` is the channel id; a reply also
  carries ``extra["thread_parent"]``, the source id of the message that started the thread;
* file attachments as ``ItemType.FILE`` items whose ``parent_id`` is the message id.

A message's Content is the provider-neutral JSON document :class:`ChatMessage` (it holds
the message text, which is Content and never leaves the read/write path). Author fields in
``extra`` are identities (ids, names, email addresses), which the mapping step uses.
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Literal

from ocm.connectors.interface import ItemMeta, ItemType

__all__ = [
    "CHAT_MESSAGE_MIME",
    "EXTRA_AUTHOR_EMAIL",
    "EXTRA_AUTHOR_ID",
    "EXTRA_AUTHOR_NAME",
    "EXTRA_CHANNEL_TYPE",
    "EXTRA_MESSAGE_ID",
    "EXTRA_THREAD_PARENT",
    "AttachmentRef",
    "ChannelType",
    "ChatMessage",
    "Reaction",
    "attachment_meta",
    "channel_meta",
    "post_meta",
]

CHAT_MESSAGE_MIME: Final = "application/vnd.ocm.chat-message+json"
EXTRA_CHANNEL_TYPE: Final = "channel_type"
EXTRA_AUTHOR_ID: Final = "author_id"
EXTRA_AUTHOR_NAME: Final = "author_name"
EXTRA_AUTHOR_EMAIL: Final = "author_email"
EXTRA_THREAD_PARENT: Final = "thread_parent"
EXTRA_MESSAGE_ID: Final = "message_id"  # on attachments: the message they belong to

ChannelType = Literal["public", "private", "dm", "group_dm"]


@dataclass(frozen=True, slots=True)
class Reaction:
    name: str  # emoji short name or the emoji itself
    users: tuple[str, ...] = ()  # source user ids or emails


@dataclass(frozen=True, slots=True)
class AttachmentRef:
    """A file uploaded to the destination, referenced from the message that carries it."""

    dest_id: str
    name: str
    url: str | None = None
    content_type: str | None = None
    upload_token: str | None = None  # Google Chat attachmentUploadToken


@dataclass(frozen=True, slots=True)
class ChatMessage:
    source_id: str
    channel_id: str
    text: str
    created_at: datetime
    author_id: str | None = None
    author_name: str | None = None
    author_email: str | None = None
    parent_id: str | None = None  # source id of the thread's first message
    reactions: tuple[Reaction, ...] = ()
    attachment_ids: tuple[str, ...] = ()
    html: bool = False
    extra: dict[str, str] = field(default_factory=dict)

    def to_json(self) -> bytes:
        return json.dumps(
            {
                "kind": "chat_message",
                "source_id": self.source_id,
                "channel_id": self.channel_id,
                "text": self.text,
                "html": self.html,
                "created_at": _utc(self.created_at).isoformat(),
                "author_id": self.author_id,
                "author_name": self.author_name,
                "author_email": self.author_email,
                "parent_id": self.parent_id,
                "reactions": [{"name": r.name, "users": list(r.users)} for r in self.reactions],
                "attachment_ids": list(self.attachment_ids),
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode()

    @classmethod
    def from_json(cls, data: bytes) -> ChatMessage:
        try:
            raw: Any = json.loads(data)
        except ValueError:
            raise ValueError("chat message is not JSON") from None
        if not isinstance(raw, dict) or raw.get("kind") != "chat_message":
            raise ValueError("not a chat message document")
        return cls(
            source_id=str(raw["source_id"]),
            channel_id=str(raw["channel_id"]),
            text=str(raw.get("text", "")),
            html=bool(raw.get("html", False)),
            created_at=datetime.fromisoformat(str(raw["created_at"])),
            author_id=_opt(raw.get("author_id")),
            author_name=_opt(raw.get("author_name")),
            author_email=_opt(raw.get("author_email")),
            parent_id=_opt(raw.get("parent_id")),
            reactions=tuple(
                Reaction(str(r["name"]), tuple(str(u) for u in r.get("users") or ()))
                for r in raw.get("reactions") or ()
            ),
            attachment_ids=tuple(str(a) for a in raw.get("attachment_ids") or ()),
        )


def _opt(value: object) -> str | None:
    return str(value) if value not in (None, "") else None


def _utc(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def channel_meta(
    source_id: str, name: str, channel_type: ChannelType, *, created_at: datetime | None = None
) -> ItemMeta:
    return ItemMeta(
        source_id=source_id,
        name=name,
        path="/" + name,
        type=ItemType.CHANNEL,
        created_at=created_at,
        extra={EXTRA_CHANNEL_TYPE: channel_type},
    )


def post_meta(message: ChatMessage, channel_path: str) -> ItemMeta:
    extra: dict[str, str] = {}
    if message.author_id:
        extra[EXTRA_AUTHOR_ID] = message.author_id
    if message.author_name:
        extra[EXTRA_AUTHOR_NAME] = message.author_name
    if message.author_email:
        extra[EXTRA_AUTHOR_EMAIL] = message.author_email
    if message.parent_id and message.parent_id != message.source_id:
        extra[EXTRA_THREAD_PARENT] = message.parent_id
    return ItemMeta(
        source_id=message.source_id,
        name=message.source_id.rsplit("/", 1)[-1],
        path=f"{channel_path.rstrip('/')}/{message.source_id.rsplit('/', 1)[-1]}",
        type=ItemType.POST,
        parent_id=message.channel_id,
        mime_type=CHAT_MESSAGE_MIME,
        created_at=_utc(message.created_at),
        modified_at=_utc(message.created_at),
        owner=message.author_email,
        extra=extra,
    )


def attachment_meta(
    source_id: str,
    name: str,
    message: ItemMeta,
    *,
    size: int = 0,
    mime_type: str | None = None,
    extra: Iterable[tuple[str, str]] = (),
) -> ItemMeta:
    return ItemMeta(
        source_id=source_id,
        name=name,
        path=f"{message.path}/{name}",
        type=ItemType.FILE,
        parent_id=message.source_id,
        size=size,
        mime_type=mime_type,
        created_at=message.created_at,
        owner=message.owner,
        extra={EXTRA_MESSAGE_ID: message.source_id, **dict(extra)},
    )
