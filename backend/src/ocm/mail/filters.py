"""Per-job mail filters: received-date range and folder include/exclude (Req 15.5).

A :class:`MailFilter` is a predicate over a message's received time and its folders. For
Gmail the "folders" are the message's labels (system labels by their folder names, so
``Inbox`` matches the ``INBOX`` label); for Exchange and IMAP it is the one folder path.

Folder patterns are folder paths compared case-insensitively, segment by segment, with
leading and trailing ``/`` ignored. A pattern matches its folder and every subfolder:
``Projects`` matches ``/Projects`` and ``/Projects/2024`` but not ``/Projects-old``.

* ``received_after`` is inclusive and ``received_before`` exclusive. A message with no
  known received time is selected only when no date bound is set.
* With ``include_folders`` set, a message is selected when any of its folders matches an
  include pattern. ``exclude_folders`` wins: any folder matching an exclude pattern drops
  the message.

Filters are read from ``MigrationJob.options_json["mail"]`` by :meth:`MailFilter.from_options`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from .labels import SYSTEM_FOLDERS, is_state_label

__all__ = ["MailFilter", "folder_matches", "message_folders", "normalize_folder"]


def normalize_folder(path: str) -> tuple[str, ...]:
    return tuple(part.strip().casefold() for part in path.split("/") if part.strip())


def folder_matches(folder: str, pattern: str) -> bool:
    """True when ``folder`` is ``pattern`` or lies under it."""
    want = normalize_folder(pattern)
    got = normalize_folder(folder)
    return bool(want) and got[: len(want)] == want


def message_folders(labels: Iterable[str], folder: str | None) -> tuple[str, ...]:
    """The folders a filter sees for a message: its folder, else its (non-state) labels."""
    if folder is not None:
        return (folder,)
    out: list[str] = []
    for label in labels:
        if label in SYSTEM_FOLDERS:
            out.append(SYSTEM_FOLDERS[label])
        elif not is_state_label(label):
            out.append("/" + label.strip("/"))
    return tuple(out)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo is not None else value.replace(tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class MailFilter:
    received_after: datetime | None = None
    received_before: datetime | None = None
    include_folders: tuple[str, ...] = ()
    exclude_folders: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if (
            self.received_after is not None
            and self.received_before is not None
            and _aware(self.received_after) >= _aware(self.received_before)
        ):
            raise ValueError("received_after must be earlier than received_before")

    def date_ok(self, received_at: datetime | None) -> bool:
        if self.received_after is None and self.received_before is None:
            return True
        if received_at is None:
            return False
        when = _aware(received_at)
        if self.received_after is not None and when < _aware(self.received_after):
            return False
        return not (self.received_before is not None and when >= _aware(self.received_before))

    def folders_ok(self, folders: Iterable[str]) -> bool:
        folders = tuple(folders)
        if any(folder_matches(f, p) for f in folders for p in self.exclude_folders):
            return False
        if not self.include_folders:
            return True
        return any(folder_matches(f, p) for f in folders for p in self.include_folders)

    def matches(self, received_at: datetime | None, folders: Iterable[str]) -> bool:
        return self.date_ok(received_at) and self.folders_ok(folders)

    @classmethod
    def from_options(cls, options: Mapping[str, Any]) -> MailFilter:
        """Build from ``{"received_after", "received_before", "include_folders", ...}``."""

        def when(key: str) -> datetime | None:
            value = options.get(key)
            if value in (None, ""):
                return None
            if not isinstance(value, str):
                raise ValueError(f"{key} must be an ISO 8601 string")
            return _aware(datetime.fromisoformat(value.replace("Z", "+00:00")))

        def folders(key: str) -> tuple[str, ...]:
            value = options.get(key) or []
            if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
                raise ValueError(f"{key} must be a list of folder paths")
            return tuple(value)

        return cls(
            received_after=when("received_after"),
            received_before=when("received_before"),
            include_folders=folders("include_folders"),
            exclude_folders=folders("exclude_folders"),
        )
