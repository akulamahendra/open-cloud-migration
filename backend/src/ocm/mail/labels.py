"""LabelStrategy: Gmail labels to destination folders (Req 15.3).

Gmail files a message under any number of labels; Exchange and IMAP keep each message in
exactly one folder. A strategy turns each label into one folder path, deterministically,
and turns a message's label set into one :class:`Placement` (a folder plus categories)
that does not depend on the order the labels are listed in:

``first_label_as_folder``
    Every user label becomes a top-level folder whose name is the label with ``/``
    replaced by `` - `` (``Work/Clients`` -> ``/Work - Clients``). A message goes to the
    folder of its first user label in sorted order; its other user labels become
    categories.
``nested_path``
    A label's ``/`` separators become folder nesting (``Work/Clients`` ->
    ``/Work/Clients``). Placement as above.
``category_plus_inbox``
    User labels never become folders. A message goes to the folder of its system label
    (Inbox, Sent Items, ...; ``Archive`` when it has none) and every user label becomes a
    category.

System labels map to the well-known folders below under every strategy; in the first two
strategies a message with no user label goes to its system folder. ``UNREAD``,
``STARRED``, ``IMPORTANT`` and ``CATEGORY_*`` are state, not folders: read state is carried
separately (Req 15.4) and the rest are dropped.
"""

from __future__ import annotations

import enum
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Final

__all__ = [
    "ARCHIVE_FOLDER",
    "INBOX_FOLDER",
    "SYSTEM_FOLDERS",
    "LabelStrategy",
    "Placement",
    "folder_for_label",
    "is_state_label",
    "place_message",
]

INBOX_FOLDER: Final = "/Inbox"
ARCHIVE_FOLDER: Final = "/Archive"

SYSTEM_FOLDERS: Final[Mapping[str, str]] = {
    "INBOX": INBOX_FOLDER,
    "SENT": "/Sent Items",
    "DRAFT": "/Drafts",
    "SPAM": "/Junk Email",
    "TRASH": "/Deleted Items",
}
# When a message carries several system labels, the first in this order wins.
_SYSTEM_PRIORITY: Final = ("TRASH", "SPAM", "DRAFT", "SENT", "INBOX")
_STATE_LABELS: Final = frozenset({"UNREAD", "STARRED", "IMPORTANT", "CHAT"})


class LabelStrategy(enum.StrEnum):
    FIRST_LABEL_AS_FOLDER = "first_label_as_folder"
    NESTED_PATH = "nested_path"
    CATEGORY_PLUS_INBOX = "category_plus_inbox"


@dataclass(frozen=True, slots=True)
class Placement:
    """Where one message lands: a folder path and the categories (other labels) it keeps."""

    folder: str
    categories: tuple[str, ...] = ()


def is_state_label(label: str) -> bool:
    return label in _STATE_LABELS or label.startswith("CATEGORY_")


def _clean(label: str) -> list[str]:
    return [part.strip() for part in label.split("/") if part.strip()]


def folder_for_label(label: str, strategy: LabelStrategy) -> str | None:
    """The folder path one label maps to, or None for a state label or a blank name.

    Under ``category_plus_inbox`` a user label maps to no folder (it becomes a category).
    """
    if label in SYSTEM_FOLDERS:
        return SYSTEM_FOLDERS[label]
    if is_state_label(label):
        return None
    parts = _clean(label)
    if not parts:
        return None
    if strategy is LabelStrategy.NESTED_PATH:
        return "/" + "/".join(parts)
    if strategy is LabelStrategy.FIRST_LABEL_AS_FOLDER:
        return "/" + " - ".join(parts)
    return None


def _system_folder(labels: set[str]) -> str:
    for label in _SYSTEM_PRIORITY:
        if label in labels:
            return SYSTEM_FOLDERS[label]
    return ARCHIVE_FOLDER


def _user_labels(labels: Iterable[str]) -> list[str]:
    """Distinct user labels, normalized (trimmed segments) and sorted."""
    out: set[str] = set()
    for label in labels:
        if label in SYSTEM_FOLDERS or is_state_label(label):
            continue
        parts = _clean(label)
        if parts:
            out.add("/".join(parts))
    return sorted(out)


def place_message(labels: Iterable[str], strategy: LabelStrategy) -> Placement:
    """The folder and categories for a message with ``labels`` (order-independent)."""
    label_set = set(labels)
    user = _user_labels(label_set)
    if strategy is LabelStrategy.CATEGORY_PLUS_INBOX or not user:
        categories = tuple(user) if strategy is LabelStrategy.CATEGORY_PLUS_INBOX else ()
        return Placement(_system_folder(label_set), categories)
    primary = folder_for_label(user[0], strategy) or _system_folder(label_set)
    return Placement(primary, tuple(user[1:]))
