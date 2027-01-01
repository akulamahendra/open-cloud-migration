"""Backup retention: keep the newest N backups (Req 27.7, design Property 51).

The selection is a pure function so it can be tested without a filesystem.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol


class Dated(Protocol):
    """Anything with a unique ``id`` and a ``created_at`` timestamp."""

    @property
    def id(self) -> str: ...

    @property
    def created_at(self) -> datetime: ...


@dataclass(frozen=True, slots=True)
class RetentionPlan[T: Dated]:
    kept: tuple[T, ...]  # newest first
    pruned: tuple[T, ...]  # newest first


def plan_retention[T: Dated](backups: Iterable[T], keep: int) -> RetentionPlan[T]:
    """Split ``backups`` into the newest ``keep`` and the rest.

    Backups are ordered by ``created_at``, then ``id`` (backup ids embed the creation
    time, so ties are broken the same way every time). Exactly ``min(keep, total)``
    backups are kept. ``keep`` must not be negative.
    """
    if keep < 0:
        raise ValueError(f"keep must be >= 0, got {keep}")
    ordered = sorted(backups, key=lambda b: (b.created_at, b.id), reverse=True)
    return RetentionPlan(kept=tuple(ordered[:keep]), pruned=tuple(ordered[keep:]))


def select_backups_to_prune[T: Dated](backups: Iterable[T], keep: int) -> list[T]:
    """Return the backups to delete so that only the newest ``keep`` remain."""
    return list(plan_retention(backups, keep).pruned)
