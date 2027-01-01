"""Bounded, create-only relational snapshots. Never execute reflected SQL expressions."""

import hashlib
import json
import math
import uuid
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from decimal import Decimal
from typing import Any

import sqlalchemy as sa
from sqlalchemy.dialects import mysql

type Row = Sequence[Any]


def _value(value: Any) -> Any:
    # Canonical encoding shared by both sides of a copy, so a value reads back equal from any
    # engine: MySQL returns BOOLEAN as 0/1 and TIME as a timedelta.
    if isinstance(value, bool):
        return int(value)
    if value is None or isinstance(value, (str, int)):
        return value
    if isinstance(value, timedelta):
        if not timedelta(0) <= value < timedelta(days=1):
            raise ValueError("Unsupported database value")
        value = (datetime.min + value).time()
    if isinstance(value, time):
        return ["time", value.strftime("%H:%M:%S.%f"), value.utcoffset() is not None]
    if isinstance(value, float) and math.isfinite(value):
        return ["float", value.hex()]
    if isinstance(value, Decimal) and value.is_finite():
        # Scale-independent: 1.50 in NUMERIC(5,2) equals 1.5000000000 in NUMERIC(38,10).
        return ["decimal", format(value.normalize(), "f")]
    if isinstance(value, (bytes, bytearray, memoryview)):
        return ["bytes", bytes(value).hex()]
    if isinstance(value, (datetime, date)):
        return [type(value).__name__, value.isoformat()]
    if isinstance(value, uuid.UUID):
        return ["uuid", value.hex]
    raise ValueError("Unsupported database value")


@dataclass
class Checksum:
    rows: int = 0
    total: int = 0
    xor: int = 0

    def add(self, row: Row) -> None:
        encoded = json.dumps([_value(v) for v in row], separators=(",", ":")).encode()
        digest = int.from_bytes(hashlib.sha256(encoded).digest(), "big")
        self.rows += 1
        self.total = (self.total + digest) % (1 << 256)
        self.xor ^= digest


def checksum(rows: Iterable[Row]) -> Checksum:
    result = Checksum()
    for row in rows:
        result.add(row)
    return result


PORTABLE_CONSTRAINTS = (sa.PrimaryKeyConstraint, sa.ForeignKeyConstraint, sa.UniqueConstraint)
# Not copied (their SQL expressions are never executed); listed in the Assessment_Report.
SKIPPED_CONSTRAINTS = (sa.CheckConstraint,)


class UnmappableTypeError(ValueError):
    """A source type with neither a portable equivalent nor a fallback."""


def dialect_specific(index: sa.Index) -> bool:
    """True when reflection found engine-only index options (partial, INCLUDE, USING gin...).
    Empty defaults that reflection attaches, such as ``postgresql_include=[]``, do not count."""
    return any(
        value and not (key.endswith("_using") and str(value).lower() == "btree")
        for key, value in index.dialect_kwargs.items()
    )


def _json_text(value: Any) -> Any:
    if value is None:
        return None
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def _str_value(value: Any) -> Any:
    return None if value is None else str(value)


# Engines whose DATETIME stores no offset: timezone-aware values are stored as UTC.
_NAIVE_DATETIME_DIALECTS = frozenset({"mysql", "mariadb", "sqlite", "mssql"})


def _utc_naive(value: Any) -> Any:
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


@dataclass(frozen=True)
class TypePlan:
    """The destination type of one column; ``convert`` and ``fallback`` are set for a
    fallback, which stores values in another representation (listed in the Assessment_Report)."""

    type: sa.types.TypeEngine[Any]
    fallback: str | None = None
    convert: Callable[[Any], Any] | None = None


class TypeMapper:
    """Select portable SQL types. Unknown types stop preflight before any DDL.

    The mapping is total over the portable generic types below, for every engine pair;
    JSON, ARRAY and ENUM columns have explicit fallbacks that apply only when the job opts
    in (``accept_type_fallbacks``), after the Assessment_Report listed them (Req 29.4).
    """

    @staticmethod
    def resolve(source: sa.types.TypeEngine[Any], *, allow_fallbacks: bool = False) -> TypePlan:
        try:
            return TypePlan(TypeMapper.map_type(source))
        except ValueError:
            pass
        plan: TypePlan | None = None
        if isinstance(source, (sa.JSON, sa.ARRAY)):
            plan = TypePlan(sa.UnicodeText(), "UnicodeText (canonical JSON text)", _json_text)
        elif isinstance(source, sa.Enum):
            length = max((len(e) for e in source.enums), default=0) or 255
            plan = TypePlan(sa.String(length), f"String({length}) of the enum label", _str_value)
        if plan is None:
            raise UnmappableTypeError("Unsupported type requires an explicit mapping")
        if not allow_fallbacks:
            raise UnmappableTypeError("Type fallback requires accept_type_fallbacks")
        return plan

    @staticmethod
    def map_type(source: sa.types.TypeEngine[Any]) -> sa.types.TypeEngine[Any]:
        try:
            generic = source.as_generic()
        except NotImplementedError:
            raise UnmappableTypeError("No portable SQL type") from None
        if type(generic) not in {
            sa.Integer,
            sa.BigInteger,
            sa.SmallInteger,
            sa.Boolean,
            sa.String,
            sa.Text,
            sa.Unicode,
            sa.UnicodeText,
            sa.Date,
            sa.DateTime,
            sa.Time,
            sa.Numeric,
            sa.Float,
            sa.LargeBinary,
            sa.Uuid,
            sa.CHAR,
            sa.Double,
        }:
            raise UnmappableTypeError("Unsupported type requires an explicit mapping")
        # VARCHAR without a length is valid in PostgreSQL but not in MySQL or SQL Server.
        if type(generic) is sa.String and generic.length is None:
            return sa.Text()
        if type(generic) is sa.Unicode and generic.length is None:
            return sa.UnicodeText()
        # A FLOAT without precision is 4 bytes in MySQL; keep double precision everywhere.
        if type(generic) is sa.Float and generic.precision is None:
            return sa.Double()
        # MySQL DATETIME and TIME drop fractional seconds unless given a precision.
        if type(generic) is sa.DateTime:
            return generic.with_variant(mysql.DATETIME(fsp=6), "mysql", "mariadb")
        if type(generic) is sa.Time:
            return generic.with_variant(mysql.TIME(fsp=6), "mysql", "mariadb")
        # An unbounded NUMERIC becomes DECIMAL(10,0) in MySQL and DECIMAL(18,0) in SQL Server.
        if type(generic) is sa.Numeric and generic.precision is None:
            return generic.with_variant(sa.Numeric(38, 10), "mysql", "mariadb", "mssql")
        return generic


def _batches(conn: sa.Connection, table: sa.Table, size: int) -> Iterator[list[tuple[Any, ...]]]:
    keys = list(table.primary_key.columns)
    offsets = [list(table.c.keys()).index(k.name) for k in keys]
    query = sa.select(table).order_by(*keys).limit(size)
    current = query
    while True:
        rows = [tuple(r) for r in conn.execute(current)]
        if not rows:
            return
        yield rows
        if len(rows) < size:
            return
        last = [rows[-1][i] for i in offsets]
        if None in last:
            raise ValueError("Nullable primary key")
        current = query.where(
            sa.or_(
                *(
                    sa.and_(key > last[i], *(keys[j] == last[j] for j in range(i)))
                    for i, key in enumerate(keys)
                )
            )
        )


def snapshot(
    source: sa.Connection,
    dest: sa.Connection,
    names: list[str],
    size: int = 1000,
    *,
    overwrite: Iterable[str] = (),
    allow_fallbacks: bool = False,
) -> dict[str, int]:
    """Call inside a destination transaction. Only new tables are eligible, unless an
    approved ``database_overwrite`` PlannedAction named the table (Req 29.7): it is then
    dropped and recreated in the same transaction."""
    if not names or len(set(names)) != len(names) or not 1 <= size <= 10000:
        raise ValueError("Expected distinct tables and a valid batch size")
    replace = frozenset(overwrite)
    available = set(sa.inspect(source).get_table_names())
    target = sa.inspect(dest)
    pairs: list[tuple[sa.Table, sa.Table]] = []
    converters: dict[str, list[Callable[[Any], Any] | None]] = {}
    dropped: list[str] = []
    metadata = sa.MetaData()
    for name in names:
        if name not in available:
            raise ValueError("Unknown source table or destination already exists")
        if target.has_table(name):
            if name not in replace:
                raise ValueError("Unknown source table or destination already exists")
            dropped.append(name)
        table = sa.Table(name, sa.MetaData(), autoload_with=source, resolve_fks=False)
        if not table.primary_key or any(
            not isinstance(c, PORTABLE_CONSTRAINTS + SKIPPED_CONSTRAINTS) for c in table.constraints
        ):
            raise ValueError("Expected primary key and portable constraints")
        columns = []
        convert: list[Callable[[Any], Any] | None] = []
        for col in table.columns:
            # Values are copied exactly; the destination column does not get the source's
            # default, identity or generation expression (reflected SQL is never executed).
            # The Assessment_Report lists each one with its follow-up (Req 29.4).
            plan = TypeMapper.resolve(col.type, allow_fallbacks=allow_fallbacks)
            if (
                isinstance(plan.type, sa.DateTime)
                and plan.type.timezone
                and dest.dialect.name in _NAIVE_DATETIME_DIALECTS
            ):
                plan = TypePlan(TypeMapper.map_type(sa.DateTime()), plan.fallback, _utc_naive)
            if plan.convert is not None and col.primary_key:
                raise ValueError("Type fallback on a primary key column")
            convert.append(plan.convert)
            columns.append(
                sa.Column(
                    col.name,
                    plan.type,
                    nullable=col.nullable,
                    primary_key=col.primary_key,
                    autoincrement=False,
                )
            )
        converters[name] = convert
        out = sa.Table(name, metadata, *columns)
        for constraint in table.constraints:
            if isinstance(constraint, sa.UniqueConstraint):
                out.append_constraint(sa.UniqueConstraint(*constraint.columns.keys()))
            if isinstance(constraint, sa.ForeignKeyConstraint):
                refs = [e.target_fullname for e in constraint.elements]
                if any(r.rsplit(".", 1)[0] not in names for r in refs):
                    raise ValueError("Referenced table outside scope")
                out.append_constraint(
                    sa.ForeignKeyConstraint(
                        constraint.columns.keys(),
                        refs,
                        ondelete=constraint.ondelete,
                        onupdate=constraint.onupdate,
                    )
                )
        for idx in table.indexes:
            if any(not isinstance(expr, sa.Column) for expr in idx.expressions) or dialect_specific(
                idx
            ):
                raise ValueError("Non-portable index")
            sa.Index(idx.name, *(out.c[k] for k in list(idx.columns.keys())), unique=idx.unique)
        pairs.append((table, out))
    from graphlib import TopologicalSorter

    order = list(
        TopologicalSorter(
            {out.name: {fk.column.table.name for fk in out.foreign_keys} for _, out in pairs}
        ).static_order()
    )
    for _, out in pairs:
        sa.schema.CreateTable(out).compile(dialect=dest.dialect)
    if dropped:
        # Drop every approved table first, dependents before the tables they reference.
        for name in sorted(dropped, key=order.index, reverse=True):
            sa.Table(name, sa.MetaData(), autoload_with=dest, resolve_fks=False).drop(dest)
    counts = {}
    created: list[sa.Table] = []
    try:
        for table, out in sorted(pairs, key=lambda pair: order.index(pair[1].name)):
            out.create(dest, checkfirst=False)
            created.append(out)
            counts[table.name] = _copy_table(source, dest, table, out, converters[table.name], size)
    except BaseException:
        # MySQL commits DDL at once, so the transaction rollback would leave the new tables
        # behind: drop what this copy created (dependents first) before re-raising.
        if dest.dialect.name in ("mysql", "mariadb"):
            for out in reversed(created):
                try:
                    out.drop(dest, checkfirst=True)
                except sa.exc.DBAPIError:
                    break
        raise
    return counts


def _copy_table(
    source: sa.Connection,
    dest: sa.Connection,
    table: sa.Table,
    out: sa.Table,
    convert: list[Callable[[Any], Any] | None],
    size: int,
) -> int:
    expected = Checksum()
    for rows in _batches(source, table, size):
        rows = [
            tuple(v if f is None else f(v) for f, v in zip(convert, row, strict=True))
            for row in rows
        ]
        for row in rows:
            expected.add(row)
        dest.execute(out.insert(), [dict(zip(table.c.keys(), row, strict=True)) for row in rows])
    actual = checksum(row for batch in _batches(dest, out, size) for row in batch)
    if expected != actual:
        raise ValueError("Destination verification failed")
    return expected.rows
