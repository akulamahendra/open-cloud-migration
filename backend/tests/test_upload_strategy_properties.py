"""Property test for upload strategy selection.

Feature: open-cloud-migration, Property 10: Upload strategy selection
**Validates: Requirements 2.10**

For any file size, the resumable upload session is used if and only if the size is at
least 1 GiB, or the size is above the provider's simple-upload limit when one is declared.
"""

from __future__ import annotations

from hypothesis import given
from hypothesis import strategies as st

from ocm.connectors.interface import Capability, CapabilityNotSupportedError, ProviderLimits
from ocm.engine.upload_strategy import (
    UploadStrategy,
    requires_resumable,
    select_upload_strategy,
)

GIB = 2**30

# Sizes cluster around the 1 GiB boundary so both sides of it are exercised often.
_near_gib = st.integers(min_value=-4096, max_value=4096).map(lambda d: GIB + d)
sizes = st.one_of(
    st.integers(min_value=0, max_value=4 * GIB),
    _near_gib,
    st.integers(min_value=0, max_value=10 * 1024 * 1024),
)

simple_limits = st.one_of(
    st.none(),
    st.integers(min_value=0, max_value=2 * GIB),
    _near_gib,
)


@st.composite
def size_and_limits(draw: st.DrawFn) -> tuple[int, ProviderLimits]:
    limit = draw(simple_limits)
    if limit is not None and draw(st.booleans()):
        # Put the size right at the provider's limit to exercise the "above" boundary.
        size = max(0, limit + draw(st.integers(min_value=-2, max_value=2)))
    else:
        size = draw(sizes)
    return size, ProviderLimits(max_path_length=400, simple_upload_limit=limit)


def _expected_resumable(size: int, limit: int | None) -> bool:
    return size >= GIB or (limit is not None and size > limit)


@given(size_and_limits())
def test_resumable_iff_at_least_1gib_or_above_simple_limit(
    case: tuple[int, ProviderLimits],
) -> None:
    """Feature: open-cloud-migration, Property 10: Upload strategy selection."""
    size, limits = case
    expected = _expected_resumable(size, limits.simple_upload_limit)

    assert requires_resumable(size, limits) is expected
    strategy = select_upload_strategy(size, limits)
    assert strategy is (UploadStrategy.RESUMABLE if expected else UploadStrategy.SIMPLE)
    # Declaring the capability never changes the choice.
    assert select_upload_strategy(size, limits, {Capability.RESUMABLE_UPLOAD}) is strategy


@given(size_and_limits())
def test_resumable_required_without_capability_is_rejected(
    case: tuple[int, ProviderLimits],
) -> None:
    """Feature: open-cloud-migration, Property 10: no silent fallback to a simple upload."""
    size, limits = case
    if _expected_resumable(size, limits.simple_upload_limit):
        try:
            select_upload_strategy(size, limits, frozenset())
        except CapabilityNotSupportedError as exc:
            assert exc.capability is Capability.RESUMABLE_UPLOAD
        else:
            raise AssertionError("expected CapabilityNotSupportedError")
    else:
        assert select_upload_strategy(size, limits, frozenset()) is UploadStrategy.SIMPLE


@given(st.integers(max_value=-1), simple_limits)
def test_negative_size_is_rejected(size: int, limit: int | None) -> None:
    """Feature: open-cloud-migration, Property 10: sizes are non-negative."""
    limits = ProviderLimits(max_path_length=400, simple_upload_limit=limit)
    try:
        select_upload_strategy(size, limits)
    except ValueError:
        pass
    else:
        raise AssertionError("expected ValueError for negative size")
