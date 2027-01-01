"""Property test for retry-delay selection (Req 1.5).

Feature: open-cloud-migration, Property 3: Retry delay selection.
For any rate-limit response, the retry delay equals the provider-specified delay when
present, and otherwise lies within the exponential backoff bounds for that attempt number.

**Validates: Requirements 1.5**
"""

from __future__ import annotations

import math

from hypothesis import given
from hypothesis import strategies as st

from ocm.connectors.client import RetryPolicy, backoff_bounds, retry_delay


@st.composite
def policies(draw: st.DrawFn) -> RetryPolicy:
    base = draw(st.floats(min_value=1e-3, max_value=100.0, allow_nan=False))
    max_delay = base + draw(st.floats(min_value=0.0, max_value=3600.0, allow_nan=False))
    multiplier = draw(st.floats(min_value=1.0, max_value=10.0, allow_nan=False))
    retries = draw(st.integers(min_value=0, max_value=20))
    return RetryPolicy(
        max_retries=retries, base_delay=base, max_delay=max_delay, multiplier=multiplier
    )


attempts = st.integers(min_value=1, max_value=2000)

# Provider-specified delays that must be honored exactly.
valid_retry_afters = st.floats(min_value=0.0, max_value=1e6, allow_nan=False, allow_infinity=False)

# Absent or unusable provider delays: the client must fall back to backoff.
unusable_retry_afters = st.one_of(
    st.none(),
    st.just(math.nan),
    st.just(math.inf),
    st.just(-math.inf),
    st.floats(max_value=-1e-9, allow_nan=False, allow_infinity=False),
)


def _expected_bounds(attempt: int, policy: RetryPolicy) -> tuple[float, float]:
    try:
        raw = policy.base_delay * policy.multiplier ** (attempt - 1)
    except OverflowError:
        raw = math.inf
    high = min(policy.max_delay, raw)
    return high / 2, high


class _RecordingUniform:
    """Returns ``a + fraction * (b - a)`` and records each call's arguments."""

    def __init__(self, fraction: float) -> None:
        self.fraction = fraction
        self.calls: list[tuple[float, float]] = []

    def __call__(self, a: float, b: float) -> float:
        self.calls.append((a, b))
        return a + self.fraction * (b - a)


fractions = st.floats(min_value=0.0, max_value=1.0, allow_nan=False)


@given(
    retry_after=valid_retry_afters,
    attempt=attempts,
    policy=policies(),
    fraction=fractions,
)
def test_provider_delay_is_used_exactly(
    retry_after: float, attempt: int, policy: RetryPolicy, fraction: float
) -> None:
    uniform = _RecordingUniform(fraction)
    delay = retry_delay(retry_after, attempt, policy, uniform)
    assert delay == retry_after
    assert uniform.calls == []  # no jitter drawn when the provider gave a delay


@given(
    retry_after=unusable_retry_afters,
    attempt=attempts,
    policy=policies(),
    fraction=fractions,
)
def test_backoff_delay_within_bounds_when_no_usable_provider_delay(
    retry_after: float | None, attempt: int, policy: RetryPolicy, fraction: float
) -> None:
    uniform = _RecordingUniform(fraction)
    low, high = _expected_bounds(attempt, policy)

    assert backoff_bounds(attempt, policy) == (low, high)
    assert 0 < low <= high <= policy.max_delay

    delay = retry_delay(retry_after, attempt, policy, uniform)
    assert math.isfinite(delay)
    assert low <= delay <= high
    assert uniform.calls == [(low, high)]


@given(
    retry_after=unusable_retry_afters,
    attempt=attempts,
    policy=policies(),
    jitter=st.floats(allow_nan=True, allow_infinity=True),
)
def test_backoff_delay_clamped_even_if_jitter_source_misbehaves(
    retry_after: float | None, attempt: int, policy: RetryPolicy, jitter: float
) -> None:
    low, high = _expected_bounds(attempt, policy)
    delay = retry_delay(retry_after, attempt, policy, lambda a, b: jitter)
    assert low <= delay <= high
