"""ChatMigrator: copy the mapped channels of a chat job from a source to a destination.

For every channel the :class:`~ocm.chat.mapping.ChannelMapper` selects (Req 16.2, 16.3):

1. the destination connector opens the target in import mode
   (:meth:`ChatWriter.open_channel`): Teams creates the channel with
   ``channelCreationMode=migration`` or puts an existing one into
   ``migrationMode=inProgress``; Google Chat creates an ``importMode`` space;
2. messages are written in :func:`~ocm.chat.mapping.write_order` (timestamp order, each
   reply after its parent), replies with the destination reference of their parent;
3. each message's attachments are uploaded first (Teams: to the channel's SharePoint
   folder, Req 16.7) and referenced from the message;
4. the author comes from the job's User_Mappings; an author without a valid mapping posts
   as the fallback account with an ``Originally posted by <name>`` prefix (Req 16.6);
5. with ``complete_import`` (default), the channel leaves import mode at the end.

Source and destination references of written messages are kept in a
:class:`ChatMessageIndex`, so a re-run skips messages already written and replies in a
later pass still land in their thread. A failed message is counted and the pass goes on;
its replies then start new threads.
"""

from __future__ import annotations

import uuid
from collections import defaultdict
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Protocol, runtime_checkable

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.connectors.client import ConnectorClient
from ocm.connectors.interface import ConnectorError, DestRef, ItemMeta, ItemType, Scope
from ocm.db.messaging import ChatMessageIndex as ChatMessageRow

from .mapping import (
    AuthorResolver,
    ChannelMapper,
    ChannelTarget,
    PostAs,
    fallback_text,
    write_order,
)
from .model import EXTRA_THREAD_PARENT, AttachmentRef, ChatMessage

__all__ = [
    "ChatMessageIndex",
    "ChatMigrator",
    "ChatOptions",
    "ChatPassResult",
    "ChatWriter",
    "InMemoryChatIndex",
    "SqlChatIndex",
]

_log = structlog.get_logger(__name__)
MAX_MESSAGE_BYTES: Final = 1024 * 1024


@runtime_checkable
class ChatWriter(Protocol):
    """Destination operations of a Chat connector in import mode."""

    async def open_channel(self, target: ChannelTarget, source: ItemMeta) -> DestRef: ...

    async def upload_attachment(
        self, channel: DestRef, meta: ItemMeta, data: AsyncIterator[bytes]
    ) -> AttachmentRef: ...

    async def post_message(
        self,
        channel: DestRef,
        message: ChatMessage,
        *,
        text: str,
        post_as: PostAs,
        parent: DestRef | None,
        attachments: Sequence[AttachmentRef],
    ) -> DestRef: ...

    async def complete_import(self, channel: DestRef) -> None: ...


class ChatMessageIndex(Protocol):
    def get(self, source_id: str) -> DestRef | None: ...

    def put(self, source_id: str, ref: DestRef) -> None: ...

    def keys(self) -> set[str]: ...


class InMemoryChatIndex:
    def __init__(self) -> None:
        self.refs: dict[str, DestRef] = {}

    def get(self, source_id: str) -> DestRef | None:
        return self.refs.get(source_id)

    def put(self, source_id: str, ref: DestRef) -> None:
        self.refs.setdefault(source_id, ref)

    def keys(self) -> set[str]:
        return set(self.refs)


class SqlChatIndex:
    """``chat_message_index`` rows of one job; the caller commits."""

    def __init__(self, session: Session, *, tenant_id: uuid.UUID, job_id: uuid.UUID) -> None:
        self._session = session
        self._tenant_id = tenant_id
        self._job_id = job_id
        rows = session.scalars(select(ChatMessageRow).where(ChatMessageRow.job_id == job_id))
        self._refs = {r.source_id: DestRef(r.dest_id, r.dest_path) for r in rows}

    def get(self, source_id: str) -> DestRef | None:
        return self._refs.get(source_id)

    def put(self, source_id: str, ref: DestRef) -> None:
        if source_id in self._refs:
            return
        self._session.add(
            ChatMessageRow(
                tenant_id=self._tenant_id,
                job_id=self._job_id,
                source_id=source_id,
                dest_id=ref.dest_id,
                dest_path=ref.path,
            )
        )
        self._session.flush()
        self._refs[source_id] = ref

    def keys(self) -> set[str]:
        return set(self._refs)


@dataclass(frozen=True, slots=True)
class ChatOptions:
    """``MigrationJob.options_json["chat"]``: ``channels``, ``fallback_account``, ..."""

    mapper: ChannelMapper
    fallback_account: str
    complete_import: bool = True
    include_attachments: bool = True

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> ChatOptions:
        chat = options.get("chat") or {}
        if not isinstance(chat, Mapping):
            raise ValueError("options.chat must be an object")
        fallback = chat.get("fallback_account")
        if not isinstance(fallback, str) or not fallback:
            raise ValueError("options.chat.fallback_account is required")
        return cls(
            mapper=ChannelMapper.from_options(options),
            fallback_account=fallback,
            complete_import=bool(chat.get("complete_import", True)),
            include_attachments=bool(chat.get("include_attachments", True)),
        )


@dataclass
class ChatPassResult:
    channels: int = 0
    written: int = 0
    duplicates: int = 0
    fallback_authors: int = 0
    attachments: int = 0
    failed: int = 0
    skipped_channels: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)
    destinations: dict[str, DestRef] = field(default_factory=dict)


async def _read_all(stream: AsyncIterator[bytes]) -> bytes:
    parts: list[bytes] = []
    size = 0
    async for chunk in stream:
        size += len(chunk)
        if size > MAX_MESSAGE_BYTES:
            raise ConnectorError("chat message document too large", code="FILE_TOO_LARGE")
        parts.append(chunk)
    return b"".join(parts)


class ChatMigrator:
    def __init__(
        self,
        source: ConnectorClient,
        dest: ConnectorClient,
        options: ChatOptions,
        authors: AuthorResolver,
        index: ChatMessageIndex,
        *,
        commit: Callable[[], None] | None = None,
        chunk_size: int = 1024 * 1024,
    ) -> None:
        if not isinstance(dest.connector, ChatWriter):
            raise TypeError(f"{type(dest.connector).__name__} cannot write chat messages")
        self.source = source
        self.dest = dest
        self.writer: ChatWriter = dest.connector
        self.options = options
        self.authors = authors
        self.index = index
        self._commit = commit or (lambda: None)
        self._chunk = chunk_size

    async def run(self) -> ChatPassResult:
        result = ChatPassResult()
        channels: list[ItemMeta] = []
        posts: dict[str, list[ItemMeta]] = defaultdict(list)
        files: dict[str, list[ItemMeta]] = defaultdict(list)
        scope = Scope(root_ids=self.options.mapper.source_ids())
        async for meta in self.source.enumerate(scope):
            if meta.type is ItemType.CHANNEL:
                channels.append(meta)
            elif meta.type is ItemType.POST and meta.parent_id is not None:
                posts[meta.parent_id].append(meta)
            elif meta.type is ItemType.FILE and meta.parent_id is not None:
                files[meta.parent_id].append(meta)
        for channel in sorted(channels, key=lambda c: (c.name, c.source_id)):
            target = self.options.mapper.target(channel)
            if target is None:
                result.skipped_channels += 1
                continue
            await self._channel(channel, target, posts[channel.source_id], files, result)
        self._commit()
        return result

    async def _channel(
        self,
        channel: ItemMeta,
        target: ChannelTarget,
        posts: list[ItemMeta],
        files: Mapping[str, list[ItemMeta]],
        result: ChatPassResult,
    ) -> None:
        ref = await self.dest.call(
            "open_channel", lambda: self.writer.open_channel(target, channel)
        )
        result.channels += 1
        result.destinations[channel.source_id] = ref
        for post in write_order(posts, self.index.keys()):
            if self.index.get(post.source_id) is not None:
                result.duplicates += 1
                continue
            try:
                await self._post(ref, post, files.get(post.source_id, []), result)
            except ConnectorError as exc:
                result.failed += 1
                result.errors.append((post.source_id, exc.code))
                _log.warning("chat_message_failed", source_id=post.source_id, error_code=exc.code)
        if self.options.complete_import:
            await self.dest.call("complete_import", lambda: self.writer.complete_import(ref))

    async def _post(
        self, channel: DestRef, post: ItemMeta, files: list[ItemMeta], result: ChatPassResult
    ) -> None:
        body = await _read_all(self.source.read(post, self._chunk))
        message = ChatMessage.from_json(body)
        post_as = self.authors.resolve(post)
        attachments: list[AttachmentRef] = []
        if self.options.include_attachments:
            for file in files:
                attachments.append(await self._upload(channel, file))
                result.attachments += 1
        parent_id = post.extra.get(EXTRA_THREAD_PARENT)
        parent = self.index.get(parent_id) if parent_id else None
        text = fallback_text(message.text, post_as)
        posted = await self.dest.call(
            "post_message",
            lambda: self.writer.post_message(
                channel,
                message,
                text=text,
                post_as=post_as,
                parent=parent,
                attachments=attachments,
            ),
        )
        self.index.put(post.source_id, posted)
        self._commit()
        result.written += 1
        if post_as.is_fallback:
            result.fallback_authors += 1

    async def _upload(self, channel: DestRef, file: ItemMeta) -> AttachmentRef:
        return await self.dest.call(
            "upload_attachment",
            lambda: self.writer.upload_attachment(
                channel, file, self.source.read(file, self._chunk)
            ),
        )
