"""Mail metadata shared by the Mail_Connectors and the MailMigrator (Req 15).

Every Mail_Connector yields three kinds of leaf items besides folders (``ItemType.FOLDER``):

* messages (``ItemType.MESSAGE``): Content is the raw RFC 822 message, which carries the
  sender, recipients, ``Date`` and attachments unchanged;
* calendar events and contacts (``ItemType.FILE`` with ``extra["mail_kind"]`` set to
  ``event`` or ``contact``): Content is the provider-neutral JSON document described by
  :class:`CalendarEvent` and :class:`Contact`, so any source connector can feed any
  destination connector.

Message metadata travels in ``ItemMeta.extra`` under the ``EXTRA_*`` keys below. Lists are
JSON-encoded strings because ``extra`` maps strings to strings. None of these values is
Content: subjects are not recorded, and bodies only ever move through ``read``/``write``.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from email.utils import getaddresses, parsedate_to_datetime
from typing import Any, Final, Literal

from ocm.connectors.interface import ItemMeta, ItemType

__all__ = [
    "CONTACT_MIME",
    "EVENT_MIME",
    "EXTRA_CATEGORIES",
    "EXTRA_CC",
    "EXTRA_FOLDER",
    "EXTRA_FROM",
    "EXTRA_KIND",
    "EXTRA_LABELS",
    "EXTRA_MESSAGE_ID",
    "EXTRA_READ",
    "EXTRA_RECEIVED_AT",
    "EXTRA_SENT_AT",
    "EXTRA_TO",
    "EXTRA_UID",
    "CalendarEvent",
    "Contact",
    "MailKind",
    "MessageInfo",
    "addresses",
    "decode_list",
    "encode_list",
    "mail_kind",
    "message_extra",
    "message_info",
]

EXTRA_KIND: Final = "mail_kind"
EXTRA_MESSAGE_ID: Final = "message_id"
EXTRA_FROM: Final = "from"
EXTRA_TO: Final = "to"
EXTRA_CC: Final = "cc"
EXTRA_SENT_AT: Final = "sent_at"
EXTRA_RECEIVED_AT: Final = "received_at"
EXTRA_READ: Final = "read"
EXTRA_LABELS: Final = "labels"  # Gmail: label names, JSON list
EXTRA_FOLDER: Final = "folder"  # Exchange and IMAP: the folder path, "/Inbox/Sub"
EXTRA_CATEGORIES: Final = "categories"
EXTRA_UID: Final = "uid"  # calendar iCalUID or contact source id

EVENT_MIME: Final = "application/vnd.ocm.calendar-event+json"
CONTACT_MIME: Final = "application/vnd.ocm.contact+json"

MailKind = Literal["message", "event", "contact", "folder"]


def encode_list(values: Iterable[str]) -> str:
    return json.dumps(list(values), ensure_ascii=False)


def decode_list(value: str | None) -> tuple[str, ...]:
    if not value:
        return ()
    try:
        raw = json.loads(value)
    except ValueError:
        return ()
    return tuple(str(v) for v in raw) if isinstance(raw, list) else ()


def addresses(header_values: Iterable[str | None]) -> tuple[str, ...]:
    """Lower-cased addresses from RFC 822 address header values, in order."""
    out: list[str] = []
    for _, addr in getaddresses([v for v in header_values if v]):
        if addr:
            out.append(addr.strip().lower())
    return tuple(out)


def header_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return parsedate_to_datetime(value)
    except (TypeError, ValueError, IndexError):
        return None


def mail_kind(meta: ItemMeta) -> MailKind:
    if meta.type is ItemType.FOLDER:
        return "folder"
    if meta.type is ItemType.MESSAGE:
        return "message"
    kind = meta.extra.get(EXTRA_KIND)
    if kind in ("event", "contact"):
        return kind  # type: ignore[return-value]
    return "message"


@dataclass(frozen=True, slots=True)
class MessageInfo:
    """The preserved properties of one message (Req 15.4)."""

    message_id: str | None
    sender: str | None
    recipients: tuple[str, ...]
    cc: tuple[str, ...]
    sent_at: datetime | None
    received_at: datetime | None
    read: bool
    labels: tuple[str, ...] = ()
    folder: str | None = None
    categories: tuple[str, ...] = ()


def message_extra(info: MessageInfo) -> dict[str, str]:
    extra: dict[str, str] = {EXTRA_KIND: "message", EXTRA_READ: "true" if info.read else "false"}
    if info.message_id:
        extra[EXTRA_MESSAGE_ID] = info.message_id
    if info.sender:
        extra[EXTRA_FROM] = info.sender
    extra[EXTRA_TO] = encode_list(info.recipients)
    extra[EXTRA_CC] = encode_list(info.cc)
    if info.sent_at is not None:
        extra[EXTRA_SENT_AT] = info.sent_at.isoformat()
    if info.received_at is not None:
        extra[EXTRA_RECEIVED_AT] = info.received_at.isoformat()
    if info.labels:
        extra[EXTRA_LABELS] = encode_list(info.labels)
    if info.folder is not None:
        extra[EXTRA_FOLDER] = info.folder
    if info.categories:
        extra[EXTRA_CATEGORIES] = encode_list(info.categories)
    return extra


def _time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(value)
    except ValueError:
        return None


def message_info(meta: ItemMeta) -> MessageInfo:
    extra: Mapping[str, str] = meta.extra
    return MessageInfo(
        message_id=extra.get(EXTRA_MESSAGE_ID) or None,
        sender=extra.get(EXTRA_FROM) or None,
        recipients=decode_list(extra.get(EXTRA_TO)),
        cc=decode_list(extra.get(EXTRA_CC)),
        sent_at=_time(extra.get(EXTRA_SENT_AT)),
        received_at=_time(extra.get(EXTRA_RECEIVED_AT)) or meta.created_at,
        read=extra.get(EXTRA_READ, "true") == "true",
        labels=decode_list(extra.get(EXTRA_LABELS)),
        folder=extra.get(EXTRA_FOLDER),
        categories=decode_list(extra.get(EXTRA_CATEGORIES)),
    )


@dataclass(frozen=True, slots=True)
class CalendarEvent:
    """Provider-neutral calendar event (Content of an ``event`` item)."""

    uid: str
    summary: str = ""
    start: str = ""  # RFC 3339 date-time, or YYYY-MM-DD for all-day events
    end: str = ""
    time_zone: str = "UTC"
    all_day: bool = False
    location: str = ""
    description: str = ""
    organizer: str | None = None
    attendees: tuple[str, ...] = ()

    def to_json(self) -> bytes:
        return json.dumps(
            {
                "kind": "event",
                "uid": self.uid,
                "summary": self.summary,
                "start": self.start,
                "end": self.end,
                "time_zone": self.time_zone,
                "all_day": self.all_day,
                "location": self.location,
                "description": self.description,
                "organizer": self.organizer,
                "attendees": list(self.attendees),
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode()

    @classmethod
    def from_json(cls, data: bytes) -> CalendarEvent:
        raw = _object(data, "event")
        return cls(
            uid=str(raw.get("uid", "")),
            summary=str(raw.get("summary", "")),
            start=str(raw.get("start", "")),
            end=str(raw.get("end", "")),
            time_zone=str(raw.get("time_zone") or "UTC"),
            all_day=bool(raw.get("all_day", False)),
            location=str(raw.get("location", "")),
            description=str(raw.get("description", "")),
            organizer=str(raw["organizer"]) if raw.get("organizer") else None,
            attendees=tuple(str(a) for a in raw.get("attendees") or ()),
        )


@dataclass(frozen=True, slots=True)
class Contact:
    """Provider-neutral contact (Content of a ``contact`` item)."""

    uid: str
    display_name: str = ""
    given_name: str = ""
    family_name: str = ""
    emails: tuple[str, ...] = ()
    phones: tuple[str, ...] = ()
    organization: str = ""
    title: str = ""
    extra: Mapping[str, str] = field(default_factory=dict)

    def to_json(self) -> bytes:
        return json.dumps(
            {
                "kind": "contact",
                "uid": self.uid,
                "display_name": self.display_name,
                "given_name": self.given_name,
                "family_name": self.family_name,
                "emails": list(self.emails),
                "phones": list(self.phones),
                "organization": self.organization,
                "title": self.title,
            },
            ensure_ascii=False,
            sort_keys=True,
        ).encode()

    @classmethod
    def from_json(cls, data: bytes) -> Contact:
        raw = _object(data, "contact")
        return cls(
            uid=str(raw.get("uid", "")),
            display_name=str(raw.get("display_name", "")),
            given_name=str(raw.get("given_name", "")),
            family_name=str(raw.get("family_name", "")),
            emails=tuple(str(e) for e in raw.get("emails") or ()),
            phones=tuple(str(p) for p in raw.get("phones") or ()),
            organization=str(raw.get("organization", "")),
            title=str(raw.get("title", "")),
        )


def _object(data: bytes, kind: str) -> dict[str, Any]:
    try:
        raw = json.loads(data)
    except ValueError:
        raise ValueError(f"{kind} document is not JSON") from None
    if not isinstance(raw, dict) or raw.get("kind") != kind:
        raise ValueError(f"not a {kind} document")
    return raw


def leaf_meta(
    kind: Literal["event", "contact"], source_id: str, name: str, uid: str, **kwargs: Any
) -> ItemMeta:
    """ItemMeta for a calendar event or contact under the ``/Calendar`` or ``/Contacts`` root."""
    root = "/Calendar" if kind == "event" else "/Contacts"
    return ItemMeta(
        source_id=source_id,
        name=name,
        path=f"{root}/{name}",
        type=ItemType.FILE,
        mime_type=EVENT_MIME if kind == "event" else CONTACT_MIME,
        extra={EXTRA_KIND: kind, EXTRA_UID: uid},
        **kwargs,
    )


def joined(values: Sequence[str]) -> str:
    return ", ".join(values)


__all__ += ["header_time", "joined", "leaf_meta"]
