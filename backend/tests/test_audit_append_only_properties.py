"""Property 27: Audit log is complete and append-only (Req 12.4, 12.5, 23.5, 24.6).

For any sequence of administrative actions and job state changes, each accepted one writes
exactly one Audit_Log entry attributed to its actor, a refused one writes none, any update
or delete of an entry is rejected, and the hash chain verifies. (Automatic remediations,
Assistant_Actions, and AI requests arrive in later phases and use the same writer.)

The database-level trigger and grant are checked against PostgreSQL in
``test_db_schema.py::test_postgres_rejects_audit_update_delete_and_truncate``.
"""

from __future__ import annotations

import tempfile
import uuid
from pathlib import Path
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.audit import AuditLogAppendOnlyError, verify_chain
from ocm.auth.rbac import Role
from ocm.db import DEFAULT_TENANT_ID, AuditEntry
from tests.api_harness import API, Env, build_env

OPS = (
    "connector",
    "job",
    "run",
    "pause",
    "resume",
    "cancel",
    "assessment",
    "validation",
    "estimate",
    "residency_on",
    "residency_off",
    "audit_export",
)


def _count(env: Env) -> int:
    with Session(env.engine) as session:
        return len(session.scalars(select(AuditEntry.id)).all())


def _apply(env: Env, h: dict[str, str], op: str, state: dict[str, Any]) -> Any:
    c = env.client
    job = state.get("job")
    if op == "connector":
        return c.post(
            f"{API}/connectors",
            json={"name": f"c-{uuid.uuid4().hex[:8]}", "type": "box"},
            headers=h,
        )
    if op == "job":
        conns = [
            c.post(
                f"{API}/connectors",
                json={"name": f"j-{uuid.uuid4().hex[:8]}", "type": "box"},
                headers=h,
            ).json()["id"]
            for _ in range(2)
        ]
        state["extra"] = 2  # the two connector.created entries
        response = c.post(
            f"{API}/jobs", json={"source_conn": conns[0], "dest_conn": conns[1]}, headers=h
        )
        state["job"] = response.json()["id"]
        return response
    if op in ("residency_on", "residency_off"):
        body = {
            "enabled": op == "residency_on",
            "allowed_regions": ["eu"] if op == "residency_on" else [],
        }
        return c.put(f"{API}/residency", json=body, headers=h)
    if op == "audit_export":
        return c.get(f"{API}/audit/export", headers=h)
    if job is None:
        return None
    if op in ("run", "pause", "resume", "cancel", "assessment"):
        return c.post(f"{API}/jobs/{job}/{op}", headers=h)
    if op == "validation":
        return c.post(f"{API}/jobs/{job}/validation", json={}, headers=h)
    return c.post(f"{API}/jobs/{job}/estimate", json={}, headers=h)


@settings(
    max_examples=15,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture, HealthCheck.too_slow],
)
@given(ops=st.lists(st.sampled_from(OPS), min_size=1, max_size=10), workers=st.booleans())
def test_every_accepted_action_writes_exactly_one_entry(ops: list[str], workers: bool) -> None:
    with tempfile.TemporaryDirectory() as tmp, build_env(Path(tmp)) as env:
        if workers:
            env.workers.available = {"eu"}
        h = env.headers(Role.ADMIN)
        state: dict[str, Any] = {}
        for op in ops:
            before = _count(env)
            state["extra"] = 0
            response = _apply(env, h, op, state)
            after = _count(env)
            if response is None:
                assert after == before
                continue
            accepted = response.status_code < 300
            # A run refused by residency is audited (job.blocked_residency, Req 14.1).
            blocked = response.status_code == 409 and response.json()["code"] == "RESIDENCY_BLOCKED"
            expected = state["extra"] + (1 if accepted or blocked else 0)
            assert after - before == expected, (op, response.status_code, response.text)
        with Session(env.engine) as session:
            assert verify_chain(session, DEFAULT_TENANT_ID).ok
            entries = session.scalars(select(AuditEntry)).all()
            assert all(e.actor for e in entries)


def test_orm_update_and_delete_of_an_entry_are_rejected(tmp_path: Path) -> None:
    with build_env(tmp_path) as env:
        env.headers(Role.ADMIN)  # user.created
        with Session(env.engine) as session:
            entry = session.scalars(select(AuditEntry)).first()
            assert entry is not None
            entry.actor = "tampered"
            with pytest.raises(AuditLogAppendOnlyError):
                session.flush()
            session.rollback()
            session.delete(session.scalars(select(AuditEntry)).first())
            with pytest.raises(AuditLogAppendOnlyError):
                session.flush()
            session.rollback()
            assert verify_chain(session).ok


def test_the_api_has_no_route_that_changes_an_entry(tmp_path: Path) -> None:
    with build_env(tmp_path) as env:
        for path, item in env.app.openapi()["paths"].items():
            if path.startswith(f"{API}/audit"):
                assert set(item) == {"get"}, path
