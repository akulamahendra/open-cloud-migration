"""In-memory mailbox and chat workspace connectors for the Phase 7 and 8 tests.

:class:`MemoryMailbox` behaves like a Mail_Connector on both sides: it enumerates folders
(or Gmail-style labels), messages, events and contacts, and its ``write`` follows the
contract the real Mail_Connectors implement (folders merge by path, messages land in the
parent folder with the preserved properties from ``ItemMeta.extra``).

:class:`MemoryChat` is a Chat connector source and a :class:`~ocm.chat.migrator.ChatWriter`
destination that records every import-mode call.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import ClassVar

from ocm.chat.mapping import ChannelTarget, PostAs
from ocm.chat.model import AttachmentRef, ChatMessage, attachment_meta, channel_meta, post_meta
from ocm.connectors.client import ConnectorClient, ConnectorRef
from ocm.connectors.interface import (
    AuthContext,
    Connector,
    ConnectorKind,
    DestRef,
    ItemMeta,
    ItemType,
    Permission,
    PermissionResult,
    ProviderLimits,
    Scope,
    TokenSet,
    WriteOptions,
    WriteResult,
)
from ocm.db import DEFAULT_TENANT_ID
from ocm.mail.model import (
    EXTRA_KIND,
    EXTRA_LABELS,
    MessageInfo,
    encode_list,
    leaf_meta,
    message_extra,
)

__all__ = ["MemoryChat", "MemoryMailbox", "StoredMessage", "client"]


async def _no_sleep(_: float) -> None:
    return None


def client(connector: Connector) -> ConnectorClient:
    return ConnectorClient(
        connector, TokenSet("t"), ConnectorRef(DEFAULT_TENANT_ID, uuid.uuid4()), sleep=_no_sleep
    )


async def _collect(data: AsyncIterator[bytes]) -> bytes:
    return b"".join([chunk async for chunk in data])


@dataclass
class StoredMessage:
    meta: ItemMeta
    raw: bytes
    folder: str


class _Base(Connector):
    def limits(self) -> ProviderLimits:
        return ProviderLimits(max_path_length=4096)

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        return TokenSet("t")

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        return tokens

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        return []

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        return []

    async def delete(self, ref: DestRef) -> None:
        return None


class MemoryMailbox(_Base):
    kind: ClassVar[ConnectorKind] = "mail"

    def __init__(self) -> None:
        self.folders: dict[str, str] = {}  # casefolded path -> folder path as created
        self.labels: list[str] = []  # Gmail-style user labels (source side)
        self.messages: list[StoredMessage] = []
        self.documents: dict[str, tuple[ItemMeta, bytes]] = {}
        self.writes = 0

    # ----- source helpers -----

    def add_label(self, name: str) -> None:
        self.labels.append(name)

    def add_folder(self, path: str) -> None:
        self.folders.setdefault(path.casefold(), path)

    def add_message(
        self, info: MessageInfo, raw: bytes, *, received: datetime | None = None
    ) -> ItemMeta:
        index = len(self.messages)
        meta = ItemMeta(
            source_id=f"m{index}",
            name=f"m{index}.eml",
            path=f"/m{index}.eml",
            type=ItemType.MESSAGE,
            size=len(raw),
            created_at=received or info.received_at,
            extra=message_extra(info),
        )
        self.messages.append(StoredMessage(meta, raw, info.folder or ""))
        return meta

    def add_document(self, kind: str, uid: str, body: bytes) -> None:
        meta = leaf_meta(kind, f"{kind}:{uid}", f"{uid}.json", uid)  # type: ignore[arg-type]
        self.documents[meta.source_id] = (meta, body)

    # ----- Connector -----

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        for label in self.labels:
            yield ItemMeta(
                source_id=f"label:{label}",
                name=label.rsplit("/", 1)[-1],
                path="/" + label,
                type=ItemType.FOLDER,
                extra={EXTRA_KIND: "folder", EXTRA_LABELS: encode_list([label])},
            )
        for path in list(self.folders.values()):
            yield ItemMeta(
                source_id=f"folder:{path}",
                name=path.rsplit("/", 1)[-1],
                path=path,
                type=ItemType.FOLDER,
                extra={EXTRA_KIND: "folder"},
            )
        for stored in list(self.messages):
            yield stored.meta
        for meta, _ in list(self.documents.values()):
            yield meta

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        if item.source_id in self.documents:
            data = self.documents[item.source_id][1]
        else:
            data = next(m.raw for m in self.messages if m.meta.source_id == item.source_id)
        for start in range(0, len(data), chunk_size):
            yield data[start : start + chunk_size]

    async def write(
        self, parent: DestRef, meta: ItemMeta, data: AsyncIterator[bytes], opts: WriteOptions
    ) -> WriteResult:
        body = await _collect(data)
        self.writes += 1
        if meta.type is ItemType.FOLDER:
            path = parent.path.rstrip("/") + "/" + meta.name
            existed = path.casefold() in self.folders
            self.folders.setdefault(path.casefold(), path)
            return WriteResult(DestRef(path, path), "skipped" if existed else "created")
        if meta.extra.get(EXTRA_KIND) in ("event", "contact"):
            dest = f"{meta.extra[EXTRA_KIND]}-{len(self.documents)}"
            self.documents[dest] = (meta, body)
            return WriteResult(DestRef(dest, "/" + dest), "created")
        stored = StoredMessage(meta, body, parent.path)
        self.messages.append(stored)
        dest_id = f"d{len(self.messages)}"
        return WriteResult(DestRef(dest_id, f"{parent.path}/{dest_id}"), "created", size=len(body))


@dataclass
class Posted:
    channel: DestRef
    message: ChatMessage
    text: str
    identity: str
    fallback: bool
    parent: DestRef | None
    attachments: tuple[AttachmentRef, ...]
    ref: DestRef


@dataclass
class MemoryChat(_Base):
    kind: ClassVar[ConnectorKind] = "chat"
    channels: list[ItemMeta] = field(default_factory=list)
    posts: list[tuple[ItemMeta, bytes]] = field(default_factory=list)
    files: dict[str, bytes] = field(default_factory=dict)
    file_metas: list[ItemMeta] = field(default_factory=list)
    opened: list[tuple[ChannelTarget, str]] = field(default_factory=list)
    posted: list[Posted] = field(default_factory=list)
    uploads: list[tuple[DestRef, str, bytes]] = field(default_factory=list)
    completed: list[DestRef] = field(default_factory=list)

    def __hash__(self) -> int:
        return id(self)

    def add_channel(
        self, source_id: str, name: str, created_at: datetime | None = None
    ) -> ItemMeta:
        meta = channel_meta(source_id, name, "public", created_at=created_at)
        self.channels.append(meta)
        return meta

    def add_post(self, message: ChatMessage, channel: ItemMeta) -> ItemMeta:
        meta = post_meta(message, channel.path)
        self.posts.append((meta, message.to_json()))
        return meta

    def add_file(self, post: ItemMeta, name: str, data: bytes) -> ItemMeta:
        meta = attachment_meta(f"{post.source_id}/file/{name}", name, post, size=len(data))
        self.files[meta.source_id] = data
        self.file_metas.append(meta)
        return meta

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        roots = set(scope.root_ids)
        for channel in self.channels:
            if roots and channel.source_id not in roots:
                continue
            yield channel
        # Source order is deliberately reversed: the migrator must restore timestamp order.
        for meta, _ in reversed(self.posts):
            if not roots or meta.parent_id in roots:
                yield meta
        for meta in self.file_metas:
            yield meta

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        if item.type is ItemType.FILE:
            yield self.files[item.source_id]
            return
        yield next(body for meta, body in self.posts if meta.source_id == item.source_id)

    async def write(
        self, parent: DestRef, meta: ItemMeta, data: AsyncIterator[bytes], opts: WriteOptions
    ) -> WriteResult:
        raise NotImplementedError

    # ----- ChatWriter -----

    async def open_channel(self, target: ChannelTarget, source: ItemMeta) -> DestRef:
        self.opened.append((target, source.source_id))
        dest = target.dest_id or f"new:{target.team_id}:{target.name}"
        return DestRef(dest, "/" + (target.name or source.name))

    async def upload_attachment(
        self, channel: DestRef, meta: ItemMeta, data: AsyncIterator[bytes]
    ) -> AttachmentRef:
        body = await _collect(data)
        self.uploads.append((channel, meta.name, body))
        return AttachmentRef(dest_id=f"{channel.dest_id}/files/{meta.name}", name=meta.name)

    async def post_message(
        self,
        channel: DestRef,
        message: ChatMessage,
        *,
        text: str,
        post_as: PostAs,
        parent: DestRef | None,
        attachments: Sequence[AttachmentRef],
    ) -> DestRef:
        ref = DestRef(f"{channel.dest_id}/msg{len(self.posted)}", channel.path)
        self.posted.append(
            Posted(
                channel,
                message,
                text,
                post_as.identity,
                post_as.is_fallback,
                parent,
                tuple(attachments),
                ref,
            )
        )
        return ref

    async def complete_import(self, channel: DestRef) -> None:
        self.completed.append(channel)
