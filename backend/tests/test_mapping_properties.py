"""Property test for user mappings.

Feature: open-cloud-migration, Property 17: User mapping CSV round trip and email matching.

For any set of User_Mappings, exporting to CSV and importing yields the same mappings; and
for any directories, exact email matching pairs users whose emails are equal ignoring case
and no others.

**Validates: Requirements 5.2, 5.5**
"""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from ocm.mapping.formats import (
    MappingRow,
    identity_error,
    identity_key,
    match_by_email,
    parse_mappings_csv,
    serialize_mappings_csv,
)

FORMULA_STARTS = "=+-@'"

# Printable characters an identity may hold: no whitespace, control, format or surrogate
# characters (identity_error rejects those). Unicode letters, CSV specials (comma, double
# quote) and formula-leading characters are all in.
_identity_chars = st.characters(
    blacklist_categories=("Cc", "Cf", "Cs", "Zs", "Zl", "Zp"),
).filter(lambda ch: not ch.isspace())
_ascii_chars = st.sampled_from("abcXYZ019._%+-='\",;")
_local_chars = st.one_of(_ascii_chars, _identity_chars)
_domain_chars = st.one_of(st.sampled_from("abcXYZ09.-"), _identity_chars).filter(
    lambda ch: ch != "@"
)


@st.composite
def identities(draw: st.DrawFn) -> str:
    prefix = draw(st.sampled_from(["", *FORMULA_STARTS]))
    local = prefix + draw(st.text(_local_chars, min_size=1, max_size=12))
    domain = draw(st.text(_domain_chars, min_size=1, max_size=12))
    identity = f"{local}@{domain}"
    assert identity_error(identity) is None, identity
    return identity


mapping_rows = st.builds(MappingRow, identities(), identities(), st.booleans())


@given(st.lists(mapping_rows, max_size=20, unique_by=lambda r: identity_key(r.source_identity)))
def test_csv_round_trip(rows: list[MappingRow]) -> None:
    text = serialize_mappings_csv(rows)
    expected = tuple(
        sorted(rows, key=lambda r: (identity_key(r.source_identity), r.source_identity))
    )

    parsed = parse_mappings_csv(text)
    assert parsed.errors == ()
    assert parsed.rows == expected

    # Same result when the file arrives as UTF-8 bytes with a byte-order mark.
    from_bytes = parse_mappings_csv(("\ufeff" + text).encode("utf-8"))
    assert from_bytes.errors == ()
    assert from_bytes.rows == expected

    # Formula-leading cells are protected on export.
    for line in text.splitlines()[1:]:
        assert line[:1] not in "=+-@", line


@st.composite
def case_variant(draw: st.DrawFn, identity: str) -> str:
    flips = draw(st.lists(st.booleans(), min_size=len(identity), max_size=len(identity)))
    return "".join(ch.swapcase() if flip else ch for ch, flip in zip(identity, flips, strict=True))


@st.composite
def near_miss(draw: st.DrawFn, identity: str) -> str:
    kind = draw(st.sampled_from(["space", "domain", "append", "drop"]))
    if kind == "space":
        return draw(st.sampled_from([" ", "\t", "\u00a0"])) + identity
    if kind == "domain":
        local, _, domain = identity.rpartition("@")
        return f"{local}@x{domain}"
    if kind == "append":
        return identity + draw(st.sampled_from("ax1"))
    return identity[:-1] if len(identity.rpartition("@")[2]) > 1 else identity + "z"


@st.composite
def directories(draw: st.DrawFn) -> tuple[list[str], list[str]]:
    base = draw(st.lists(identities(), min_size=1, max_size=10))
    sources: list[str] = []
    destinations: list[str] = []
    for identity in base:
        for _ in range(draw(st.integers(0, 2))):
            sources.append(draw(case_variant(identity)))
        for _ in range(draw(st.integers(0, 2))):
            destinations.append(draw(case_variant(identity)))
        if draw(st.booleans()):
            destinations.append(draw(near_miss(identity)))
        if draw(st.booleans()):
            sources.append(draw(near_miss(identity)))
    sources = draw(st.permutations(sources))
    destinations = draw(st.permutations(destinations))
    return sources, destinations


@given(directories())
def test_match_by_email_pairs_exactly_case_insensitive_equals(
    dirs: tuple[list[str], list[str]],
) -> None:
    sources, destinations = dirs
    matches = match_by_email(sources, destinations)

    # Exactly the keys present on both sides are matched, once each, in key order.
    common = {s.lower() for s in sources} & {d.lower() for d in destinations}
    assert [identity_key(m.source_identity) for m in matches] == sorted(common)

    for m in matches:
        assert m.source_identity in sources
        assert m.dest_identity in destinations
        assert m.source_identity.lower() == m.dest_identity.lower()
        # Ambiguous spellings resolve to the smallest by code point (documented).
        key = m.source_identity.lower()
        assert m.source_identity == min(s for s in sources if s.lower() == key)
        assert m.dest_identity == min(d for d in destinations if d.lower() == key)
