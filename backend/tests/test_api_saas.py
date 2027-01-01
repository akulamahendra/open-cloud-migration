"""``/api/v1/saas`` routes (task 28.4, Req 17.1-17.5).

Runs the real app against SQLite through :mod:`tests.api_harness`; the SaaS sync and the
offboarding provider steps are recorded by the fake dispatcher instead of a worker.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from ocm.auth.rbac import Role
from ocm.db import DEFAULT_TENANT_ID, JobKind
from ocm.db.models import JobStatus, MigrationJob
from ocm.db.saas import License, SaaSApp, SaaSAppSource, SaaSProvider
from tests.api_harness import API, OTHER_TENANT_ID, Env, build_env, create_connector


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    with build_env(tmp_path) as built:
        yield built


def _seed(env: Env, connector_id: str) -> None:
    now = datetime.now(UTC)
    conn = uuid.UUID(connector_id)
    with Session(env.engine) as session:
        session.add_all(
            [
                SaaSApp(
                    tenant_id=DEFAULT_TENANT_ID,
                    connector_id=conn,
                    provider=SaaSProvider.MICROSOFT,
                    app_id="app-zoom",
                    name="Zoom",
                    source=SaaSAppSource.OAUTH_GRANT,
                    users=3,
                    scopes_json=["User.Read"],
                ),
                SaaSApp(
                    tenant_id=DEFAULT_TENANT_ID,
                    connector_id=conn,
                    provider=SaaSProvider.MICROSOFT,
                    app_id="app-sf",
                    name="Salesforce",
                    source=SaaSAppSource.SSO,
                ),
            ]
        )
        for user, sku, age in (
            ("adele@contoso.com", "sku-e5", 3),
            ("alex@contoso.com", "sku-e3", 120),
            ("megan@contoso.com", "sku-e3", None),
            ("nestor@contoso.com", "sku-e3", 40),
        ):
            session.add(
                License(
                    tenant_id=DEFAULT_TENANT_ID,
                    connector_id=conn,
                    provider=SaaSProvider.MICROSOFT,
                    sku=sku,
                    sku_name={"sku-e3": "ENTERPRISEPACK", "sku-e5": "ENTERPRISEPREMIUM"}[sku],
                    user=user,
                    last_sign_in=None if age is None else now - timedelta(days=age),
                )
            )
        session.commit()


def test_sync_is_queued_for_a_tenant_connector(env: Env) -> None:
    admin = env.headers(Role.ADMIN)
    conn = create_connector(env, admin, "entra")
    response = env.client.post(
        f"{API}/saas/sync",
        json={"connector_id": conn["id"], "provider": "microsoft"},
        headers=admin,
    )
    assert response.status_code == 202, response.text
    assert response.json() == {
        "connector_id": conn["id"],
        "provider": "microsoft",
        "status": "queued",
    }
    assert env.dispatcher.saas_syncs == [(uuid.UUID(conn["id"]), "microsoft")]
    assert "saas.sync_requested" in env.audit_actions()

    theirs = env.headers(Role.ADMIN, tenant_id=OTHER_TENANT_ID)
    other = env.client.post(
        f"{API}/saas/sync", json={"connector_id": conn["id"], "provider": "google"}, headers=theirs
    )
    assert other.status_code == 404 and other.json()["code"] == "CONNECTOR_NOT_FOUND"
    env.dispatcher.fail = True
    down = env.client.post(
        f"{API}/saas/sync", json={"connector_id": conn["id"], "provider": "google"}, headers=admin
    )
    assert down.status_code == 503 and down.json()["code"] == "DISPATCH_UNAVAILABLE"
    operator = env.client.post(
        f"{API}/saas/sync",
        json={"connector_id": conn["id"], "provider": "google"},
        headers=env.headers(Role.OPERATOR),
    )
    assert operator.status_code == 403


def test_apps_licenses_prices_and_inactive_cost(env: Env) -> None:
    admin = env.headers(Role.ADMIN)
    conn = create_connector(env, admin, "entra")
    _seed(env, conn["id"])

    apps = env.client.get(f"{API}/saas/apps", headers=admin).json()
    assert apps["total"] == 2
    assert [(a["name"], a["source"], a["users"]) for a in apps["items"]] == [
        ("Zoom", "oauth_grant", 3),
        ("Salesforce", "sso", 0),
    ]
    assert env.client.get(f"{API}/saas/apps?provider=google", headers=admin).json()["total"] == 0

    every = env.client.get(f"{API}/saas/licenses", headers=admin).json()
    assert every["total"] == 4
    flags = {item["user"]: item["inactive"] for item in every["items"]}
    assert flags == {
        "adele@contoso.com": False,
        "alex@contoso.com": True,
        "megan@contoso.com": True,
        "nestor@contoso.com": False,
    }
    # A 30-day threshold also flags nestor (40 days).
    inactive_30 = env.client.get(
        f"{API}/saas/licenses?inactive=true&inactive_days=30", headers=admin
    ).json()
    assert {i["user"] for i in inactive_30["items"]} == {
        "alex@contoso.com",
        "megan@contoso.com",
        "nestor@contoso.com",
    }
    active = env.client.get(f"{API}/saas/licenses?inactive=false", headers=admin).json()
    assert {i["user"] for i in active["items"]} == {"adele@contoso.com", "nestor@contoso.com"}
    one = env.client.get(f"{API}/saas/licenses?user=Megan@Contoso.com", headers=admin).json()
    assert one["total"] == 1

    price = env.client.put(
        f"{API}/saas/prices",
        json={"provider": "microsoft", "sku": "sku-e3", "unit_price": "23.00"},
        headers=admin,
    )
    assert price.status_code == 200, price.text
    assert price.json() == {
        "provider": "microsoft",
        "sku": "sku-e3",
        "unit_price": 23.0,
        "licenses": 3,
    }
    missing = env.client.put(
        f"{API}/saas/prices",
        json={"provider": "google", "sku": "sku-e3", "unit_price": 1},
        headers=admin,
    )
    assert missing.status_code == 404 and missing.json()["code"] == "SKU_NOT_FOUND"
    negative = env.client.put(
        f"{API}/saas/prices",
        json={"provider": "microsoft", "sku": "sku-e3", "unit_price": -1},
        headers=admin,
    )
    assert negative.status_code == 422

    summary = env.client.get(f"{API}/saas/summary", headers=admin).json()
    assert summary["inactive_days"] == 90
    assert (summary["apps"], summary["licenses"], summary["inactive"]) == (2, 4, 2)
    assert summary["monthly_inactive_cost"] == 46.0 and summary["unpriced_inactive"] == 0
    assert summary["skus"][0] == {
        "provider": "microsoft",
        "sku": "sku-e3",
        "sku_name": "ENTERPRISEPACK",
        "unit_price": 23.0,
        "licenses": 3,
        "inactive": 2,
        "monthly_cost": 46.0,
    }
    wider = env.client.get(f"{API}/saas/summary?inactive_days=30", headers=admin).json()
    assert wider["monthly_inactive_cost"] == 69.0
    with Session(env.engine) as session:
        stored = {lic.unit_price for lic in session.query(License).filter_by(sku="sku-e3")}
        assert stored == {Decimal("23.00")}

    theirs = env.headers(Role.ADMIN, tenant_id=OTHER_TENANT_ID)
    assert env.client.get(f"{API}/saas/licenses", headers=theirs).json()["total"] == 0
    assert env.client.get(f"{API}/saas/summary", headers=theirs).json()["licenses"] == 0
    assert env.client.get(f"{API}/saas/apps", headers=env.headers(Role.VIEWER)).status_code == 403


def _plan(env: Env, headers: dict[str, str], **body: Any) -> Any:
    response = env.client.post(f"{API}/saas/offboarding", json=body, headers=headers)
    assert response.status_code == 201, response.text
    return response.json()


def test_offboarding_runs_only_after_confirmation(env: Env) -> None:
    admin = env.headers(Role.ADMIN)
    entra = create_connector(env, admin, "entra")
    src = create_connector(env, admin, "src-mail", type="exchange")
    dst = create_connector(env, admin, "dst-mail", type="gmail")
    plan = _plan(
        env,
        admin,
        connector_id=entra["id"],
        provider="microsoft",
        user="Megan@Contoso.com",
        transfer={"source_conn": src["id"], "dest_conn": dst["id"], "kind": "mail"},
    )
    assert plan["status"] == "planned" and plan["user"] == "megan@contoso.com"
    assert [(s["step"], s["status"]) for s in plan["steps"]] == [
        ("transfer", "planned"),
        ("remove_licenses", "planned"),
        ("suspend", "planned"),
    ]
    # Nothing has run: no job, no worker task.
    assert env.dispatcher.started == [] and env.dispatcher.offboardings == []
    with Session(env.engine) as session:
        assert session.query(MigrationJob).count() == 0

    refused = env.client.post(
        f"{API}/saas/offboarding/{plan['id']}/confirm", json={"confirm": False}, headers=admin
    )
    assert refused.status_code == 422
    assert (
        env.client.get(f"{API}/saas/offboarding/{plan['id']}", headers=admin).json()["status"]
        == "planned"
    )

    confirmed = env.client.post(
        f"{API}/saas/offboarding/{plan['id']}/confirm", json={"confirm": True}, headers=admin
    )
    assert confirmed.status_code == 202, confirmed.text
    body = confirmed.json()
    assert body["status"] == "running" and body["confirmed_by"] == plan["created_by"]
    assert body["steps"][0]["status"] == "started"
    job_id = uuid.UUID(body["transfer_job_id"])
    assert body["steps"][0]["job_id"] == str(job_id)
    assert env.dispatcher.kinds == [("start", job_id, JobKind.MAIL)]
    assert env.dispatcher.offboardings == [uuid.UUID(plan["id"])]
    with Session(env.engine) as session:
        job = session.get(MigrationJob, job_id)
        assert job is not None and job.status is JobStatus.ENUMERATING
        assert job.options_json["offboarding"]["user"] == "megan@contoso.com"
    actions = env.audit_actions()
    assert actions[-3:] == ["job.created", "job.run", "saas.offboarding_confirmed"]

    again = env.client.post(
        f"{API}/saas/offboarding/{plan['id']}/confirm", json={"confirm": True}, headers=admin
    )
    assert again.status_code == 409 and again.json()["code"] == "OFFBOARDING_NOT_PLANNED"
    listed = env.client.get(f"{API}/saas/offboarding?status=running", headers=admin).json()
    assert [p["id"] for p in listed["items"]] == [plan["id"]]


def test_offboarding_validation_permissions_and_dispatch_failure(env: Env) -> None:
    admin = env.headers(Role.ADMIN)
    entra = create_connector(env, admin, "entra")
    empty = env.client.post(
        f"{API}/saas/offboarding",
        json={
            "connector_id": entra["id"],
            "provider": "microsoft",
            "user": "a@contoso.com",
            "remove_licenses": False,
            "suspend": False,
        },
        headers=admin,
    )
    assert empty.status_code == 422 and empty.json()["code"] == "OFFBOARDING_EMPTY"
    bad_user = env.client.post(
        f"{API}/saas/offboarding",
        json={"connector_id": entra["id"], "provider": "microsoft", "user": "not-an-email"},
        headers=admin,
    )
    assert bad_user.status_code == 422
    operator = env.client.post(
        f"{API}/saas/offboarding",
        json={"connector_id": entra["id"], "provider": "microsoft", "user": "a@contoso.com"},
        headers=env.headers(Role.OPERATOR),
    )
    assert operator.status_code == 403

    plan = _plan(env, admin, connector_id=entra["id"], provider="microsoft", user="a@contoso.com")
    env.dispatcher.fail = True
    down = env.client.post(
        f"{API}/saas/offboarding/{plan['id']}/confirm", json={"confirm": True}, headers=admin
    )
    assert down.status_code == 503
    after = env.client.get(f"{API}/saas/offboarding/{plan['id']}", headers=admin).json()
    assert after["status"] == "planned" and after["confirmed_at"] is None
    env.dispatcher.fail = False
    ok = env.client.post(
        f"{API}/saas/offboarding/{plan['id']}/confirm", json={"confirm": True}, headers=admin
    )
    assert ok.status_code == 202 and ok.json()["transfer_job_id"] is None

    theirs = env.headers(Role.ADMIN, tenant_id=OTHER_TENANT_ID)
    hidden = env.client.get(f"{API}/saas/offboarding/{plan['id']}", headers=theirs)
    assert hidden.status_code == 404 and hidden.json()["code"] == "OFFBOARDING_NOT_FOUND"
