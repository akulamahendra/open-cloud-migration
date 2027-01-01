"""MetadataColumnMapper: source metadata to SharePoint library columns (Req 3.4).

The job option ``options_json.metadata`` turns this on and configures it::

    "metadata": {
        "enabled": true,
        "identity": true,        # copy source columns to the same internal name
        "unmapped": "drop",      # or "sidecar": what happens to columns that are not written
        "map": {
            "Department": "Dept",                                   # rename
            "Budget": {"column": "Budget", "type": "number"},       # with a type
            "meta:owner": {"column": "SourceOwner", "type": "text"},
            "extra:rev": "SourceRevision",
            "Scratch": null                                         # never copy
        }
    }

Source keys are SharePoint column internal names (from ``sp_field:<InternalName>`` in
``ItemMeta.extra``), ``meta:<attribute>`` for an ItemMeta attribute (``owner``, ``name``,
``source_id``, ``source_path``, ``mime_type``, ``created_at``, ``modified_at``), or
``extra:<key>`` for any other ``ItemMeta.extra`` value. ``meta:`` and ``extra:`` keys are
copied only when listed in ``map``. A SharePoint column is copied when ``map`` lists it, or
with ``identity`` (the default) under its own internal name; otherwise it is *unmapped*.

Types (``type``): ``auto`` (default: JSON values such as numbers, booleans and lists are
sent decoded, text as is), ``text``, ``number``, ``boolean``, ``datetime`` (ISO 8601, sent
in UTC) and ``multichoice`` (a JSON list, or text split on ``;``). A value that cannot be
converted, or a target that is a SharePoint system column, is *incompatible* and not sent.

:meth:`MetadataColumnMapper.map` is pure. The engine writes :attr:`ColumnPlan.fields` with
``write_fields`` after the file write, and :mod:`ocm.engine.feature_fallback` records the
unmapped and incompatible columns as fallbacks.
"""

from __future__ import annotations

import json
import math
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Final

from ocm.connectors.interface import ItemMeta
from ocm.connectors.sharepoint import is_user_field, list_item_fields

META_PREFIX: Final = "meta:"
EXTRA_PREFIX: Final = "extra:"
_META_ATTRIBUTES: Final = {
    "owner": "owner",
    "name": "name",
    "source_id": "source_id",
    "source_path": "path",
    "mime_type": "mime_type",
    "created_at": "created_at",
    "modified_at": "modified_at",
}
_TRUE: Final = frozenset({"true", "yes", "1"})
_FALSE: Final = frozenset({"false", "no", "0"})

__all__ = [
    "ColumnPlan",
    "ColumnRule",
    "ColumnType",
    "IncompatibleValueError",
    "MetadataColumnMapper",
    "MetadataOptions",
    "UnmappedPolicy",
    "convert_value",
    "sidecar_document",
    "source_values",
]


class ColumnType(StrEnum):
    AUTO = "auto"
    TEXT = "text"
    NUMBER = "number"
    BOOLEAN = "boolean"
    DATETIME = "datetime"
    MULTICHOICE = "multichoice"


class UnmappedPolicy(StrEnum):
    DROP = "drop"
    SIDECAR = "sidecar"


@dataclass(frozen=True, slots=True)
class ColumnRule:
    column: str | None  # None: never copy this source key
    type: ColumnType = ColumnType.AUTO


@dataclass(frozen=True, slots=True)
class MetadataOptions:
    """Parsed ``options_json.metadata``."""

    enabled: bool = False
    identity: bool = True
    unmapped: UnmappedPolicy = UnmappedPolicy.DROP
    rules: Mapping[str, ColumnRule] = field(default_factory=dict)

    @classmethod
    def from_json(cls, raw: object) -> MetadataOptions:
        if raw is None:
            return cls()
        if not isinstance(raw, Mapping):
            raise ValueError("options_json.metadata must be an object")
        unknown = set(raw) - {"enabled", "identity", "unmapped", "map"}
        if unknown:
            raise ValueError(f"unknown metadata keys: {sorted(unknown)}")
        enabled, identity = raw.get("enabled", False), raw.get("identity", True)
        if not isinstance(enabled, bool) or not isinstance(identity, bool):
            raise ValueError("metadata.enabled and metadata.identity must be booleans")
        try:
            unmapped = UnmappedPolicy(raw.get("unmapped", UnmappedPolicy.DROP))
        except ValueError:
            raise ValueError("metadata.unmapped must be 'drop' or 'sidecar'") from None
        raw_map = raw.get("map") or {}
        if not isinstance(raw_map, Mapping):
            raise ValueError("metadata.map must be an object")
        rules = {str(key): _rule(str(key), value) for key, value in raw_map.items()}
        return cls(enabled=enabled, identity=identity, unmapped=unmapped, rules=rules)


def _rule(key: str, value: object) -> ColumnRule:
    if not key:
        raise ValueError("metadata.map keys must not be empty")
    if key.startswith(META_PREFIX) and key[len(META_PREFIX) :] not in _META_ATTRIBUTES:
        raise ValueError(f"metadata.map: unknown attribute {key!r}")
    if value is None:
        return ColumnRule(None)
    column: object
    type_name: object
    if isinstance(value, str):
        column, type_name = value, ColumnType.AUTO.value
    elif isinstance(value, Mapping):
        if set(value) - {"column", "type"}:
            raise ValueError(f"metadata.map[{key!r}] allows only 'column' and 'type'")
        column, type_name = value.get("column"), value.get("type", ColumnType.AUTO.value)
    else:
        raise ValueError(f"metadata.map[{key!r}] must be a column name, an object, or null")
    if not isinstance(column, str) or not column:
        raise ValueError(f"metadata.map[{key!r}].column must be a non-empty string")
    try:
        return ColumnRule(column, ColumnType(str(type_name)))
    except ValueError:
        raise ValueError(f"metadata.map[{key!r}].type must be one of {list(ColumnType)}") from None


@dataclass(frozen=True, slots=True)
class ColumnPlan:
    """What to do with one item's source metadata."""

    fields: Mapping[str, object]  # destination internal name -> value, for write_fields
    unmapped: Mapping[str, str]  # source key -> encoded value; no column configured
    incompatible: Mapping[str, str]  # source key -> reason; the value was not sent
    values: Mapping[str, str]  # every source value considered, encoded as in ItemMeta.extra

    @property
    def leftover(self) -> dict[str, str]:
        """Source values that are not written to a column (sidecar content)."""
        return {k: self.values[k] for k in (*self.unmapped, *self.incompatible)}


def _decode(encoded: str) -> object:
    try:
        return json.loads(encoded)
    except ValueError:
        return encoded


def _parse_datetime(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


class IncompatibleValueError(ValueError):
    pass


def convert_value(encoded: str, column_type: ColumnType) -> object:
    """Convert an encoded source value to the JSON value for ``column_type``.

    Raises :class:`IncompatibleValueError` when the value cannot be represented.
    """
    decoded = _decode(encoded)
    if column_type is ColumnType.AUTO:
        return decoded if not isinstance(decoded, str) and decoded is not None else encoded
    if column_type is ColumnType.TEXT:
        if isinstance(decoded, list):
            return "; ".join(str(v) for v in decoded)
        return encoded
    if column_type is ColumnType.NUMBER:
        if isinstance(decoded, bool) or not isinstance(decoded, int | float | str):
            raise IncompatibleValueError("not a number")
        try:
            number = float(decoded) if isinstance(decoded, str) else decoded
        except ValueError:
            raise IncompatibleValueError("not a number") from None
        if isinstance(number, float) and not math.isfinite(number):
            raise IncompatibleValueError("not a finite number")
        return int(number) if isinstance(number, float) and number.is_integer() else number
    if column_type is ColumnType.BOOLEAN:
        if isinstance(decoded, bool):
            return decoded
        text = encoded.strip().lower()
        if text in _TRUE or text in _FALSE:
            return text in _TRUE
        raise IncompatibleValueError("not a boolean")
    if column_type is ColumnType.DATETIME:
        parsed = _parse_datetime(decoded)
        if parsed is None:
            raise IncompatibleValueError("not an ISO 8601 date-time")
        return parsed.astimezone(UTC).isoformat().replace("+00:00", "Z")
    # MULTICHOICE
    if isinstance(decoded, list):
        if not all(isinstance(v, str) for v in decoded):
            raise IncompatibleValueError("choices must be text")
        return list(decoded)
    if isinstance(decoded, dict) or decoded is None:
        raise IncompatibleValueError("not a list of choices")
    return [part.strip() for part in encoded.split(";") if part.strip()]


def _meta_value(meta: ItemMeta, attribute: str) -> str | None:
    value = getattr(meta, _META_ATTRIBUTES[attribute])
    if isinstance(value, datetime):
        return value.isoformat()
    return value if isinstance(value, str) else None


def source_values(meta: ItemMeta, options: MetadataOptions) -> dict[str, str]:
    """Encoded source values keyed as in ``metadata.map``.

    All SharePoint columns of the item, plus the ``meta:`` and ``extra:`` keys listed in
    ``map`` that have a value.
    """
    values = dict(list_item_fields(meta))
    for key in options.rules:
        if key.startswith(META_PREFIX):
            value = _meta_value(meta, key[len(META_PREFIX) :])
        elif key.startswith(EXTRA_PREFIX):
            value = meta.extra.get(key[len(EXTRA_PREFIX) :])
        else:
            continue
        if value is not None:
            values[key] = value
    return values


class MetadataColumnMapper:
    """Maps one item's source metadata to destination columns by internal name."""

    def __init__(self, options: MetadataOptions) -> None:
        self.options = options

    def _rule_for(self, key: str) -> ColumnRule | None:
        rule = self.options.rules.get(key)
        if rule is not None:
            return rule
        if self.options.identity and not key.startswith((META_PREFIX, EXTRA_PREFIX)):
            return ColumnRule(key)
        return None

    def map(self, meta: ItemMeta) -> ColumnPlan:
        values = source_values(meta, self.options)
        fields: dict[str, object] = {}
        unmapped: dict[str, str] = {}
        incompatible: dict[str, str] = {}
        considered: dict[str, str] = {}
        for key in sorted(values):
            rule = self._rule_for(key)
            if rule is not None and rule.column is None:
                continue  # excluded by the job: not copied, not a fallback
            considered[key] = values[key]
            if rule is None or rule.column is None:
                unmapped[key] = values[key]
                continue
            if not is_user_field(rule.column):
                incompatible[key] = "read_only_column"
                continue
            if rule.column in fields:
                incompatible[key] = "duplicate_column"
                continue
            try:
                fields[rule.column] = convert_value(values[key], rule.type)
            except IncompatibleValueError as exc:
                incompatible[key] = f"type:{rule.type.value}:{exc}"
        return ColumnPlan(fields, unmapped, incompatible, considered)


def sidecar_document(meta: ItemMeta, fields: Mapping[str, str]) -> bytes:
    """The sidecar file body: canonical JSON with the item's source id, path and fields."""
    body: dict[str, Any] = {
        "source_id": meta.source_id,
        "source_path": meta.path,
        "fields": dict(sorted(fields.items())),
    }
    return json.dumps(body, sort_keys=True, ensure_ascii=False, indent=2).encode()
