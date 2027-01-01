"""Integration tests: the SaaS_Manager readers replay recorded scenarios (task 28.5, Req 17).

Each scenario runs one reader against a cassette in ``tests/cassettes/phase9``, authored
from the providers' documented API responses (see each file's header):

* Microsoft Entra ID (Req 17.1, 17.2): paged ``servicePrincipals`` (SAML and OIDC apps),
  paged ``users`` with ``assignedLicenses`` and ``signInActivity``,
  ``oauth2PermissionGrants`` (tenant-wide and per-user consent), ``subscribedSkus``; then
  offboarding (Req 17.4): ``assignLicense`` with ``removeLicenses`` and
  ``accountEnabled=false``.
* Google Workspace (Req 17.1, 17.2): paged Directory ``users`` with ``lastLoginTime``, each
  user's OAuth ``tokens``, Reports API ``saml`` sign-ins, License Manager assignments; then
  offboarding: the license ``DELETE`` and ``suspended=true``.

The sync and offboarding run through :func:`ocm.saas.tasks.run_sync` and
:func:`ocm.saas.tasks.run_offboarding` on SQLite, so what is stored (inactive flags with
the 90-day default, kept prices, removed licenses, step outcomes, audit entries) is checked
too. Replay is strict (``tests/cassette.py``): an unexpected request or an unplayed
interaction fails the test.

Record mode (skipped by default) runs the read-only part of each scenario against a live
tenant and writes a scrubbed cassette to ``tests/cassettes/phase9/recorded/``. It needs
``OCM_VCR_RECORD=1`` and ``OCM_VCR_ENTRA_TOKEN`` or ``OCM_VCR_GOOGLE_TOKEN`` (an admin access
token) plus ``OCM_VCR_GOOGLE_CUSTOMER_ID``::

    pytest -m integration tests/test_saas_cassettes.py -k record
"""

from __future__ import annotations

import asyncio
import copy
import os
from collections.abc import Callable
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, Final

import httpx
import pytest
from sqlalchemy import Engine, select
from sqlalchemy.orm import Session

from ocm.db import DEFAULT_TENANT_ID, AuditEntry, ConnectorInstance
from ocm.db.saas import (
    License,
    OffboardingPlan,
    OffboardingStatus,
    SaaSApp,
    SaaSAppSource,
    SaaSProvider,
)
from ocm.saas.licenses import DEFAULT_INACTIVE_DAYS
from ocm.saas.readers import GoogleSaaSReader, GraphSaaSReader, SaaSAdmin
from ocm.saas.service import plan_steps, set_price
from ocm.saas.tasks import run_offboarding, run_sync
from tests.engine_harness import memory_engine

from .cassette import (
    ACCESS_TOKEN,
    CASSETTE_DIR,
    Cassette,
    RecordingTransport,
    ReplayTransport,
    dump_cassette,
    load_cassette,
    record_mode,
)

pytestmark = pytest.mark.integration

PHASE9_DIR: Final = CASSETTE_DIR / "phase9"
RECORDED_DIR: Final = PHASE9_DIR / "recorded"
NOW: Final = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)


def _replay(name: str, cassette: Cassette | None = None) -> ReplayTransport:
    return ReplayTransport(cassette or load_cassette(PHASE9_DIR / f"{name}.yaml"), name)


def _setup(engine: Engine, provider: SaaSProvider) -> ConnectorInstance:
    with Session(engine, expire_on_commit=False) as session:
        conn = ConnectorInstance(
            tenant_id=DEFAULT_TENANT_ID, name=f"{provider.value}-admin", type="saas_admin"
        )
        session.add(conn)
        session.commit()
        return conn


def _factory(admin: SaaSAdmin) -> Callable[..., Any]:
    async def build(_session: Session, _conn: ConnectorInstance, _p: SaaSProvider) -> SaaSAdmin:
        return admin

    return build


def _plan(engine: Engine, conn: ConnectorInstance, provider: SaaSProvider, user: str) -> Any:
    with Session(engine, expire_on_commit=False) as session:
        plan = OffboardingPlan(
            tenant_id=DEFAULT_TENANT_ID,
            connector_id=conn.id,
            provider=provider,
            user=user,
            status=OffboardingStatus.RUNNING,  # confirmed through the API
            steps_json=plan_steps(transfer=None, remove_licenses=True, suspend=True),
            created_by="admin@example.com",
        )
        session.add(plan)
        session.commit()
        return plan.id


def _sync(engine: Engine, conn: ConnectorInstance, admin: SaaSAdmin) -> Any:
    return asyncio.run(
        run_sync(
            conn.id,
            admin.provider,
            lambda: Session(engine, expire_on_commit=False),
            _factory(admin),
            days=DEFAULT_INACTIVE_DAYS,
            clock=lambda: NOW,
        )
    )


def _offboard(engine: Engine, plan_id: Any, admin: SaaSAdmin) -> OffboardingPlan:
    return asyncio.run(
        run_offboarding(
            plan_id,
            lambda: Session(engine, expire_on_commit=False),
            _factory(admin),
            clock=lambda: NOW,
        )
    )


def _apps(engine: Engine) -> list[tuple[str, str, SaaSAppSource, int, list[str]]]:
    with Session(engine) as session:
        rows = session.scalars(select(SaaSApp).order_by(SaaSApp.source, SaaSApp.name))
        return [(a.app_id, a.name, a.source, a.users, a.scopes_json) for a in rows]


def _licenses(engine: Engine) -> dict[tuple[str, str], tuple[str | None, bool]]:
    with Session(engine) as session:
        return {
            (lic.user, lic.sku): (lic.sku_name, lic.inactive)
            for lic in session.scalars(select(License))
        }


def _audit(engine: Engine) -> list[str]:
    with Session(engine) as session:
        return [a.action for a in session.scalars(select(AuditEntry).order_by(AuditEntry.id))]


def test_entra_cassette_replay() -> None:
    engine = memory_engine()
    transport = _replay("entra")
    reader = GraphSaaSReader(ACCESS_TOKEN, page_size=2, transport=transport)
    conn = _setup(engine, SaaSProvider.MICROSOFT)
    result = _sync(engine, conn, reader)
    assert (result.apps, result.licenses, result.inactive) == (4, 3, 2)
    assert _apps(engine) == [
        ("app-notes", "Contoso Notes", SaaSAppSource.OAUTH_GRANT, 3, ["Mail.Read", "User.Read"]),
        ("app-zoom", "Zoom", SaaSAppSource.OAUTH_GRANT, 1, ["Calendars.ReadWrite", "User.Read"]),
        ("app-salesforce", "Salesforce", SaaSAppSource.SSO, 0, []),
        ("app-zoom", "Zoom", SaaSAppSource.SSO, 0, []),
    ]
    # alex's latest sign-in (non-interactive, 2026-01-10) is older than 90 days.
    assert _licenses(engine) == {
        ("adele@contoso.com", "sku-e5"): ("ENTERPRISEPREMIUM", False),
        ("alex@contoso.com", "sku-e3"): ("ENTERPRISEPACK", True),
        ("megan@contoso.com", "sku-e3"): ("ENTERPRISEPACK", True),
    }
    with Session(engine) as session:
        adele = session.scalars(select(License).where(License.user == "adele@contoso.com")).one()
        assert adele.last_sign_in is not None
        assert adele.last_sign_in.replace(tzinfo=UTC) == datetime(2026, 5, 29, 10, tzinfo=UTC)

    plan_id = _offboard(
        engine,
        _plan(engine, conn, SaaSProvider.MICROSOFT, "megan@contoso.com"),
        GraphSaaSReader(ACCESS_TOKEN, transport=transport),
    ).id
    transport.verify()
    with Session(engine) as session:
        plan = session.get(OffboardingPlan, plan_id)
        assert plan is not None and plan.status is OffboardingStatus.COMPLETED
        assert [(s["step"], s["status"]) for s in plan.steps_json] == [
            ("remove_licenses", "done"),
            ("suspend", "done"),
        ]
        assert plan.steps_json[0]["removed"] == ["sku-e3"]
    assert ("megan@contoso.com", "sku-e3") not in _licenses(engine)
    assert _audit(engine) == ["saas.synced", "saas.offboarding_finished"]
    engine.dispose()


def test_google_workspace_cassette_replay() -> None:
    engine = memory_engine()
    transport = _replay("google_workspace")
    reader = GoogleSaaSReader(
        ACCESS_TOKEN, customer_id="example.com", page_size=2, transport=transport
    )
    conn = _setup(engine, SaaSProvider.GOOGLE)
    with Session(engine) as session:
        # A price entered before this sync (on an earlier connector's licenses) is kept.
        other = ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name="old", type="saas_admin")
        session.add(other)
        session.flush()
        session.add(
            License(
                tenant_id=DEFAULT_TENANT_ID,
                connector_id=other.id,
                provider=SaaSProvider.GOOGLE,
                sku="1010020027",
                user="old@example.com",
                unit_price=Decimal("7.20"),
            )
        )
        session.commit()
    result = _sync(engine, conn, reader)
    assert (result.apps, result.licenses, result.inactive) == (3, 3, 2)
    assert _apps(engine) == [
        (
            "123.apps.googleusercontent.com",
            "Slack",
            SaaSAppSource.OAUTH_GRANT,
            2,
            [
                "https://www.googleapis.com/auth/drive.readonly",
                "https://www.googleapis.com/auth/userinfo.email",
                "openid",
            ],
        ),
        (
            "456.apps.googleusercontent.com",
            "Zoom",
            SaaSAppSource.OAUTH_GRANT,
            1,
            ["https://www.googleapis.com/auth/calendar"],
        ),
        ("Salesforce", "Salesforce", SaaSAppSource.SSO, 2, []),
    ]
    licenses = _licenses(engine)
    assert licenses[("ann@example.com", "1010020027")] == (
        "Google Workspace Business Starter",
        False,
    )
    assert licenses[("bob@example.com", "1010020027")][1] is True  # never signed in
    assert licenses[("cara@example.com", "1010020028")][1] is True  # 2025-12-01
    with Session(engine) as session:
        prices = {
            (lic.user, lic.unit_price)
            for lic in session.scalars(select(License).where(License.connector_id == conn.id))
        }
        assert prices == {
            ("ann@example.com", Decimal("7.20")),
            ("bob@example.com", Decimal("7.20")),
            ("cara@example.com", None),
        }
        assert set_price(session, DEFAULT_TENANT_ID, SaaSProvider.GOOGLE, "1010020028", None) == 1

    plan = _offboard(
        engine,
        _plan(engine, conn, SaaSProvider.GOOGLE, "bob@example.com"),
        GoogleSaaSReader(ACCESS_TOKEN, customer_id="example.com", transport=transport),
    )
    transport.verify()
    assert plan.status is OffboardingStatus.COMPLETED
    assert ("bob@example.com", "1010020027") not in _licenses(engine)
    engine.dispose()


def test_failed_step_stops_the_plan() -> None:
    cassette = load_cassette(PHASE9_DIR / "entra.yaml")
    failing = copy.deepcopy(cassette)
    failing.interactions = failing.interactions[6:7]
    failing.interactions[0]["response"] = {"status": 403, "json": {"error": {"code": "Denied"}}}
    transport = _replay("entra", failing)
    engine = memory_engine()
    conn = _setup(engine, SaaSProvider.MICROSOFT)
    with Session(engine) as session:
        session.add(
            License(
                tenant_id=DEFAULT_TENANT_ID,
                connector_id=conn.id,
                provider=SaaSProvider.MICROSOFT,
                sku="sku-e3",
                user="megan@contoso.com",
            )
        )
        session.commit()
    plan = _offboard(
        engine,
        _plan(engine, conn, SaaSProvider.MICROSOFT, "megan@contoso.com"),
        GraphSaaSReader(ACCESS_TOKEN, transport=transport),
    )
    transport.verify()  # the suspension was never attempted
    assert plan.status is OffboardingStatus.FAILED
    assert [(s["step"], s["status"]) for s in plan.steps_json] == [
        ("remove_licenses", "failed"),
        ("suspend", "skipped"),
    ]
    assert plan.error == "remove_licenses: HTTP 403"
    assert ("megan@contoso.com", "sku-e3") in _licenses(engine)
    engine.dispose()


def test_a_reader_error_leaves_the_stored_inventory() -> None:
    cassette = load_cassette(PHASE9_DIR / "entra.yaml")
    broken = copy.deepcopy(cassette)
    broken.interactions = broken.interactions[:1]
    broken.interactions[0]["response"] = {"status": 401}
    engine = memory_engine()
    conn = _setup(engine, SaaSProvider.MICROSOFT)
    transport = _replay("entra", broken)
    with pytest.raises(Exception, match="returned 401"):
        _sync(engine, conn, GraphSaaSReader(ACCESS_TOKEN, page_size=2, transport=transport))
    transport.verify()
    assert _apps(engine) == [] and _audit(engine) == []
    engine.dispose()


@pytest.mark.skipif(not record_mode(), reason="record mode needs OCM_VCR_RECORD=1")
@pytest.mark.parametrize("provider", ["entra", "google_workspace"])
def test_record_read_scenario(provider: str) -> None:
    token = os.environ.get(
        "OCM_VCR_ENTRA_TOKEN" if provider == "entra" else "OCM_VCR_GOOGLE_TOKEN", ""
    )
    if not token:
        pytest.skip("no access token for record mode")
    transport = RecordingTransport(httpx.AsyncHTTPTransport())
    reader: SaaSAdmin
    if provider == "entra":
        reader = GraphSaaSReader(token, page_size=2, transport=transport)
        params = {"page_size": "2"}
    else:
        customer = os.environ["OCM_VCR_GOOGLE_CUSTOMER_ID"]
        reader = GoogleSaaSReader(token, customer_id=customer, page_size=2, transport=transport)
        params = {"customer_id": customer, "page_size": "2"}

    async def run() -> None:
        try:
            await reader.read()
        finally:
            await reader.aclose()

    asyncio.run(run())
    RECORDED_DIR.mkdir(parents=True, exist_ok=True)
    recorded = transport.cassette(f"recorded {provider} read", params)
    (RECORDED_DIR / f"{provider}.yaml").write_text(dump_cassette(recorded), encoding="utf-8")
