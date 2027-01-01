"""Chat_Assistant (tasks 35.2, 35.3).

- Property 46: Chat_Assistant respects role and confirmation (Req 24.1, 24.3, 24.4).
- Unit test of the Assistant_Action set and its routes (Req 24.2).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from typing import Any, cast

from hypothesis import given, settings
from hypothesis import strategies as st
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from ocm.ai.gateway import AIGateway, AIResponse
from ocm.assistant.actions import ACTIONS, CONFIRM_REQUIRED
from ocm.assistant.service import ApiResponse, ChatAssistant, _Selection
from ocm.auth.rbac import Permission
from ocm.auth.registry import route_access_table
from ocm.db import DEFAULT_TENANT_ID, AuditEntry, Base, Tenant
from ocm.main import create_app

REQUIRED_ACTIONS = {
    "create_plan_draft",
    "list_jobs",
    "get_job_status",
    "pause_job",
    "resume_job",
    "generate_report",
    "run_assessment",
    "apply_plan",
    "cancel_job",
    "rollback_batch",
}


@dataclass(frozen=True)
class Admin:
    email: str
    tenant_id: uuid.UUID
    permissions: frozenset[Permission]


@dataclass
class FakeGateway:
    selection: dict[str, Any]
    payloads: list[dict[str, Any]] = field(default_factory=list)

    def send(self, task: Any, payload: Mapping[str, Any], actor: Any) -> AIResponse[_Selection]:
        self.payloads.append(dict(payload))
        return AIResponse(_Selection.model_validate(self.selection), "fake", [], [])


@dataclass
class Recorder:
    calls: list[tuple[str, str, str, Any]] = field(default_factory=list)

    def __call__(
        self,
        method: str,
        path: str,
        token: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
    ) -> ApiResponse:
        self.calls.append((method, path, token, json))
        return ApiResponse(200, {"ok": True})


def _session() -> Iterator[Session]:
    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Tenant(id=DEFAULT_TENANT_ID, name="Default", slug="default"))
        session.commit()
        yield session
    engine.dispose()


def _params(name: str) -> dict[str, Any]:
    schema = ACTIONS[name].params_schema
    return {
        f: str(uuid.UUID(int=n + 1)) for n, f in enumerate(schema.model_fields) if f.endswith("_id")
    }


@settings(max_examples=150, deadline=None)
@given(
    st.sampled_from([*sorted(ACTIONS), "drop_database", "delete_tenant"]),
    st.sets(st.sampled_from(list(Permission))),
    st.booleans(),
    st.booleans(),
)
def test_property_46_role_and_confirmation(
    name: str, permissions: set[Permission], confirm: bool, bad_params: bool
) -> None:
    """Feature: open-cloud-migration, Property 46: Chat_Assistant respects role and
    confirmation."""
    for session in _session():
        known = name in ACTIONS
        params = _params(name) if known else {}
        if bad_params and known:
            params = {**params, "unexpected": 1}
        gateway = FakeGateway({"action": name, "params": params})
        caller = Recorder()
        admin = Admin("admin@example.com", DEFAULT_TENANT_ID, frozenset(permissions))
        assistant = ChatAssistant(session, cast(AIGateway, gateway), caller)
        if confirm:
            result = assistant.handle(admin, "tok", None, confirm=(name, params))
        else:
            result = assistant.handle(admin, "tok", "please do it")

        action = ACTIONS.get(name)
        allowed = action is not None and action.required_permission in permissions
        confirmed = action is not None and (not action.requires_confirmation or confirm)
        should_run = allowed and confirmed and not bad_params
        assert bool(caller.calls) == should_run, result
        if should_run:
            assert result.status == "executed"
            assert caller.calls[0][2] == "tok"  # the requester's own token
        elif not known:
            assert result.status == "declined" and result.reason == "unknown_action"
        elif bad_params:
            assert result.status == "declined" and result.reason == "invalid_params"
        elif not allowed:
            assert result.status == "declined" and result.reason == "forbidden_role"
        else:
            assert result.status == "confirmation_required"
            assert result.action == name and result.params == params
        # The LLM is asked only for a message, never for a confirmation.
        assert len(gateway.payloads) == (0 if confirm else 1)
        audit = session.scalars(select(AuditEntry)).all()
        assert [e.action for e in audit] == ["assistant.action"]
        assert audit[0].actor == admin.email and audit[0].details_json["outcome"] == result.status


def test_payload_holds_chat_text_and_the_catalog_only() -> None:
    for session in _session():
        gateway = FakeGateway({"action": None, "reply": "no"})
        admin = Admin("a@example.com", DEFAULT_TENANT_ID, frozenset(Permission))
        ChatAssistant(session, cast(AIGateway, gateway), Recorder()).handle(
            admin, "tok", "hello", [("user", "earlier"), ("assistant", "reply")]
        )
        payload = gateway.payloads[0]
        assert set(payload) == {"message", "history", "actions"}
        assert payload["history"] == [
            {"role": "user", "message": "earlier"},
            {"role": "assistant", "message": "reply"},
        ]


def test_action_set_matches_the_routes_and_their_permissions() -> None:
    """Task 35.3: the registry covers Req 24.2 and each action names an existing route
    with the permission that route declares."""
    assert set(ACTIONS) == REQUIRED_ACTIONS
    assert {"apply_plan", "cancel_job", "rollback_batch"} == CONFIRM_REQUIRED
    table = {
        (method, access.path): access.permissions
        for access in route_access_table(create_app())
        for method in access.methods
    }
    for action in ACTIONS.values():
        route = (action.http_method, "/api/v1" + action.path)
        assert route in table, route
        assert table[route] == frozenset({action.required_permission}), action.name
