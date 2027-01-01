"""``/api/v1/assistant``: the Chat_Assistant (Req 24).

* ``GET /assistant/actions`` lists the Assistant_Actions and whether the caller's role
  permits each.
* ``POST /assistant/chat`` takes a message (and recent history), lets the LLM_Provider pick
  an Assistant_Action through the AI_Gateway, and runs it by calling the REST API with the
  caller's own token. Apply, cancel and rollback return ``confirmation_required``; the
  client sends the action back as ``confirm`` to run it. Without a reachable provider a
  message answers ``503 AI_UNAVAILABLE``; confirmations need no provider.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from ocm.ai.gateway import AIGateway
from ocm.ai.router import LLMRouter, ProviderFactory
from ocm.api.ai import FactoryDep, _store
from ocm.api.automation_schemas import AssistantActionOut, ChatIn, ChatOut
from ocm.api.deps import CredentialStoreProviderDep
from ocm.assistant.actions import ACTIONS
from ocm.assistant.service import ApiCaller, ChatAssistant, HttpApiCaller
from ocm.auth.dependencies import SessionDep
from ocm.auth.rbac import Permission
from ocm.auth.registry import requires
from ocm.auth.service import Principal
from ocm.config import get_settings
from ocm.credential_store import CredentialStore
from ocm.errors import AppError

__all__ = ["get_api_caller", "router"]

router = APIRouter(prefix="/assistant", tags=["assistant"])

Reader = Annotated[Principal, requires(Permission.PLANS_READ)]
Writer = Annotated[Principal, requires(Permission.PLANS_WRITE)]


@lru_cache
def get_api_caller() -> ApiCaller:
    """Calls the REST API for Assistant_Actions; tests replace it."""
    return HttpApiCaller(get_settings().assistant_api_url)


ApiCallerDep = Annotated[ApiCaller, Depends(get_api_caller)]


def _gateway(
    session: Session, factory: ProviderFactory, store: CredentialStore | None
) -> AIGateway:
    return AIGateway(session, LLMRouter(session, store, factory))


def _token(request: Request) -> str:
    scheme, _, credential = request.headers.get("Authorization", "").partition(" ")
    if scheme.lower() != "bearer" or not credential.strip():
        raise AppError("UNAUTHENTICATED", "errors.unauthenticated", status_code=401)
    return credential.strip()


@router.get("/actions")
def assistant_actions(principal: Reader) -> list[AssistantActionOut]:
    return [
        AssistantActionOut(
            name=a.name,
            description=a.description,
            http_method=a.http_method,
            path=a.path,
            required_permission=a.required_permission.value,
            requires_confirmation=a.requires_confirmation,
            allowed=principal.can(a.required_permission),
            params_schema=a.params_json_schema(),
        )
        for a in ACTIONS.values()
    ]


@router.post("/chat")
def assistant_chat(
    principal: Writer,
    body: ChatIn,
    request: Request,
    session: SessionDep,
    factory: FactoryDep,
    stores: CredentialStoreProviderDep,
    caller: ApiCallerDep,
) -> ChatOut:
    """One chat turn (module docstring; Req 24.1-24.6)."""
    if body.message is None and body.confirm is None:
        raise AppError(
            "VALIDATION_ERROR",
            "errors.validation",
            status_code=422,
            details=[{"loc": ["body", "message"], "msg": "message or confirm is required",
                      "type": "value_error"}],
        )  # fmt: skip
    assistant = ChatAssistant(session, _gateway(session, factory, _store(stores)), caller)
    result = assistant.handle(
        principal,
        _token(request),
        body.message,
        [(t.role, t.message) for t in body.history],
        confirm=(body.confirm.action, body.confirm.params) if body.confirm else None,
    )
    return ChatOut(
        status=result.status,
        message=result.message,
        action=result.action,
        params=result.params,
        reason=result.reason,
        http_status=result.http_status,
        result=result.result,
        provider=result.provider,
        requires_confirmation=result.requires_confirmation,
    )
