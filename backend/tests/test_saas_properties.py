"""Property 34: Inactive licenses and cost (task 28.3).

For any license set, threshold, and prices, a license is flagged inactive exactly when it
has no sign-in within the threshold, and the reported monthly cost equals the sum of prices
of inactive licenses.

**Validates: Requirements 17.3, 17.5**

Checked on the pure rule (:mod:`ocm.saas.licenses`), on what a sync stores
(:func:`ocm.saas.service.store_inventory`), and on the ``/saas/summary`` and
``/saas/licenses`` responses.
"""

from __future__ import annotations

import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.auth.rbac import Role
from ocm.db import DEFAULT_TENANT_ID, ConnectorInstance
from ocm.db.saas import License, SaaSProvider
from ocm.saas.licenses import DEFAULT_INACTIVE_DAYS, is_inactive, summarize
from ocm.saas.readers import LicenseAssignment, SaaSInventory
from ocm.saas.service import set_price, store_inventory
from tests.api_harness import API, build_env
from tests.engine_harness import memory_engine

NOW = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


@dataclass(frozen=True)
class _Lic:
    last_sign_in: datetime | None
    unit_price: Decimal | None


ages = st.one_of(st.none(), st.integers(min_value=0, max_value=400 * 24 * 3600))
prices = st.one_of(st.none(), st.decimals(min_value=0, max_value=500, places=2, allow_nan=False))
thresholds = st.integers(min_value=1, max_value=365)


def _sign_in(age_seconds: int | None) -> datetime | None:
    return None if age_seconds is None else NOW - timedelta(seconds=age_seconds)


@given(
    licenses=st.lists(st.tuples(ages, prices), max_size=40),
    days=thresholds,
)
def test_flag_and_cost_match_the_definition(
    licenses: list[tuple[int | None, Decimal | None]], days: int
) -> None:
    rows = [_Lic(_sign_in(age), price) for age, price in licenses]
    limit = timedelta(days=days)
    expected = [r.last_sign_in is None or NOW - r.last_sign_in > limit for r in rows]
    assert [is_inactive(r.last_sign_in, NOW, days) for r in rows] == expected
    summary = summarize(rows, NOW, days)
    assert summary.total == len(rows)
    assert summary.inactive == sum(expected)
    assert summary.monthly_cost == sum(
        (r.unit_price for r, flag in zip(rows, expected, strict=True) if flag and r.unit_price),
        Decimal(0),
    )
    assert summary.unpriced == sum(
        1 for r, flag in zip(rows, expected, strict=True) if flag and r.unit_price is None
    )


def test_boundary_and_default() -> None:
    assert DEFAULT_INACTIVE_DAYS == 90
    assert not is_inactive(NOW - timedelta(days=90), NOW, 90)
    assert is_inactive(NOW - timedelta(days=90, microseconds=1), NOW, 90)
    assert is_inactive(None, NOW, 90)
    naive = (NOW - timedelta(days=10)).replace(tzinfo=None)
    assert not is_inactive(naive, NOW, 90)


@settings(max_examples=40, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    users=st.lists(st.tuples(ages, st.sampled_from(["E3", "E5", "F1"])), max_size=15),
    sku_prices=st.fixed_dictionaries({"E3": prices, "E5": prices, "F1": prices}),
    days=thresholds,
)
def test_sync_stores_the_flag_and_keeps_prices(
    users: list[tuple[int | None, str]], sku_prices: dict[str, Decimal | None], days: int
) -> None:
    engine = memory_engine()
    try:
        with Session(engine) as session:
            conn = ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name="entra", type="entra")
            session.add(conn)
            session.flush()
            inventory = SaaSInventory(
                SaaSProvider.MICROSOFT,
                licenses=[
                    LicenseAssignment(f"u{n}@contoso.com", sku, sku, _sign_in(age))
                    for n, (age, sku) in enumerate(users)
                ],
            )
            store_inventory(session, conn, inventory, NOW, days)
            for sku, price in sku_prices.items():
                set_price(session, DEFAULT_TENANT_ID, SaaSProvider.MICROSOFT, sku, price)
            # A second sync keeps the entered prices and recomputes the flags.
            result = store_inventory(session, conn, inventory, NOW, days)
            session.commit()
            stored = list(session.scalars(select(License).order_by(License.user)))
            expected_flags = {
                f"u{n}@contoso.com": is_inactive(_sign_in(age), NOW, days)
                for n, (age, _) in enumerate(users)
            }
            assert {row.user: row.inactive for row in stored} == expected_flags
            assert result.inactive == sum(expected_flags.values())
            for row in stored:
                assert row.unit_price == sku_prices[row.sku]
            expected_cost = sum(
                (
                    price
                    for age, sku in users
                    if is_inactive(_sign_in(age), NOW, days)
                    and (price := sku_prices[sku]) is not None
                ),
                Decimal(0),
            )
            assert summarize(stored, NOW, days).monthly_cost == expected_cost
    finally:
        engine.dispose()


@settings(max_examples=8, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    licenses=st.lists(
        st.tuples(ages, st.decimals(min_value=0, max_value=99, places=2)), min_size=1, max_size=8
    ),
    days=thresholds,
)
def test_summary_endpoint_reports_the_inactive_cost(
    licenses: list[tuple[int | None, Decimal]], days: int
) -> None:
    with tempfile.TemporaryDirectory() as tmp, build_env(Path(tmp)) as env:
        now = datetime.now(UTC)
        with Session(env.engine) as session:
            conn = ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name="g", type="google_admin")
            session.add(conn)
            session.flush()
            for n, (age, price) in enumerate(licenses):
                session.add(
                    License(
                        tenant_id=DEFAULT_TENANT_ID,
                        connector_id=conn.id,
                        provider=SaaSProvider.GOOGLE,
                        sku=f"sku-{n}",
                        user=f"u{n}@example.com",
                        last_sign_in=None if age is None else now - timedelta(seconds=age),
                        unit_price=price,
                    )
                )
            session.commit()
        headers = env.headers(Role.ADMIN)
        response = env.client.get(f"{API}/saas/summary?inactive_days={days}", headers=headers)
        assert response.status_code == 200, response.text
        body = response.json()
        # The request runs a moment after ``now``: skip ages within a second of the cutoff.
        cutoff = timedelta(days=days).total_seconds()
        if any(age is not None and abs(age - cutoff) < 5 for age, _ in licenses):
            return
        flagged = [age is None or age > cutoff for age, _ in licenses]
        assert body["inactive"] == sum(flagged)
        expected = sum((p for (_, p), f in zip(licenses, flagged, strict=True) if f), Decimal(0))
        assert Decimal(str(body["monthly_inactive_cost"])) == expected
        listed = env.client.get(
            f"{API}/saas/licenses?inactive=true&inactive_days={days}&limit=200", headers=headers
        ).json()
        assert listed["total"] == sum(flagged)
        assert all(item["inactive"] for item in listed["items"])
