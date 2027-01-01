"""Property test for ConnectorClient token refresh (Req 1.4).

Feature: open-cloud-migration, Property 2: Token refreshed before use
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

from hypothesis import given
from hypothesis import strategies as st

from ocm.connectors import Scope, TokenSet
from ocm.connectors.client import ConnectorClient, ConnectorRef, needs_refresh
from ocm.connectors.fakes import FakeStorage

T0 = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
REF = ConnectorRef(uuid.UUID(int=1), uuid.UUID(int=2))
MAX_SKEW_S = 3600
# Freshly issued tokens outlive any generated skew, so one refresh is always enough.
TOKEN_TTL = timedelta(seconds=2 * MAX_SKEW_S)
US = 1_000_000


class OrderedFake(FakeStorage):
    """FakeStorage that records the order of provider operations."""

    def __init__(self, now: datetime) -> None:
        super().__init__(clock=lambda: now, require_auth=True, token_ttl=TOKEN_TTL)
        self.log: list[str] = []

    def _call(self, op, item_id, *, stream=False):  # type: ignore[no-untyped-def]
        self.log.append(op)
        return super()._call(op, item_id, stream=stream)


async def _collect[T](it: AsyncIterator[T]) -> list[T]:
    return [x async for x in it]


# Offset of the call time from (expires_at - skew), in microseconds. Weighted toward the
# boundary, where `expires_at - skew == now` must refresh.
boundary_offsets = st.one_of(
    st.sampled_from([0, 1, -1]),
    st.integers(-10 * US, 10 * US),
    st.integers(-2 * 86_400 * US, 2 * 86_400 * US),
)


@given(
    skew_us=st.integers(0, MAX_SKEW_S * US),
    offset_us=boundary_offsets,
    no_expiry=st.booleans(),
    operation=st.sampled_from(["read_permissions", "enumerate"]),
)
def test_token_refreshed_before_use(
    skew_us: int, offset_us: int, no_expiry: bool, operation: str
) -> None:
    """Feature: open-cloud-migration, Property 2: Token refreshed before use.

    For any expiry and call time, when ``now >= expires_at - skew`` the client calls refresh
    before the provider call; otherwise it does not refresh.

    **Validates: Requirements 1.4**
    """
    skew = timedelta(microseconds=skew_us)
    now = T0
    # now - (expires_at - skew) == offset  =>  expires_at = now + skew - offset
    expires_at = None if no_expiry else now + skew - timedelta(microseconds=offset_us)
    expected_refresh = expires_at is not None and expires_at - skew <= now

    fake = OrderedFake(now)
    tokens = TokenSet("access-0", "refresh-0", expires_at)
    # The provider holds the same token the client holds, so a stale token is rejected.
    fake.tokens = tokens
    item = fake.add_item("a.txt", b"x")
    client = ConnectorClient(fake, tokens, REF, refresh_skew=skew, clock=lambda: now)

    async def run_op() -> None:
        if operation == "enumerate":
            await _collect(client.enumerate(Scope()))
        else:
            await client.read_permissions(item)

    asyncio.run(run_op())

    assert needs_refresh(tokens, now, skew) == expected_refresh
    if expected_refresh:
        assert fake.log == ["refresh", operation]
        assert client.tokens is not tokens
        assert not needs_refresh(client.tokens, now, skew)
    else:
        assert fake.log == [operation]
        assert client.tokens is tokens
