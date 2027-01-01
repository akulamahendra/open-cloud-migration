"""Store an :class:`ItemMeta` on a Migration_Item row and rebuild it for transfer.

Enumeration writes the ItemMeta fields that have their own column (``source_id``,
``source_path``, ``type``, ``size``, ``source_hash``, ``owner_source_user``,
``source_parent_id``) and puts the rest into ``source_meta_json``. ``transfer_item`` calls
:func:`meta_from_item` to get the ItemMeta back for ``read``/``write``. Metadata only, never
Content.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from ocm.connectors.interface import ItemMeta, ItemType
from ocm.db.models import MigrationItem


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


def _parse(value: object) -> datetime | None:
    return datetime.fromisoformat(value) if isinstance(value, str) and value else None


def meta_to_json(meta: ItemMeta) -> dict[str, Any]:
    """The ItemMeta fields that have no column of their own, as JSON-safe values."""
    return {
        "name": meta.name,
        "mime_type": meta.mime_type,
        "hash_algorithm": meta.hash_algorithm,
        "created_at": _iso(meta.created_at),
        "modified_at": _iso(meta.modified_at),
        "version_count": meta.version_count,
        "extra": dict(meta.extra),
    }


def meta_from_item(item: MigrationItem) -> ItemMeta:
    """Rebuild the source ItemMeta recorded for ``item`` at enumeration."""
    data = item.source_meta_json or {}
    name = data.get("name")
    if not isinstance(name, str):
        name = item.source_path.rstrip("/").rpartition("/")[2]
    extra = data.get("extra") or {}
    return ItemMeta(
        source_id=item.source_id,
        name=name,
        path=item.source_path,
        type=ItemType(item.type),
        parent_id=item.source_parent_id,
        size=item.size or 0,
        mime_type=data.get("mime_type"),
        hash=item.source_hash,
        hash_algorithm=data.get("hash_algorithm"),
        created_at=_parse(data.get("created_at")),
        modified_at=_parse(data.get("modified_at")),
        version_count=int(data.get("version_count") or 1),
        owner=item.owner_source_user,
        extra={str(k): str(v) for k, v in extra.items()},
    )
