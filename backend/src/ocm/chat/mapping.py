"""ChannelMapper, author resolution with the fallback account, and thread-safe write order.

* :class:`ChannelMapper` (Req 16.3) holds the Administrator-defined channel mapping from
  ``MigrationJob.options_json["chat"]["channels"]``. Only mapped channels are migrated
  (the mapping is the job's channel selection, Req 16.2). Each entry names its source
  channel and either an existing destination (``dest``: ``<team-id>/<channel-id>`` for
  Teams, ``spaces/<id>`` for Google Chat) or a channel to create (``create: true`` with
  ``team`` for Teams, an optional ``name`` and ``private``).
* :class:`AuthorResolver` (Req 16.6) maps a source author to a destination identity
  through the job's confirmed and valid User_Mappings; an author without one posts as the
  configured fallback account, and :func:`fallback_text` prefixes the message with
  ``Originally posted by <name>``.
* :func:`write_order` (Req 16.2) sorts messages by timestamp and makes every reply follow
  its parent, so a thread's parent always exists when a reply is written.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final, Literal

from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.connectors.interface import ItemMeta
from ocm.db.mapping import UserMapping

from .model import EXTRA_AUTHOR_EMAIL, EXTRA_AUTHOR_ID, EXTRA_AUTHOR_NAME, EXTRA_THREAD_PARENT

__all__ = [
    "FALLBACK_PREFIX",
    "AuthorResolver",
    "ChannelMapper",
    "ChannelTarget",
    "PostAs",
    "fallback_text",
    "write_order",
]

FALLBACK_PREFIX: Final = "Originally posted by {name}"


@dataclass(frozen=True, slots=True)
class ChannelTarget:
    """Where one source channel goes."""

    dest_id: str | None = None  # existing destination channel or space
    team_id: str | None = None  # Teams: the team a new channel is created in
    name: str | None = None  # name of a channel to create (default: the source name)
    create: bool = False
    membership: Literal["standard", "private"] = "standard"

    def __post_init__(self) -> None:
        if self.create == (self.dest_id is not None):
            raise ValueError("a channel mapping needs exactly one of dest or create")


class ChannelMapper:
    def __init__(self, mappings: Mapping[str, ChannelTarget]) -> None:
        self._mappings = dict(mappings)

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> ChannelMapper:
        chat = options.get("chat") or {}
        entries = chat.get("channels") if isinstance(chat, Mapping) else None
        if not isinstance(entries, list):
            raise ValueError("options.chat.channels must be a list of channel mappings")
        mappings: dict[str, ChannelTarget] = {}
        for index, entry in enumerate(entries):
            if not isinstance(entry, Mapping) or not isinstance(entry.get("source"), str):
                raise ValueError(f"options.chat.channels[{index}] needs a source channel id")
            source = entry["source"]
            if source in mappings:
                raise ValueError(f"channel {source!r} is mapped twice")
            dest = entry.get("dest")
            mappings[source] = ChannelTarget(
                dest_id=str(dest) if dest else None,
                team_id=str(entry["team"]) if entry.get("team") else None,
                name=str(entry["name"]) if entry.get("name") else None,
                create=bool(entry.get("create", False)),
                membership="private" if entry.get("private") else "standard",
            )
        return cls(mappings)

    def __len__(self) -> int:
        return len(self._mappings)

    def source_ids(self) -> tuple[str, ...]:
        return tuple(self._mappings)

    def target(self, channel: ItemMeta) -> ChannelTarget | None:
        """The channel's target, None when the channel is not selected."""
        target = self._mappings.get(channel.source_id)
        if target is None:
            return None
        if target.create and target.name is None:
            return ChannelTarget(
                team_id=target.team_id,
                name=channel.name,
                create=True,
                membership=target.membership,
            )
        return target


@dataclass(frozen=True, slots=True)
class PostAs:
    """The destination identity a message is posted as."""

    identity: str
    original_author: str | None = None  # set when posting as the fallback account

    @property
    def is_fallback(self) -> bool:
        return self.original_author is not None


class AuthorResolver:
    """Source author -> destination identity, or the fallback account (Req 16.6)."""

    def __init__(self, mappings: Mapping[str, str], fallback: str) -> None:
        if not fallback:
            raise ValueError("a fallback account is required")
        self._mappings = {k.lower(): v for k, v in mappings.items()}
        self.fallback = fallback

    @classmethod
    def from_session(cls, session: Session, job_id: uuid.UUID, fallback: str) -> AuthorResolver:
        rows = session.scalars(
            select(UserMapping).where(
                UserMapping.job_id == job_id,
                UserMapping.confirmed.is_(True),
                UserMapping.valid.is_(True),
            )
        )
        return cls({m.source_key: m.dest_identity for m in rows}, fallback)

    def resolve(self, post: ItemMeta) -> PostAs:
        for key in (post.extra.get(EXTRA_AUTHOR_EMAIL), post.extra.get(EXTRA_AUTHOR_ID)):
            if key and key.lower() in self._mappings:
                return PostAs(self._mappings[key.lower()])
        name = (
            post.extra.get(EXTRA_AUTHOR_NAME)
            or post.extra.get(EXTRA_AUTHOR_EMAIL)
            or post.extra.get(EXTRA_AUTHOR_ID)
            or "unknown user"
        )
        return PostAs(self.fallback, original_author=name)


def fallback_text(text: str, post_as: PostAs) -> str:
    """The text to post: unchanged for a mapped author, prefixed for the fallback account."""
    if post_as.original_author is None:
        return text
    prefix = FALLBACK_PREFIX.format(name=post_as.original_author)
    return f"{prefix}\n\n{text}" if text else prefix


def _when(meta: ItemMeta) -> datetime:
    value = meta.created_at or datetime.min.replace(tzinfo=UTC)
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


def write_order(posts: Iterable[ItemMeta], written: Iterable[str] = ()) -> list[ItemMeta]:
    """Posts by (timestamp, source id), each reply after its thread parent.

    ``written`` lists source ids already at the destination (earlier passes). A reply
    whose parent is neither in ``posts`` nor in ``written`` keeps its timestamp position
    and is written as a new thread.
    """
    ordered: Sequence[ItemMeta] = sorted(posts, key=lambda m: (_when(m), m.source_id))
    present = {m.source_id for m in ordered}
    done: set[str] = set(written)
    waiting: dict[str, list[ItemMeta]] = {}
    out: list[ItemMeta] = []

    def emit(meta: ItemMeta) -> None:
        out.append(meta)
        done.add(meta.source_id)
        for child in waiting.pop(meta.source_id, []):
            emit(child)

    for meta in ordered:
        parent = meta.extra.get(EXTRA_THREAD_PARENT)
        if parent and parent != meta.source_id and parent in present and parent not in done:
            waiting.setdefault(parent, []).append(meta)
            continue
        emit(meta)
    for children in waiting.values():  # cycles only; parents always appear in ordered
        out.extend(children)
    return out
