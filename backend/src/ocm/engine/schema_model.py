"""Neutral SchemaModel for Database_Connectors and the database Assessment_Report (Req 29.2-29.4).

:func:`introspect` reads tables, columns, types, indexes, constraints, views and sequences
through the SQLAlchemy inspector. It reads metadata only, never rows (except ``COUNT(*)``
when asked), so the model is safe to send to the AI schema mapper through the AI_Gateway.

:func:`assess_schema` checks a table selection against what :func:`ocm.engine.relational.snapshot`
can copy to the destination and lists every object without a destination equivalent with
its proposed fallback (29.4), and every destination object with a matching name, which needs
an approved ``database_overwrite`` PlannedAction before anything is written (29.7).
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

import sqlalchemy as sa
from sqlalchemy.sql.schema import ColumnCollectionConstraint

from ocm.engine.relational import (
    PORTABLE_CONSTRAINTS,
    TypeMapper,
    UnmappableTypeError,
    dialect_specific,
)

__all__ = [
    "ColumnModel",
    "ConstraintModel",
    "IndexModel",
    "SchemaModel",
    "TableModel",
    "assess_schema",
    "introspect",
]


@dataclass(frozen=True)
class ColumnModel:
    name: str
    native_type: str
    nullable: bool
    primary_key: bool
    has_default: bool = False
    generated: bool = False


@dataclass(frozen=True)
class IndexModel:
    name: str | None
    columns: list[str]
    unique: bool
    portable: bool = True


@dataclass(frozen=True)
class ConstraintModel:
    kind: str  # primary_key | foreign_key | unique | check | other
    name: str | None
    columns: list[str]
    references: list[str] = field(default_factory=list)


@dataclass(frozen=True)
class TableModel:
    name: str
    columns: list[ColumnModel]
    indexes: list[IndexModel]
    constraints: list[ConstraintModel]
    rows: int | None = None


@dataclass(frozen=True)
class SchemaModel:
    engine: str
    tables: list[TableModel]
    views: list[str]
    sequences: list[str]

    def to_json(self) -> dict[str, Any]:
        return asdict(self)


def _native(kind: sa.types.TypeEngine[Any], dialect: sa.Dialect) -> str:
    try:
        return str(kind.compile(dialect=dialect))
    except Exception:  # reflection may give types the dialect cannot render
        return type(kind).__name__.upper()


def _constraint(c: sa.Constraint) -> ConstraintModel:
    columns = list(c.columns.keys()) if isinstance(c, ColumnCollectionConstraint) else []
    if isinstance(c, sa.PrimaryKeyConstraint):
        return ConstraintModel("primary_key", c.name, columns)  # type: ignore[arg-type]
    if isinstance(c, sa.ForeignKeyConstraint):
        refs = [e.target_fullname for e in c.elements]
        return ConstraintModel("foreign_key", c.name, columns, refs)  # type: ignore[arg-type]
    if isinstance(c, sa.UniqueConstraint):
        return ConstraintModel("unique", c.name, columns)  # type: ignore[arg-type]
    if isinstance(c, sa.CheckConstraint):
        return ConstraintModel("check", c.name, columns)  # type: ignore[arg-type]
    return ConstraintModel("other", c.name, columns)  # type: ignore[arg-type]


def _optional_names(call: Any) -> list[str]:
    try:
        return sorted(call())
    except NotImplementedError:
        return []


def reflect_table(conn: sa.Connection, name: str) -> sa.Table:
    return sa.Table(name, sa.MetaData(), autoload_with=conn, resolve_fks=False)


def table_model(conn: sa.Connection, table: sa.Table, *, count_rows: bool) -> TableModel:
    rows = conn.scalar(sa.select(sa.func.count()).select_from(table)) if count_rows else None
    return TableModel(
        name=table.name,
        columns=[
            ColumnModel(
                name=c.name,
                native_type=_native(c.type, conn.dialect),
                nullable=bool(c.nullable),
                primary_key=c.primary_key,
                has_default=c.server_default is not None,
                generated=c.computed is not None or c.identity is not None,
            )
            for c in table.columns
        ],
        indexes=[
            IndexModel(
                name=i.name,
                columns=list(i.columns.keys()),
                unique=bool(i.unique),
                portable=all(isinstance(e, sa.Column) for e in i.expressions)
                and not dialect_specific(i),
            )
            for i in sorted(table.indexes, key=lambda i: i.name or "")
        ],
        constraints=sorted(
            (_constraint(c) for c in table.constraints),
            key=lambda c: (c.kind, c.name or "", c.columns),
        ),
        rows=rows,
    )


def introspect(
    conn: sa.Connection, names: list[str] | None = None, *, count_rows: bool = False
) -> SchemaModel:
    """The SchemaModel of ``names`` (all tables when ``None``), plus all views and sequences."""
    inspector = sa.inspect(conn)
    available = sorted(inspector.get_table_names())
    selected = available if names is None else [n for n in names if n in available]
    return SchemaModel(
        engine=conn.dialect.name,
        tables=[table_model(conn, reflect_table(conn, n), count_rows=count_rows) for n in selected],
        views=_optional_names(inspector.get_view_names),
        sequences=_optional_names(inspector.get_sequence_names),
    )


def _entry(path: str, feature: str, fallback: str, reason: str) -> dict[str, Any]:
    return {"path": path, "feature": feature, "fallback": fallback, "reason": reason}


def _is_sequence_default(col: sa.Column[Any]) -> bool:
    default = col.server_default
    text = str(getattr(default, "arg", "")) if default is not None else ""
    return "nextval(" in text.lower()


def assess_schema(
    source: sa.Connection,
    dest: sa.Connection,
    names: list[str],
    *,
    overwrite: frozenset[str] = frozenset(),
    allow_fallbacks: bool = False,
) -> dict[str, Any]:
    """The database Assessment_Report. Reads metadata and row counts only."""
    inspector = sa.inspect(source)
    available = set(inspector.get_table_names())
    existing = set(sa.inspect(dest).get_table_names())
    unsupported: list[dict[str, Any]] = []
    risks: list[dict[str, Any]] = []
    tables: list[TableModel] = []
    for name in names:
        if name not in available:
            risks.append({"kind": "unknown_source_table", "path": name})
            continue
        table = reflect_table(source, name)
        tables.append(table_model(source, table, count_rows=True))
        if not table.primary_key:
            unsupported.append(_entry(name, "no_primary_key", "none", "blocks_snapshot"))
        for c in table.constraints:
            if isinstance(c, sa.CheckConstraint):
                unsupported.append(
                    _entry(
                        f"{name}.{c.name or 'check'}",
                        "check_constraint",
                        "recreate the check after cutover",
                        "not_copied",
                    )
                )
            elif not isinstance(c, PORTABLE_CONSTRAINTS):
                label = type(c).__name__
                unsupported.append(
                    _entry(f"{name}.{c.name or label}", label, "none", "blocks_snapshot")
                )
            if isinstance(c, sa.ForeignKeyConstraint):
                for ref in (e.target_fullname.rsplit(".", 1)[0] for e in c.elements):
                    if ref not in names:
                        unsupported.append(
                            _entry(
                                f"{name}.{c.name or 'foreign_key'}",
                                "foreign_key_outside_scope",
                                f"add {ref} to the selection",
                                "blocks_snapshot",
                            )
                        )
        for col in table.columns:
            path = f"{name}.{col.name}"
            if col.computed is not None:
                unsupported.append(
                    _entry(path, "generated_column", "copied as stored values", "not_copied")
                )
            elif col.identity is not None or _is_sequence_default(col):
                unsupported.append(
                    _entry(
                        path,
                        "identity",
                        "values copied; set the identity or sequence after cutover",
                        "not_copied",
                    )
                )
            elif col.server_default is not None:
                unsupported.append(
                    _entry(
                        path, "server_default", "values copied without the default", "not_copied"
                    )
                )
            try:
                plan = TypeMapper.resolve(col.type, allow_fallbacks=True)
            except UnmappableTypeError:
                native = _native(col.type, source.dialect)
                unsupported.append(_entry(path, f"type:{native}", "none", "no_portable_type"))
                continue
            if plan.fallback is not None:
                native = _native(col.type, source.dialect)
                unsupported.append(
                    _entry(
                        path,
                        f"type:{native}",
                        plan.fallback,
                        "fallback_accepted" if allow_fallbacks else "fallback_requires_opt_in",
                    )
                )
        for idx in table.indexes:
            if any(not isinstance(e, sa.Column) for e in idx.expressions) or dialect_specific(idx):
                unsupported.append(
                    _entry(f"{name}.{idx.name}", "non_portable_index", "none", "blocks_snapshot")
                )
        if name in existing:
            risks.append(
                {
                    "kind": "destination_object_exists",
                    "path": name,
                    "planned_action": "database_overwrite",
                    "approved": name in overwrite,
                }
            )
    views = _optional_names(inspector.get_view_names)
    sequences = _optional_names(inspector.get_sequence_names)
    unsupported += [
        _entry(v, "view", "recreate the view after cutover", "not_copied") for v in views
    ]
    unsupported += [
        _entry(s, "sequence", "set the next value after cutover", "not_copied") for s in sequences
    ]
    model = SchemaModel(source.dialect.name, tables, views, sequences)
    return {
        "database": {
            "source_engine": source.dialect.name,
            "dest_engine": dest.dialect.name,
            "schema": model.to_json(),
        },
        "total_items": sum(t.rows or 0 for t in tables),
        "total_bytes": 0,
        "counts_by_type": {
            k: v
            for k, v in (("sequence", len(sequences)), ("table", len(tables)), ("view", len(views)))
            if v
        },
        "bytes_by_user": {},
        "largest": [],
        "total_versions": 0,
        "items_with_versions": 0,
        "unsupported": sorted(unsupported, key=lambda e: (e["path"], e["feature"])),
        "path_violations": [],
        "shares": [],
        "risks": sorted(risks, key=lambda r: (r["kind"], r["path"])),
        "dest_quota_free": None,
    }
