"""``/api/v1/jobs/{id}/mappings`` and ``/permissions`` (task 13.7; Req 5.2, 5.3, 5.5, 6.3)."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.orm import Session

from ocm.db import DEFAULT_TENANT_ID
from ocm.db.mapping import DirectoryKind, DirectoryRecord
from ocm.db.models import ItemStatus
from ocm.db.permissions import PermissionOutcome, PermissionRecord, PrincipalKind
from ocm.mapping.formats import identity_key
from tests.api_harness import API, Env, add_items, build_env, create_connector


@pytest.fixture
def env(tmp_path: Path) -> Iterator[Env]:
    with build_env(tmp_path) as built:
        yield built


def _job(env: Env, headers: dict[str, str], **options: Any) -> dict[str, Any]:
    src = create_connector(env, headers, f"src-{uuid.uuid4().hex[:6]}")
    dst = create_connector(env, headers, f"dst-{uuid.uuid4().hex[:6]}", type="onedrive")
    response = env.client.post(
        f"{API}/jobs",
        json={"source_conn": src["id"], "dest_conn": dst["id"], "options": options},
        headers=headers,
    )
    assert response.status_code == 201, response.text
    body: dict[str, Any] = response.json()
    return body


def _directory(env: Env, connector_id: str, *emails: str) -> None:
    with Session(env.engine) as session:
        for email in emails:
            session.add(
                DirectoryRecord(
                    tenant_id=DEFAULT_TENANT_ID,
                    connector_id=uuid.UUID(connector_id),
                    kind=DirectoryKind.USER,
                    principal_id=email,
                    email=email,
                    email_key=identity_key(email),
                )
            )
        session.commit()


def test_manual_mapping_and_gate(env: Env) -> None:
    h = env.headers()
    job = _job(env, h, permissions=True)
    base = f"{API}/jobs/{job['id']}/mappings"

    empty = env.client.get(base, headers=h).json()
    assert empty["items"] == [] and empty["gate"]["required"] is True
    assert empty["gate"]["ready"] is True

    put = env.client.put(
        base,
        json={"source_identity": " Ann@Src.Example ", "dest_identity": "ann@dst.example"},
        headers=h,
    )
    assert put.status_code == 200, put.text
    mapping = put.json()
    assert mapping["source_identity"] == "Ann@Src.Example"
    assert mapping["method"] == "manual" and mapping["confirmed"] is True
    assert mapping["valid"] is None

    listed = env.client.get(base, headers=h).json()
    assert listed["total"] == 1
    assert listed["gate"]["ready"] is False and listed["gate"]["unvalidated"] == 1

    bad = env.client.put(
        base, json={"source_identity": "no-at-sign", "dest_identity": "x@y"}, headers=h
    )
    assert bad.status_code == 422 and bad.json()["code"] == "INVALID_IDENTITY"

    assert env.client.delete(f"{base}/{mapping['id']}", headers=h).status_code == 204
    missing = env.client.delete(f"{base}/{mapping['id']}", headers=h)
    assert missing.status_code == 404 and missing.json()["code"] == "MAPPING_NOT_FOUND"
    assert env.client.get(base, headers=h).json()["total"] == 0


def test_validate_flags_missing_destination_accounts(env: Env) -> None:
    h = env.headers()
    job = _job(env, h, permissions=True)
    base = f"{API}/jobs/{job['id']}/mappings"
    for src, dst in (("a@src.example", "a@dst.example"), ("b@src.example", "gone@dst.example")):
        env.client.put(base, json={"source_identity": src, "dest_identity": dst}, headers=h)

    not_imported = env.client.post(f"{base}/validate", headers=h).json()
    assert not_imported["directory_imported"] is False and not_imported["unvalidated"] == 2

    _directory(env, job["dest_conn"], "A@dst.example")
    result = env.client.post(f"{base}/validate", headers=h).json()
    assert (result["valid"], result["invalid"], result["changed"]) == (1, 1, 2)

    items = {m["source_identity"]: m for m in env.client.get(base, headers=h).json()["items"]}
    assert items["a@src.example"]["valid"] is True
    assert items["b@src.example"]["valid"] is False
    assert items["b@src.example"]["invalid_reason"] == "DEST_NOT_FOUND"

    # A change re-validates at once (Req 5.3).
    fixed = env.client.put(
        base, json={"source_identity": "b@src.example", "dest_identity": "a@dst.example"}, headers=h
    ).json()
    assert fixed["valid"] is True


def test_auto_match_confirm_and_run_gate(env: Env) -> None:
    h = env.headers()
    job = _job(env, h, permissions=True)
    base = f"{API}/jobs/{job['id']}/mappings"
    _directory(env, job["source_conn"], "a@corp.example", "b@corp.example")
    _directory(env, job["dest_conn"], "A@corp.example")
    add_items(env, job["id"], [ItemStatus.PENDING], owner_source_user="a@corp.example")

    matched = env.client.post(f"{base}/auto-match", headers=h).json()
    assert matched == {"created": 1, "updated": 0, "unchanged": 0, "kept_explicit": 0}
    (mapping,) = env.client.get(base, headers=h).json()["items"]
    assert mapping["method"] == "auto_email" and mapping["confirmed"] is False
    assert mapping["valid"] is True

    blocked = env.client.post(f"{API}/jobs/{job['id']}/run", headers=h)
    assert blocked.status_code == 409, blocked.text
    body = blocked.json()
    assert body["code"] == "MAPPINGS_NOT_READY"
    assert body["details"]["unconfirmed"] == 1 and body["details"]["blocked_owners"] == 1
    assert env.dispatcher.started == []

    confirmed = env.client.post(f"{base}/confirm", json={"all": True}, headers=h).json()
    assert confirmed["gate"]["ready"] is True
    assert confirmed["items"][0]["confirmed"] is True

    started = env.client.post(f"{API}/jobs/{job['id']}/run", headers=h)
    assert started.status_code == 200, started.text
    assert env.dispatcher.started == [uuid.UUID(job["id"])]


def test_csv_import_and_export(env: Env) -> None:
    h = env.headers()
    job = _job(env, h)
    base = f"{API}/jobs/{job['id']}/mappings"
    csv = (
        "source_identity,dest_identity,confirmed\r\n"
        "b@src.example,b@dst.example,false\r\n"
        "a@src.example,a@dst.example,true\r\n"
    )
    imported = env.client.post(f"{base}/import", json={"csv": csv}, headers=h)
    assert imported.status_code == 200, imported.text
    assert imported.json() == {"created": 2, "updated": 0, "unchanged": 0}

    exported = env.client.get(f"{base}/export", headers=h)
    assert exported.status_code == 200
    assert exported.headers["content-type"].startswith("text/csv")
    assert "attachment" in exported.headers["content-disposition"]
    again = env.client.post(f"{base}/import", json={"csv": exported.text}, headers=h).json()
    assert again == {"created": 0, "updated": 0, "unchanged": 2}

    bad = env.client.post(
        f"{base}/import", json={"csv": "source_identity,dest_identity\r\nnope,\r\n"}, headers=h
    )
    assert bad.status_code == 422
    assert bad.json()["code"] == "MAPPING_CSV_INVALID"
    assert bad.json()["details"]["errors"][0]["line"] == 2
    assert env.client.get(base, headers=h).json()["total"] == 2


def test_permission_report(env: Env) -> None:
    h = env.headers()
    job = _job(env, h, permissions=True)
    (item_id,) = add_items(env, job["id"], [ItemStatus.DONE])
    with Session(env.engine) as session:
        for principal, outcome in (
            ("a@x.example", PermissionOutcome.APPLIED),
            ("guest@other.example", PermissionOutcome.SKIPPED_EXTERNAL),
        ):
            session.add(
                PermissionRecord(
                    tenant_id=DEFAULT_TENANT_ID,
                    job_id=uuid.UUID(job["id"]),
                    item_id=item_id,
                    principal=principal,
                    principal_type=PrincipalKind.USER,
                    source_role="writer",
                    dest_role="write" if outcome is PermissionOutcome.APPLIED else None,
                    outcome=outcome,
                )
            )
        session.commit()
    url = f"{API}/jobs/{job['id']}/permissions"
    page = env.client.get(url, headers=h).json()
    assert page["total"] == 2
    skipped = env.client.get(f"{url}?outcome=skipped_external", headers=h).json()
    assert [r["principal"] for r in skipped["items"]] == ["guest@other.example"]
    assert "applied_id" not in skipped["items"][0]
