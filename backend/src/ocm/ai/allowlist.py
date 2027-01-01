"""Metadata_Allowlist: which payload fields the AI_Gateway may forward (Req 18.2-18.5, 18.8).

Field paths name a payload value with dots; list elements share their list's path, so
``source_users.email`` is the ``email`` of every element of ``source_users``. An
allowlisted path forwards its value (for a dict or list, the whole subtree, still
filtered as below).

:func:`filter_payload` is the pure filter the gateway applies. It keeps only allowlisted
paths and always removes a field whose name is in :data:`CONTENT_DENYLIST`, whose value
is bytes, or whose path the payload's model tags ``kind="content"`` (:data:`FieldKind`),
even when the allowlist names it. Strings are cut to ``max_len`` characters.

:class:`AllowlistStore` keeps the versions: every save adds a version greater than all
earlier ones and writes an Audit_Log entry. A Tenant with no saved version uses
:data:`DEFAULT_FIELDS` as version 0.
"""

from __future__ import annotations

import enum
import re
import uuid
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Final

from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.db.ai import MetadataAllowlist

__all__ = [
    "CONTENT_DENYLIST",
    "DEFAULT_FIELDS",
    "DEFAULT_MAX_LEN",
    "MAX_FIELDS",
    "ActiveAllowlist",
    "AllowlistStore",
    "FieldKind",
    "InvalidAllowlistError",
    "content_paths",
    "field_paths",
    "filter_payload",
    "validate_fields",
]


class FieldKind(enum.StrEnum):
    METADATA = "metadata"
    CONTENT = "content"


# Names that always denote Content (file bytes, message bodies, attachments, chat text,
# database rows and documents); refused in the allowlist and removed from every payload.
CONTENT_DENYLIST: Final = frozenset(
    {"body", "bytes", "text", "attachment", "attachments", "row_values", "document", "content"}
)
DEFAULT_MAX_LEN: Final = 1024
MAX_FIELDS: Final = 500
MAX_LEN_LIMIT: Final = 100_000
_PATH: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,63}(?:\.[A-Za-z_][A-Za-z0-9_]{0,63}){0,15}")

# The metadata the built-in AI features send (ocm.ai.features).
DEFAULT_FIELDS: Final[tuple[str, ...]] = (
    "target_engine",
    "columns.name",
    "columns.native_type",
    # propose_user_mappings
    "source_users.id",
    "source_users.email",
    "source_users.display_name",
    "source_users.attributes",
    "dest_users.id",
    "dest_users.email",
    "dest_users.display_name",
    "dest_users.attributes",
    # diagnose_failures
    "groups.group_id",
    "groups.error_code",
    "groups.pattern",
    "groups.count",
    "groups.total_size",
    "groups.sample_paths",
    # optimize_schedule
    "concurrency.min",
    "concurrency.max",
    "rate_limit_events.hour",
    "rate_limit_events.count",
    "quiet_events.hour",
    "quiet_events.count",
    "tz",
    # draft_job_from_text
    "description",
    "connectors.id",
    "connectors.name",
    "connectors.type",
    # propose_plan
    "owners.owner",
    "owners.item_count",
    "owners.total_bytes",
    "owners.types",
    "owners.max_path_depth",
    "owners.max_path_length",
    "target_batch_bytes",
    # ErrorClassifier (self-healing)
    "error.error_code",
    "error.path",
    "error.size",
    "error.mime_type",
    # Chat_Assistant: the Administrator's chat text and the Assistant_Action catalog
    "message",
    "history.role",
    "history.message",
    "actions.name",
    "actions.description",
    "actions.params",
)


class InvalidAllowlistError(ValueError):
    def __init__(self, field: str, message: str) -> None:
        super().__init__(message)
        self.field = field


def validate_fields(fields: Iterable[str], max_len: int = DEFAULT_MAX_LEN) -> list[str]:
    """The sorted, de-duplicated fields; raises for a malformed or Content field (18.4)."""
    result: set[str] = set()
    for value in fields:
        path = value.strip()
        if not _PATH.fullmatch(path):
            raise InvalidAllowlistError(value, f"{value!r} is not a dotted field path")
        denied = [part for part in path.split(".") if part.lower() in CONTENT_DENYLIST]
        if denied:
            raise InvalidAllowlistError(value, f"{value!r} names Content ({denied[0]})")
        result.add(path)
    if len(result) > MAX_FIELDS:
        raise InvalidAllowlistError("fields", f"at most {MAX_FIELDS} fields")
    if not 1 <= max_len <= MAX_LEN_LIMIT:
        raise InvalidAllowlistError("max_len", f"max_len must be 1..{MAX_LEN_LIMIT}")
    return sorted(result)


def content_paths(model: type[BaseModel], prefix: str = "") -> frozenset[str]:
    """Paths of fields tagged ``json_schema_extra={"kind": "content"}`` in ``model``."""
    found: set[str] = set()
    for name, info in model.model_fields.items():
        path = f"{prefix}{name}"
        extra = info.json_schema_extra
        if isinstance(extra, Mapping) and extra.get("kind") == FieldKind.CONTENT.value:
            found.add(path)
        annotation = info.annotation
        for candidate in (annotation, *getattr(annotation, "__args__", ())):
            if isinstance(candidate, type) and issubclass(candidate, BaseModel):
                found |= content_paths(candidate, f"{path}.")
    return frozenset(found)


def _allowed(path: str, allow: frozenset[str]) -> tuple[bool, bool]:
    """``(forward whole value, keep as container of allowed descendants)``."""
    parts = path.split(".")
    whole = any(".".join(parts[:n]) in allow for n in range(1, len(parts) + 1))
    container = any(a.startswith(path + ".") for a in allow)
    return whole, container


def filter_payload(
    payload: Mapping[str, Any] | BaseModel,
    allow: Iterable[str],
    max_len: int = DEFAULT_MAX_LEN,
    *,
    content: Iterable[str] = (),
) -> tuple[dict[str, Any], list[str]]:
    """``(forwarded, removed paths)``: see the module docstring. Pure function."""
    if isinstance(payload, BaseModel):
        tagged = set(content) | content_paths(type(payload))
        data: Mapping[str, Any] = payload.model_dump(mode="json")
    else:
        tagged, data = set(content), payload
    allowed = frozenset(allow)
    removed: set[str] = set()

    def walk(value: Any, path: str, whole: bool) -> tuple[bool, Any]:
        if isinstance(value, bytes | bytearray | memoryview):
            removed.add(path)
            return False, None
        if isinstance(value, Mapping):
            out: dict[str, Any] = {}
            for key, child in value.items():
                name = str(key)
                child_path = f"{path}.{name}" if path else name
                if name.lower() in CONTENT_DENYLIST or child_path in tagged:
                    removed.add(child_path)
                    continue
                child_whole, container = _allowed(child_path, allowed)
                if not (whole or child_whole or container):
                    removed.add(child_path)
                    continue
                keep, filtered = walk(child, child_path, whole or child_whole)
                if keep:
                    out[name] = filtered
            if not (whole or out):
                if not value and path:
                    removed.add(path)  # an empty container outside the allowlist
                return False, out
            return True, out
        if isinstance(value, list | tuple):
            items = [walk(child, path, whole) for child in value]
            kept = [v for keep, v in items if keep]
            if not (whole or kept):
                if not value:
                    removed.add(path)
                return False, kept
            return True, kept
        if not whole:  # a scalar reached only through a container path
            removed.add(path)
            return False, None
        if isinstance(value, str):
            return True, value[:max_len]
        if value is None or isinstance(value, bool | int | float):
            return True, value
        removed.add(path)  # unknown types are not forwarded
        return False, None

    _, forwarded = walk(data, "", False)
    return forwarded, sorted(removed)


def field_paths(value: Any, prefix: str = "") -> set[str]:
    """Leaf field paths of a forwarded payload (list elements share a path)."""
    if isinstance(value, Mapping):
        paths: set[str] = set()
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            sub = field_paths(child, path)
            paths |= sub or {path}
        return paths
    if isinstance(value, list | tuple):
        return set().union(*(field_paths(child, prefix) for child in value)) if value else set()
    return set()


@dataclass(frozen=True, slots=True)
class ActiveAllowlist:
    version: int
    fields: frozenset[str]
    max_len: int


class AllowlistStore:
    """Versioned Metadata_Allowlist rows of a Tenant (Req 18.8)."""

    def __init__(self, session: Session) -> None:
        self._session = session

    def active(self, tenant_id: uuid.UUID) -> ActiveAllowlist:
        row = self._session.scalar(
            select(MetadataAllowlist)
            .where(MetadataAllowlist.tenant_id == tenant_id)
            .order_by(MetadataAllowlist.version.desc())
            .limit(1)
        )
        if row is None:
            return ActiveAllowlist(0, frozenset(DEFAULT_FIELDS), DEFAULT_MAX_LEN)
        return ActiveAllowlist(row.version, frozenset(row.fields_json), row.max_len)

    def save(
        self, tenant_id: uuid.UUID, fields: Iterable[str], max_len: int, *, actor: str
    ) -> ActiveAllowlist:
        """Validate and store a new version (not committed)."""
        clean = validate_fields(fields, max_len)
        previous = self.active(tenant_id)
        latest = self._session.scalar(
            select(func.max(MetadataAllowlist.version)).where(
                MetadataAllowlist.tenant_id == tenant_id
            )
        )
        version = (latest or 0) + 1
        self._session.add(
            MetadataAllowlist(
                tenant_id=tenant_id,
                version=version,
                fields_json=clean,
                max_len=max_len,
                created_by=actor,
            )
        )
        self._session.flush()
        AuditLog(self._session).record(
            "ai.allowlist_updated",
            actor,
            tenant_id=tenant_id,
            version=version,
            previous_version=previous.version,
            added=sorted(set(clean) - previous.fields),
            removed=sorted(previous.fields - set(clean)),
            max_len=max_len,
        )
        return ActiveAllowlist(version, frozenset(clean), max_len)
