"""Unit tests for the pure user-mapping functions: identities, email matching, CSV (Req 5.2, 5.5).

Property 17 (round trip and matching over generated inputs) is a separate test (task 13.2).
"""

from __future__ import annotations

import pytest

from ocm.mapping.formats import (
    CSV_COLUMNS,
    EmailMatch,
    MappingRow,
    identity_error,
    identity_key,
    match_by_email,
    parse_mappings_csv,
    serialize_mappings_csv,
)

HEADER = "source_identity,dest_identity,confirmed\r\n"


@pytest.mark.parametrize("value", ["a@b.com", "Ann.Lee+x@Example.ORG", "-x@y", "'q@r", "a@b@c"])
def test_valid_identities(value: str) -> None:
    assert identity_error(value) is None


@pytest.mark.parametrize(
    "value",
    [
        "",
        "ann",
        "@example.com",
        "ann@",
        "a b@c.com",
        "a@b.com\n",
        "a\u200b@b.com",
        "x" * 316 + "@a.bc",
    ],
)
def test_invalid_identities(value: str) -> None:
    assert identity_error(value) is not None


def test_identity_key_ignores_case() -> None:
    assert identity_key("Ann@Example.COM") == identity_key("ann@example.com")


def test_match_by_email_is_exact_and_case_insensitive() -> None:
    matches = match_by_email(
        ["Ann@Old.com", "bob@old.com", "carl@old.com", "dana@new.com"],
        ["ann@old.com", "bob@new.com", "CARL@OLD.COM", "Dana@New.com"],
    )
    assert matches == [
        EmailMatch("Ann@Old.com", "ann@old.com"),
        EmailMatch("carl@old.com", "CARL@OLD.COM"),
        EmailMatch("dana@new.com", "Dana@New.com"),
    ]


def test_match_by_email_has_no_fuzzy_matches() -> None:
    assert match_by_email(["ann.lee@x.com", "ann@x.com"], ["annlee@x.com", "ann@x.co"]) == []


def test_match_by_email_collapses_case_variants() -> None:
    assert match_by_email(["a@x.com", "A@X.com"], ["a@X.com", "A@x.com"]) == [
        EmailMatch("A@X.com", "A@x.com")
    ]


def test_serialize_writes_header_sorted_rows_and_crlf() -> None:
    text = serialize_mappings_csv(
        [MappingRow("zed@x.com", "z@y.com", False), MappingRow("Amy@x.com", "amy@y.com")]
    )
    assert text == HEADER + "Amy@x.com,amy@y.com,true\r\nzed@x.com,z@y.com,false\r\n"
    assert tuple(text.split("\r\n")[0].split(",")) == CSV_COLUMNS


def test_serialize_guards_formula_cells_and_parse_restores_them() -> None:
    rows = [MappingRow("=cmd@x.com", "+1@y.com"), MappingRow("'quote@x.com", "@at@y.com", False)]
    text = serialize_mappings_csv(rows)
    assert "'=cmd@x.com,'+1@y.com" in text
    assert "''quote@x.com,'@at@y.com" in text
    result = parse_mappings_csv(text)
    assert result.ok
    assert set(result.rows) == set(rows)


def test_serialize_rejects_rows_that_could_not_be_imported() -> None:
    with pytest.raises(ValueError, match="dest_identity"):
        serialize_mappings_csv([MappingRow("a@x.com", "not-an-email")])
    with pytest.raises(ValueError, match="twice"):
        serialize_mappings_csv([MappingRow("a@x.com", "b@y.com"), MappingRow("A@x.com", "c@y.com")])


def test_parse_accepts_bom_any_column_order_blank_lines_and_spaces() -> None:
    data = (
        "\ufeffdest_identity,source_identity\n  new@y.com , old@x.com \n\nb@y.com,b@x.com\n"
    ).encode()
    result = parse_mappings_csv(data)
    assert result.ok
    assert result.rows == (
        MappingRow("old@x.com", "new@y.com", True),
        MappingRow("b@x.com", "b@y.com", True),
    )


def test_parse_reads_confirmed_case_insensitively() -> None:
    result = parse_mappings_csv(HEADER + "a@x.com,a@y.com,FALSE\r\nb@x.com,b@y.com,True\r\n")
    assert [r.confirmed for r in result.rows] == [False, True]


@pytest.mark.parametrize(
    ("header", "codes"),
    [
        ("source_identity,destination", ["UNKNOWN_COLUMN", "MISSING_COLUMN"]),
        ("source_identity,dest_identity,source_identity", ["DUPLICATE_COLUMN"]),
        ("Source_Identity,dest_identity", ["UNKNOWN_COLUMN", "MISSING_COLUMN"]),
        ("source_identity", ["MISSING_COLUMN"]),
    ],
)
def test_parse_rejects_bad_headers(header: str, codes: list[str]) -> None:
    result = parse_mappings_csv(header + "\na@x.com,a@y.com\n")
    assert result.rows == ()
    assert [e.code for e in result.errors] == codes
    assert all(e.line == 1 for e in result.errors)


@pytest.mark.parametrize("data", ["", "\n\n", ",,\n"])
def test_parse_requires_a_header(data: str) -> None:
    assert [e.code for e in parse_mappings_csv(data).errors] == ["MISSING_HEADER"]


def test_parse_reports_row_errors_with_line_and_column() -> None:
    data = (
        HEADER
        + "a@x.com,a@y.com,true\r\n"  # line 2: ok
        + "bad,b@y.com,true\r\n"  # line 3: invalid source
        + "c@x.com,c@y.com\r\n"  # line 4: field count
        + "d@x.com,d@y.com,maybe\r\n"  # line 5: invalid boolean
        + "A@X.COM,z@y.com,true\r\n"  # line 6: duplicate of line 2
        + "e@x.com,,true\r\n"  # line 7: empty destination
    )
    result = parse_mappings_csv(data)
    assert result.rows == (MappingRow("a@x.com", "a@y.com"),)
    assert [(e.line, e.code, e.column) for e in result.errors] == [
        (3, "INVALID_IDENTITY", "source_identity"),
        (4, "FIELD_COUNT", None),
        (5, "INVALID_BOOLEAN", "confirmed"),
        (6, "DUPLICATE_SOURCE", "source_identity"),
        (7, "INVALID_IDENTITY", "dest_identity"),
    ]
    assert "line 2" in result.errors[3].message


def test_parse_reports_malformed_csv_and_bad_encoding() -> None:
    assert parse_mappings_csv(HEADER + '"a@x.com,a@y.com,true\r\n').errors[0].code == "MALFORMED"
    assert parse_mappings_csv(b"source_identity,dest_identity\n\xff@x.com,a@y.com\n").errors[
        0
    ].code == ("ENCODING")
