"""Message-ID dedupe index for mailbox Delta_Passes (Req 15.6).

:func:`message_key` turns a message's ``Message-ID`` header into the index key: surrounding
whitespace, comments-free angle brackets and case are normalized, so ``<A@B.example>`` and
``a@b.example`` are the same message. A message without a ``Message-ID`` falls back to a
key derived from its source id (``source:<id>``), which still keeps re-runs from the same
source idempotent. Calendar events and contacts use ``event:<uid>`` and ``contact:<uid>``.

Two :class:`MessageIdIndex` implementations: :class:`InMemoryMessageIdIndex` for tests and
:class:`SqlMessageIdIndex` over ``mail_message_index`` rows of one job and mailbox.
"""

from __future__ import annotations

import uuid
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.connectors.interface import ItemMeta
from ocm.db.messaging import KEY_LENGTH, MailMessageIndex

from .model import EXTRA_MESSAGE_ID, EXTRA_UID, mail_kind

__all__ = [
    "InMemoryMessageIdIndex",
    "MessageIdIndex",
    "SqlMessageIdIndex",
    "message_key",
    "normalize_message_id",
]


def normalize_message_id(raw: str | None) -> str | None:
    """``Message-ID`` without angle brackets, folding whitespace or case; None when blank."""
    if raw is None:
        return None
    value = "".join(raw.split())
    if value.startswith("<") and ">" in value:
        value = value[1 : value.index(">")]
    value = value.strip("<>").casefold()
    return value or None


def message_key(meta: ItemMeta) -> str:
    """The dedupe key of a message, event or contact (see the module docstring)."""
    kind = mail_kind(meta)
    if kind in ("event", "contact"):
        key = f"{kind}:{meta.extra.get(EXTRA_UID) or meta.source_id}"
    else:
        normalized = normalize_message_id(meta.extra.get(EXTRA_MESSAGE_ID))
        key = normalized if normalized is not None else f"source:{meta.source_id}"
    return key[:KEY_LENGTH]


class MessageIdIndex(Protocol):
    """Keys of the messages already present at the destination of one mailbox."""

    def __contains__(self, key: str) -> bool: ...

    def add(self, key: str, dest_id: str | None) -> bool:
        """Record ``key``; False when it was already present."""
        ...

    def __len__(self) -> int: ...


class InMemoryMessageIdIndex:
    def __init__(self) -> None:
        self.entries: dict[str, str | None] = {}

    def __contains__(self, key: str) -> bool:
        return key in self.entries

    def add(self, key: str, dest_id: str | None) -> bool:
        if key in self.entries:
            return False
        self.entries[key] = dest_id
        return True

    def __len__(self) -> int:
        return len(self.entries)


class SqlMessageIdIndex:
    """``mail_message_index`` rows of one job and mailbox, cached in memory per pass.

    Rows are added to the session and flushed; the caller commits (the MailMigrator
    commits after each message so a crash loses at most the message in flight).
    """

    def __init__(
        self, session: Session, *, tenant_id: uuid.UUID, job_id: uuid.UUID, mailbox: str
    ) -> None:
        self._session = session
        self._tenant_id = tenant_id
        self._job_id = job_id
        self._mailbox = mailbox
        rows = session.scalars(
            select(MailMessageIndex.message_key).where(
                MailMessageIndex.job_id == job_id, MailMessageIndex.mailbox == mailbox
            )
        )
        self._keys: set[str] = set(rows)

    def __contains__(self, key: str) -> bool:
        return key in self._keys

    def add(self, key: str, dest_id: str | None) -> bool:
        if key in self._keys:
            return False
        self._session.add(
            MailMessageIndex(
                tenant_id=self._tenant_id,
                job_id=self._job_id,
                mailbox=self._mailbox,
                message_key=key,
                dest_id=dest_id[:KEY_LENGTH] if dest_id else None,
            )
        )
        self._session.flush()
        self._keys.add(key)
        return True

    def __len__(self) -> int:
        return len(self._keys)
