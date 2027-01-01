"""Remediation_Allowlist: error classes the Migration_Engine may fix unattended (Req 23.2-23.7).

An entry maps one error class to one remediation action and lists the action's effects.
:func:`validate_entries` (the RemediationAllowlistValidator) rejects an entry whose action is
unknown, whose declared effects omit the action's own effects, or whose effects include
``delete`` or ``permission_change``: the allowlist never holds an action that deletes source
or destination items or changes permissions (23.4).

:class:`RemediationAllowlistStore` keeps the versions: every save adds a version greater than
all earlier ones and writes an Audit_Log entry (23.7). A Tenant with no saved version uses
:data:`DEFAULT_ENTRIES` as version 0 (23.2).
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.db.automation import RemediationAllowlist

__all__ = [
    "ACTION_EFFECTS",
    "DEFAULT_ENTRIES",
    "FORBIDDEN_EFFECTS",
    "KNOWN_EFFECTS",
    "ActiveRemediationAllowlist",
    "AllowlistEntry",
    "InvalidRemediationAllowlistError",
    "RemediationAllowlistStore",
    "validate_entries",
]

KNOWN_EFFECTS: Final = frozenset(
    {"rename", "requeue", "delay", "refresh_credential", "delete", "permission_change"}
)
FORBIDDEN_EFFECTS: Final = frozenset({"delete", "permission_change"})
# Built-in remediation actions and the effects they have.
ACTION_EFFECTS: Final[Mapping[str, frozenset[str]]] = {
    "rename_invalid_chars": frozenset({"rename", "requeue"}),
    "shorten_path": frozenset({"rename", "requeue"}),
    "requeue_with_backoff": frozenset({"delay", "requeue"}),
    "refresh_token": frozenset({"refresh_credential", "requeue"}),
    "retry_transient": frozenset({"requeue"}),
}
MAX_ENTRIES: Final = 100
_CLASS: Final = re.compile(r"^[a-z][a-z0-9_]{0,63}$")


@dataclass(frozen=True, slots=True)
class AllowlistEntry:
    error_class: str
    action: str
    effects: tuple[str, ...]

    def as_dict(self) -> dict[str, Any]:
        return {
            "error_class": self.error_class,
            "action": self.action,
            "effects": list(self.effects),
        }


DEFAULT_ENTRIES: Final[tuple[AllowlistEntry, ...]] = (
    AllowlistEntry("invalid_chars", "rename_invalid_chars", ("rename", "requeue")),
    AllowlistEntry("path_too_long", "shorten_path", ("rename", "requeue")),
    AllowlistEntry("throttled", "requeue_with_backoff", ("delay", "requeue")),
    AllowlistEntry("token_expired", "refresh_token", ("refresh_credential", "requeue")),
    AllowlistEntry("transient_network", "retry_transient", ("requeue",)),
)


class InvalidRemediationAllowlistError(ValueError):
    def __init__(self, index: int | None, message: str) -> None:
        super().__init__(message)
        self.index = index


def validate_entries(raw: Iterable[Mapping[str, Any] | AllowlistEntry]) -> list[AllowlistEntry]:
    """The entries sorted by error class; raises for an invalid or unsafe entry."""
    entries: dict[str, AllowlistEntry] = {}
    for n, value in enumerate(raw):
        if isinstance(value, AllowlistEntry):
            value = value.as_dict()
        error_class = str(value.get("error_class", "")).strip()
        action = str(value.get("action", "")).strip()
        effects_raw = value.get("effects")
        if not _CLASS.match(error_class):
            raise InvalidRemediationAllowlistError(n, f"{error_class!r} is not an error class")
        if error_class in entries:
            raise InvalidRemediationAllowlistError(n, f"{error_class} is listed twice")
        if action not in ACTION_EFFECTS:
            raise InvalidRemediationAllowlistError(n, f"{action!r} is not a remediation action")
        if effects_raw is None:
            effects = set(ACTION_EFFECTS[action])
        elif isinstance(effects_raw, list | tuple) and all(isinstance(e, str) for e in effects_raw):
            effects = set(effects_raw)
        else:
            raise InvalidRemediationAllowlistError(n, "effects must be a list of names")
        unknown = effects - KNOWN_EFFECTS
        if unknown:
            raise InvalidRemediationAllowlistError(n, f"unknown effects {sorted(unknown)}")
        forbidden = (effects | ACTION_EFFECTS[action]) & FORBIDDEN_EFFECTS
        if forbidden:
            raise InvalidRemediationAllowlistError(
                n, f"{action} has effects {sorted(forbidden)}, which are never allowlisted"
            )
        if not ACTION_EFFECTS[action] <= effects:
            missing = sorted(ACTION_EFFECTS[action] - effects)
            raise InvalidRemediationAllowlistError(n, f"{action} also has effects {missing}")
        entries[error_class] = AllowlistEntry(error_class, action, tuple(sorted(effects)))
    if len(entries) > MAX_ENTRIES:
        raise InvalidRemediationAllowlistError(None, f"at most {MAX_ENTRIES} entries")
    return [entries[k] for k in sorted(entries)]


@dataclass(frozen=True, slots=True)
class ActiveRemediationAllowlist:
    version: int
    entries: tuple[AllowlistEntry, ...]

    def lookup(self, error_class: str) -> AllowlistEntry | None:
        return next((e for e in self.entries if e.error_class == error_class), None)


class RemediationAllowlistStore:
    def __init__(self, session: Session) -> None:
        self._session = session

    def active(self, tenant_id: uuid.UUID) -> ActiveRemediationAllowlist:
        row = self._session.scalar(
            select(RemediationAllowlist)
            .where(RemediationAllowlist.tenant_id == tenant_id)
            .order_by(RemediationAllowlist.version.desc())
            .limit(1)
        )
        if row is None:
            return ActiveRemediationAllowlist(0, DEFAULT_ENTRIES)
        return ActiveRemediationAllowlist(
            row.version,
            tuple(
                AllowlistEntry(e["error_class"], e["action"], tuple(e.get("effects", ())))
                for e in row.entries_json
            ),
        )

    def save(
        self,
        tenant_id: uuid.UUID,
        entries: Iterable[Mapping[str, Any] | AllowlistEntry],
        *,
        actor: str,
    ) -> ActiveRemediationAllowlist:
        """Validate and store a new version (not committed)."""
        clean = validate_entries(entries)
        previous = self.active(tenant_id)
        latest = self._session.scalar(
            select(func.max(RemediationAllowlist.version)).where(
                RemediationAllowlist.tenant_id == tenant_id
            )
        )
        version = (latest or 0) + 1
        self._session.add(
            RemediationAllowlist(
                tenant_id=tenant_id,
                version=version,
                entries_json=[e.as_dict() for e in clean],
                created_by=actor,
            )
        )
        self._session.flush()
        before = {e.error_class: e.action for e in previous.entries}
        after = {e.error_class: e.action for e in clean}
        AuditLog(self._session).record(
            "self_healing.allowlist_updated",
            actor,
            tenant_id=tenant_id,
            version=version,
            previous_version=previous.version,
            added=sorted(set(after) - set(before)),
            removed=sorted(set(before) - set(after)),
            changed=sorted(k for k in set(after) & set(before) if after[k] != before[k]),
        )
        return ActiveRemediationAllowlist(version, tuple(clean))
