"""Property test for the destination path length check.

Feature: open-cloud-migration, Property 7: Path length check

For any destination path and limit, the item fails with PATH_TOO_LONG if and only if
the path length exceeds the limit. Length is counted in Unicode code points.

**Validates: Requirements 2.7**
"""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from ocm.connectors.interface import ProviderLimits
from ocm.engine.path_policy import PATH_TOO_LONG, PathPolicy

policy = PathPolicy()

# Full code point range (including astral characters) so a byte- or UTF-16-based
# length would disagree with the code point count the limit is declared in.
any_text = st.text(alphabet=st.characters(codec="utf-8"), max_size=80)
limits_value = st.integers(min_value=0, max_value=100)


@st.composite
def path_and_limit(draw: st.DrawFn) -> tuple[str, int]:
    """A path plus a limit biased toward the boundary (len - 1, len, len + 1)."""
    path = draw(any_text)
    limit = draw(
        st.one_of(
            limits_value,
            st.sampled_from([max(len(path) - 1, 0), len(path), len(path) + 1]),
        )
    )
    return path, limit


@given(path_and_limit())
def test_check_length_flags_iff_path_exceeds_limit(case: tuple[str, int]) -> None:
    """Feature: open-cloud-migration, Property 7: Path length check."""
    path, limit = case
    result = policy.check_length(path, ProviderLimits(max_path_length=limit))
    if len(path) > limit:
        assert result == PATH_TOO_LONG
    else:
        assert result is None


@given(parent=any_text, name=any_text, limit=st.integers(min_value=0, max_value=200))
def test_resolve_fails_iff_resolved_dest_path_exceeds_limit(
    parent: str, name: str, limit: int
) -> None:
    """Feature: open-cloud-migration, Property 7: Path length check."""
    resolved = policy.resolve(parent, name, ProviderLimits(max_path_length=limit))
    too_long = len(resolved.dest_path) > limit
    assert (resolved.error_code == PATH_TOO_LONG) is too_long
    assert resolved.ok is not too_long
