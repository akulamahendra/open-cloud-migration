"""MailMigrator: one pass over a mailbox from a source to a destination Mail_Connector.

A pass (the first one or a Delta_Pass, Req 15.6) runs these steps for every item the source
enumerates:

1. Folders and labels: the destination folder is created when the folder filter keeps it
   (Gmail labels go through the :class:`~ocm.mail.labels.LabelStrategy`; Req 15.2, 15.3).
2. Messages: the :class:`~ocm.mail.filters.MailFilter` is applied (Req 15.5); a message
   whose normalized ``Message-ID`` is already in the index is skipped (Req 15.6); others
   are placed (strategy for labels, the same folder path otherwise), streamed from
   ``read`` to ``write`` and recorded in the index. The raw RFC 822 message keeps the
   sender, recipients and ``Date``; the destination connector preserves the received time
   and read state from ``ItemMeta.extra`` (Req 15.4).
3. Calendar events and contacts: deduplicated by ``event:<uid>`` / ``contact:<uid>`` and
   written through the same ``write`` call (Req 15.2).

On the first pass of a mailbox (empty index) the index is seeded from the messages the
destination already holds, so "already present at the destination" includes mail placed
there by other means. A failed item is counted and reported; the pass continues.

Destination folder writes use the regular :meth:`Connector.write` contract with
``ItemType.FOLDER``: an existing folder is returned unchanged (folders merge).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from dataclasses import dataclass, field, replace
from typing import Any, Final

import structlog

from ocm.connectors.client import ConnectorClient
from ocm.connectors.interface import (
    ConnectorError,
    DestRef,
    ItemMeta,
    ItemType,
    Scope,
    WriteOptions,
)

from .dedupe import MessageIdIndex, message_key
from .filters import MailFilter, message_folders
from .labels import LabelStrategy, Placement, folder_for_label, place_message
from .model import EXTRA_CATEGORIES, EXTRA_LABELS, decode_list, encode_list, mail_kind, message_info

__all__ = ["ROOT", "MailMigrator", "MailOptions", "MailPassResult"]

_log = structlog.get_logger(__name__)

ROOT: Final = DestRef(dest_id="", path="/")
"""Parent reference for top-level folders, events and contacts on every Mail_Connector."""

DEFAULT_CHUNK: Final = 1024 * 1024


@dataclass(frozen=True, slots=True)
class MailOptions:
    """``MigrationJob.options_json["mail"]`` (all keys optional)."""

    strategy: LabelStrategy = LabelStrategy.NESTED_PATH
    filter: MailFilter = field(default_factory=MailFilter)
    include_calendar: bool = True
    include_contacts: bool = True
    seed_from_destination: bool = True
    mailbox: str | None = None

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> MailOptions:
        mail = options.get("mail") or {}
        if not isinstance(mail, Mapping):
            raise ValueError("options.mail must be an object")
        mailbox = mail.get("mailbox")
        return cls(
            strategy=LabelStrategy(mail.get("label_strategy", LabelStrategy.NESTED_PATH.value)),
            filter=MailFilter.from_options(mail),
            include_calendar=bool(mail.get("include_calendar", True)),
            include_contacts=bool(mail.get("include_contacts", True)),
            seed_from_destination=bool(mail.get("seed_from_destination", True)),
            mailbox=str(mailbox) if mailbox else None,
        )


@dataclass
class MailPassResult:
    seen: int = 0
    written: int = 0
    duplicates: int = 0
    filtered: int = 0
    failed: int = 0
    folders: int = 0
    seeded: int = 0
    errors: list[tuple[str, str]] = field(default_factory=list)


class MailMigrator:
    def __init__(
        self,
        source: ConnectorClient,
        dest: ConnectorClient,
        options: MailOptions,
        index: MessageIdIndex,
        *,
        commit: Callable[[], None] | None = None,
        chunk_size: int = DEFAULT_CHUNK,
    ) -> None:
        self.source = source
        self.dest = dest
        self.options = options
        self.index = index
        self._commit = commit or (lambda: None)
        self._chunk = chunk_size
        self._folders: dict[tuple[str, ...], DestRef] = {(): ROOT}

    async def run(self, scope: Scope | None = None) -> MailPassResult:
        result = MailPassResult()
        if self.options.seed_from_destination and len(self.index) == 0:
            result.seeded = await self._seed()
        async for meta in self.source.enumerate(scope or Scope()):
            result.seen += 1
            try:
                await self._one(meta, result)
            except ConnectorError as exc:
                result.failed += 1
                result.errors.append((meta.source_id, exc.code))
                _log.warning("mail_item_failed", source_id=meta.source_id, error_code=exc.code)
        self._commit()
        return result

    async def _seed(self) -> int:
        added = 0
        async for meta in self.dest.enumerate(Scope()):
            if meta.type is ItemType.FOLDER:
                continue
            if self.index.add(message_key(meta), meta.source_id):
                added += 1
        self._commit()
        return added

    async def _one(self, meta: ItemMeta, result: MailPassResult) -> None:
        kind = mail_kind(meta)
        if kind == "folder":
            target = self._folder_target(meta)
            if target is not None and self.options.filter.folders_ok((target,)):
                if self._key(target) not in self._folders:
                    result.folders += 1
                await self.ensure_folder(target)
            return
        if kind in ("event", "contact"):
            wanted = (
                self.options.include_calendar if kind == "event" else self.options.include_contacts
            )
            if not wanted:
                result.filtered += 1
                return
            await self._transfer(meta, ROOT, meta, result)
            return
        info = message_info(meta)
        folders = message_folders(info.labels, info.folder)
        if not self.options.filter.matches(info.received_at, folders):
            result.filtered += 1
            return
        placement = (
            Placement(info.folder)
            if info.folder is not None
            else place_message(info.labels, self.options.strategy)
        )
        if message_key(meta) in self.index:
            result.duplicates += 1
            return
        folder_ref = await self.ensure_folder(placement.folder)
        extra = dict(meta.extra)
        categories = (*decode_list(extra.get(EXTRA_CATEGORIES)), *placement.categories)
        if categories:
            extra[EXTRA_CATEGORIES] = encode_list(dict.fromkeys(categories))
        await self._transfer(meta, folder_ref, replace(meta, extra=extra), result)

    async def _transfer(
        self, meta: ItemMeta, parent: DestRef, out: ItemMeta, result: MailPassResult
    ) -> None:
        key = message_key(meta)
        if key in self.index:
            result.duplicates += 1
            return
        written = await self.dest.write(
            parent,
            out,
            lambda: self.source.read(meta, self._chunk),
            WriteOptions(conflict="keep_both", preserve_timestamps=True),
        )
        self.index.add(key, written.ref.dest_id)
        self._commit()
        result.written += 1

    def _folder_target(self, meta: ItemMeta) -> str | None:
        labels = decode_list(meta.extra.get(EXTRA_LABELS))
        if labels:  # a Gmail label: its folder under the strategy
            return folder_for_label(labels[0], self.options.strategy)
        return meta.path if meta.path not in ("", "/") else None

    @staticmethod
    def _key(path: str) -> tuple[str, ...]:
        return tuple(p.strip().casefold() for p in path.split("/") if p.strip())

    async def ensure_folder(self, path: str) -> DestRef:
        """The destination folder at ``path``, creating missing ancestors in order."""
        parts = [p.strip() for p in path.split("/") if p.strip()]
        ref = ROOT
        for depth in range(1, len(parts) + 1):
            key = self._key("/".join(parts[:depth]))
            cached = self._folders.get(key)
            if cached is not None:
                ref = cached
                continue
            sub = "/" + "/".join(parts[:depth])
            folder = ItemMeta(
                source_id=f"folder:{sub}", name=parts[depth - 1], path=sub, type=ItemType.FOLDER
            )
            written = await self.dest.write(ref, folder, _no_content, WriteOptions())
            ref = written.ref
            self._folders[key] = ref
        return ref


async def _nothing() -> AsyncIterator[bytes]:
    return
    yield b""  # pragma: no cover - makes this an async generator


def _no_content() -> AsyncIterator[bytes]:
    return _nothing()
