"""Pure functions for user mappings: identities, email matching, and the CSV format.

Nothing here touches the database or a Connector, so the functions can be tested on their
own (Property 17).

Identities
    An identity is an email address. :func:`identity_error` defines the valid ones: 1 to
    320 characters, no whitespace or control characters, and a non-empty local part and
    domain around the last ``@``. Identities compare case-insensitively through
    :func:`identity_key` (``str.lower``).

Email matching (Req 5.2)
    :func:`match_by_email` pairs a source and a destination address when their keys are
    equal: case-insensitive exact matching, with no fuzzy or partial matching.

CSV (Req 5.2, 5.5)
    One header row, then one row per mapping. Columns, by name in any order:

    ``source_identity`` (required), ``dest_identity`` (required), ``confirmed`` (optional,
    ``true`` or ``false`` in any case; rows default to confirmed when the column is absent).

    The header must name only these columns, each once. A UTF-8 byte-order mark is ignored.
    Cells are stripped of surrounding whitespace. Blank lines are skipped. A cell starting
    with ``'`` has that quote removed: :func:`serialize_mappings_csv` prefixes it to cells
    that start with ``= + - @`` or ``'`` so spreadsheet programs do not evaluate them as
    formulas. Each source identity may appear once (case-insensitively).

    :func:`serialize_mappings_csv` writes all three columns in the order above, rows sorted
    by source key, with CRLF line ends, so ``parse_mappings_csv(serialize_mappings_csv(rows))``
    returns the same rows (in sorted order) with no errors.
"""

from __future__ import annotations

import csv
import io
import unicodedata
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Final

__all__ = [
    "CSV_COLUMNS",
    "MAX_CSV_ROWS",
    "MAX_IDENTITY_LENGTH",
    "CsvIssue",
    "CsvParseResult",
    "EmailMatch",
    "MappingRow",
    "identity_error",
    "identity_key",
    "match_by_email",
    "parse_mappings_csv",
    "serialize_mappings_csv",
]

SOURCE_COLUMN: Final = "source_identity"
DEST_COLUMN: Final = "dest_identity"
CONFIRMED_COLUMN: Final = "confirmed"
CSV_COLUMNS: Final = (SOURCE_COLUMN, DEST_COLUMN, CONFIRMED_COLUMN)
_REQUIRED: Final = (SOURCE_COLUMN, DEST_COLUMN)
MAX_IDENTITY_LENGTH: Final = 320
MAX_CSV_ROWS: Final = 100_000
_FORMULA_STARTS: Final = frozenset("=+-@'")
_TRUE: Final = "true"
_FALSE: Final = "false"


@dataclass(frozen=True, slots=True)
class MappingRow:
    """One mapping as it appears in a CSV file."""

    source_identity: str
    dest_identity: str
    confirmed: bool = True


@dataclass(frozen=True, slots=True)
class CsvIssue:
    """A problem in an uploaded CSV file.

    ``line`` is the 1-based line where the record ends (the header is line 1; 0 for problems
    with the file as a whole). ``column`` names the offending column, if any.
    """

    line: int
    code: str
    message: str
    column: str | None = None


@dataclass(frozen=True, slots=True)
class CsvParseResult:
    rows: tuple[MappingRow, ...]
    errors: tuple[CsvIssue, ...]

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass(frozen=True, slots=True, order=True)
class EmailMatch:
    source_identity: str
    dest_identity: str


def identity_key(identity: str) -> str:
    """The case-insensitive comparison key of an identity."""
    return identity.lower()


def identity_error(identity: str) -> str | None:
    """Why ``identity`` is not a valid identity, or None when it is."""
    if not identity:
        return "must not be empty"
    if len(identity) > MAX_IDENTITY_LENGTH:
        return f"must be at most {MAX_IDENTITY_LENGTH} characters"
    if any(ch.isspace() or unicodedata.category(ch) in ("Cc", "Cf") for ch in identity):
        return "must not contain whitespace or control characters"
    local, at, domain = identity.rpartition("@")
    if not at or not local or not domain:
        return "must be an email address (local@domain)"
    return None


def match_by_email(sources: Iterable[str], destinations: Iterable[str]) -> list[EmailMatch]:
    """Pair source and destination addresses that are equal ignoring case.

    Addresses that differ only in case are one identity; when a side lists several
    spellings, the smallest one (by code point) is used. Each source appears in at most one
    match. The result is sorted by source key.
    """
    dest_by_key: dict[str, str] = {}
    for dest in destinations:
        key = identity_key(dest)
        if key not in dest_by_key or dest < dest_by_key[key]:
            dest_by_key[key] = dest
    source_by_key: dict[str, str] = {}
    for source in sources:
        key = identity_key(source)
        if key in dest_by_key and (key not in source_by_key or source < source_by_key[key]):
            source_by_key[key] = source
    return [EmailMatch(source_by_key[k], dest_by_key[k]) for k in sorted(source_by_key)]


# ----- CSV ----------------------------------------------------------------------------


def _escape(cell: str) -> str:
    return "'" + cell if cell and cell[0] in _FORMULA_STARTS else cell


def _unescape(cell: str) -> str:
    return cell[1:] if cell.startswith("'") else cell


def serialize_mappings_csv(rows: Iterable[MappingRow]) -> str:
    """Write mappings as CSV text (see the module docstring for the format).

    Raises ValueError for an invalid identity or a source identity listed twice, since
    such rows could not be imported again.
    """
    ordered = sorted(rows, key=lambda r: (identity_key(r.source_identity), r.source_identity))
    seen: set[str] = set()
    for row in ordered:
        for column, value in (
            (SOURCE_COLUMN, row.source_identity),
            (DEST_COLUMN, row.dest_identity),
        ):
            problem = identity_error(value)
            if problem is not None:
                raise ValueError(f"{column} {value!r} {problem}")
        key = identity_key(row.source_identity)
        if key in seen:
            raise ValueError(f"source identity {row.source_identity!r} listed twice")
        seen.add(key)
    buffer = io.StringIO()
    writer = csv.writer(buffer, lineterminator="\r\n")
    writer.writerow(CSV_COLUMNS)
    for row in ordered:
        writer.writerow(
            (
                _escape(row.source_identity),
                _escape(row.dest_identity),
                _TRUE if row.confirmed else _FALSE,
            )
        )
    return buffer.getvalue()


def parse_mappings_csv(data: str | bytes) -> CsvParseResult:
    """Parse CSV text (or UTF-8 bytes) into mappings, collecting every row-level error.

    Header problems stop parsing (no rows are returned). Rows with errors are left out of
    ``rows``; callers apply nothing unless ``ok``.
    """
    if isinstance(data, bytes):
        try:
            data = data.decode("utf-8-sig")
        except UnicodeDecodeError as exc:
            return _fail(0, "ENCODING", f"file is not UTF-8 (byte {exc.start})")
    data = data.removeprefix("\ufeff")
    reader = csv.reader(io.StringIO(data, newline=""), strict=True)
    try:
        header = next(reader, None)
    except csv.Error as exc:
        return _fail(1, "MALFORMED", f"header is not valid CSV: {exc}")
    if header is None or not any(cell.strip() for cell in header):
        return _fail(
            1, "MISSING_HEADER", f"the first line must be a header: {', '.join(CSV_COLUMNS)}"
        )
    header_errors = _header_errors(header)
    if header_errors:
        return CsvParseResult((), tuple(header_errors))
    index = {name: position for position, name in enumerate(header)}

    rows: list[MappingRow] = []
    errors: list[CsvIssue] = []
    first_line: dict[str, int] = {}
    count = 0
    while True:
        try:
            record = next(reader, None)
        except csv.Error as exc:
            errors.append(CsvIssue(reader.line_num, "MALFORMED", f"not valid CSV: {exc}"))
            break
        if record is None:
            break
        line = reader.line_num
        if not any(cell.strip() for cell in record):
            continue  # blank line
        count += 1
        if count > MAX_CSV_ROWS:
            errors.append(CsvIssue(line, "TOO_MANY_ROWS", f"at most {MAX_CSV_ROWS} rows"))
            break
        if len(record) != len(header):
            errors.append(
                CsvIssue(line, "FIELD_COUNT", f"expected {len(header)} fields, found {len(record)}")
            )
            continue
        row, row_errors = _parse_record(record, index, line)
        if row is not None:
            key = identity_key(row.source_identity)
            if key in first_line:
                row_errors.append(
                    CsvIssue(
                        line,
                        "DUPLICATE_SOURCE",
                        f"{row.source_identity!r} is already mapped on line {first_line[key]}",
                        SOURCE_COLUMN,
                    )
                )
            else:
                first_line[key] = line
        if row_errors:
            errors.extend(row_errors)
        elif row is not None:
            rows.append(row)
    return CsvParseResult(tuple(rows), tuple(errors))


def _fail(line: int, code: str, message: str) -> CsvParseResult:
    return CsvParseResult((), (CsvIssue(line, code, message),))


def _header_errors(header: Sequence[str]) -> list[CsvIssue]:
    errors: list[CsvIssue] = []
    seen: set[str] = set()
    for name in header:
        if name not in CSV_COLUMNS:
            errors.append(
                CsvIssue(
                    1,
                    "UNKNOWN_COLUMN",
                    f"unknown column {name!r}; allowed: {', '.join(CSV_COLUMNS)}",
                    name,
                )
            )
        elif name in seen:
            errors.append(CsvIssue(1, "DUPLICATE_COLUMN", f"column {name!r} appears twice", name))
        seen.add(name)
    for name in _REQUIRED:
        if name not in seen:
            errors.append(
                CsvIssue(1, "MISSING_COLUMN", f"required column {name!r} is missing", name)
            )
    return errors


def _parse_record(
    record: Sequence[str], index: dict[str, int], line: int
) -> tuple[MappingRow | None, list[CsvIssue]]:
    errors: list[CsvIssue] = []
    values: dict[str, str] = {}
    for column in _REQUIRED:
        value = _unescape(record[index[column]].strip())
        problem = identity_error(value)
        if problem is not None:
            errors.append(CsvIssue(line, "INVALID_IDENTITY", f"{column} {problem}", column))
        values[column] = value
    confirmed = True
    if CONFIRMED_COLUMN in index:
        raw = record[index[CONFIRMED_COLUMN]].strip().lower()
        if raw == _TRUE:
            confirmed = True
        elif raw == _FALSE:
            confirmed = False
        else:
            errors.append(
                CsvIssue(
                    line, "INVALID_BOOLEAN", "confirmed must be true or false", CONFIRMED_COLUMN
                )
            )
    if errors:
        return None, errors
    return MappingRow(values[SOURCE_COLUMN], values[DEST_COLUMN], confirmed), errors
