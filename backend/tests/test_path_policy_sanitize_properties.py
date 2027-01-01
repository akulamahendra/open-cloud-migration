"""Property test for destination name sanitization (Req 2.6).

Feature: open-cloud-migration, Property 6: Name sanitization.
For any file name and destination limits, the sanitized name contains no
destination-invalid characters, sanitizing it again leaves it unchanged, and the
original name is recorded whenever it changed.
"""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from ocm.connectors.interface import ProviderLimits
from ocm.engine.path_policy import ALWAYS_INVALID, PathPolicy, SubstitutionRule

# A small alphabet makes collisions between names, invalid characters, replacement
# text and reserved names frequent. It includes the always-invalid "/" and NUL.
_ALPHABET = "abAB_-~.:*?<>|/\x00 é"
_chars = st.sampled_from(_ALPHABET)
_text = st.text(_ALPHABET, max_size=6)

limits_strategy = st.builds(
    ProviderLimits,
    max_path_length=st.just(400),
    invalid_chars=st.frozensets(_chars, max_size=8),
    reserved_names=st.frozensets(st.text(_ALPHABET, min_size=1, max_size=4), max_size=5),
)

rules = st.builds(
    SubstitutionRule,
    replacement=_text,
    overrides=st.dictionaries(_chars, _text, max_size=4),
    reserved_suffix=_text,
    empty_name=_text,
)


@st.composite
def cases(draw: st.DrawFn) -> tuple[str, ProviderLimits, SubstitutionRule]:
    limits = draw(limits_strategy)
    rule = draw(rules)
    names = st.text(_ALPHABET, max_size=12)
    if limits.reserved_names:
        # Also hit reserved names directly, in a different case.
        reserved = st.sampled_from(sorted(limits.reserved_names))
        names = names | reserved | reserved.map(str.swapcase)
    return draw(names), limits, rule


@given(cases())
def test_sanitized_name_is_valid_idempotent_and_records_original(
    case: tuple[str, ProviderLimits, SubstitutionRule],
) -> None:
    name, limits, rule = case
    policy = PathPolicy(rule)

    result = policy.sanitize(name, limits)

    invalid = limits.invalid_chars | ALWAYS_INVALID
    assert not any(ch in invalid for ch in result.name)
    assert result.name != ""
    assert result.name.upper() not in {r.upper() for r in limits.reserved_names}

    # Original name recorded exactly when the name changed.
    if result.name == name:
        assert result.original_name is None
    else:
        assert result.original_name == name
    assert result.changed == (result.name != name)

    # Sanitizing again is a no-op.
    again = policy.sanitize(result.name, limits)
    assert again.name == result.name
    assert again.original_name is None
