"""Chat_Assistant: natural-language operation through Assistant_Actions (Req 24).

:meth:`ChatAssistant.handle` takes the Administrator's message (and recent chat history),
asks the LLM_Provider through the AI_Gateway to pick one Assistant_Action and its
parameters (24.5; the payload holds the chat text and the action catalog, never item
Content), then:

- declines, with the reason, when the model picked no action, an action that is not in the
  registry, invalid parameters, or an action whose permission the Administrator's role
  lacks (24.4);
- for ``apply_plan``, ``cancel_job`` and ``rollback_batch`` returns the action and
  parameters and waits; the client confirms by sending them back with ``confirm`` (24.3),
  which runs the same registry and role checks without the LLM;
- otherwise calls the REST API with the requester's own token through an
  :class:`ApiCaller`, so RBAC and tenant scoping apply unchanged (24.1).

Every request writes one ``assistant.action`` Audit_Log entry with the requester, the
action, its parameters and the outcome (24.6); the called route audits its own change.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal, Protocol

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from sqlalchemy.orm import Session

from ocm.ai.gateway import AIGateway, AITask, AIUnavailableError
from ocm.assistant.actions import ACTIONS, AssistantAction, action_catalog
from ocm.audit import AuditLog
from ocm.auth.rbac import Permission
from ocm.compliance.tls import tls_context

__all__ = [
    "API_PREFIX",
    "ApiCaller",
    "ApiResponse",
    "ChatAssistant",
    "ChatResult",
    "HttpApiCaller",
    "Requester",
]

API_PREFIX: Final = "/api/v1"
MAX_HISTORY: Final = 20
MAX_MESSAGE: Final = 4000

Outcome = Literal["reply", "declined", "confirmation_required", "executed", "failed"]


class Requester(Protocol):
    @property
    def email(self) -> str: ...

    @property
    def tenant_id(self) -> uuid.UUID: ...

    @property
    def permissions(self) -> frozenset[Permission]: ...


@dataclass(frozen=True, slots=True)
class ApiResponse:
    status: int
    body: Any


class ApiCaller(Protocol):
    def __call__(
        self,
        method: str,
        path: str,
        token: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
    ) -> ApiResponse: ...


@dataclass(frozen=True, slots=True)
class HttpApiCaller:
    """Calls the Platform's REST API over HTTP (``OCM_ASSISTANT_API_URL``)."""

    base_url: str
    timeout: float = 60.0

    def __call__(
        self,
        method: str,
        path: str,
        token: str,
        *,
        params: Mapping[str, Any] | None = None,
        json: Mapping[str, Any] | None = None,
    ) -> ApiResponse:
        with httpx.Client(
            base_url=self.base_url, timeout=self.timeout, verify=tls_context()
        ) as client:
            response = client.request(
                method,
                path,
                params=dict(params) if params else None,
                json=dict(json) if json is not None else None,
                headers={"Authorization": f"Bearer {token}"},
            )
        try:
            body = response.json()
        except ValueError:
            body = None
        return ApiResponse(response.status_code, body)


class _Selection(BaseModel):
    model_config = ConfigDict(extra="ignore")

    action: str | None = Field(default=None, max_length=64)
    params: dict[str, Any] = Field(default_factory=dict, max_length=20)
    reply: str | None = Field(default=None, max_length=4000)


_TASK: Final = AITask(
    name="assistant_select_action",
    instructions=(
        "You are the Chat_Assistant of a cloud migration platform. Pick at most one action "
        "from the listed actions that does what the Administrator asks, with parameters "
        "matching its params schema. If no action fits, set action to null and explain in "
        "reply. Never invent actions."
    ),
    output_model=_Selection,
)


@dataclass
class ChatResult:
    status: Outcome
    message: str | None = None
    action: str | None = None
    params: dict[str, Any] = field(default_factory=dict)
    reason: str | None = None
    http_status: int | None = None
    result: Any = None
    provider: str | None = None
    requires_confirmation: bool = False


def _json_params(model: BaseModel) -> dict[str, Any]:
    data: dict[str, Any] = model.model_dump(mode="json", exclude_none=True)
    return data


class ChatAssistant:
    def __init__(self, session: Session, gateway: AIGateway | None, caller: ApiCaller) -> None:
        self._session = session
        self._gateway = gateway
        self._caller = caller

    def handle(
        self,
        requester: Requester,
        token: str,
        message: str | None,
        history: Sequence[tuple[str, str]] = (),
        *,
        confirm: tuple[str, Mapping[str, Any]] | None = None,
    ) -> ChatResult:
        provider: str | None = None
        if confirm is not None:
            name, raw_params = confirm
            confirmed = True
            reply = None
        else:
            if self._gateway is None:
                raise AIUnavailableError()
            payload = {
                "message": (message or "")[:MAX_MESSAGE],
                "history": [
                    {"role": role, "message": text[:MAX_MESSAGE]}
                    for role, text in list(history)[-MAX_HISTORY:]
                ],
                "actions": action_catalog(),
            }
            response = self._gateway.send(_TASK, payload, requester)
            provider = response.provider
            selection = response.output
            if selection.action is None:
                return self._finish(
                    requester,
                    ChatResult(
                        "declined",
                        selection.reply,
                        reason="no_matching_action",
                        provider=provider,
                    ),
                )
            name, raw_params = selection.action, selection.params
            confirmed = False
            reply = selection.reply

        action = ACTIONS.get(name)
        if action is None:
            return self._finish(
                requester,
                ChatResult(
                    "declined", reply, action=name[:64], reason="unknown_action",
                    provider=provider,
                ),
            )  # fmt: skip
        try:
            params = action.params_schema.model_validate(dict(raw_params))
        except ValidationError as exc:
            errors = [
                f"{'.'.join(str(p) for p in e.get('loc', ()))}: {e.get('msg', '')}"
                for e in exc.errors()
            ]
            return self._finish(
                requester,
                ChatResult(
                    "declined",
                    "; ".join(errors)[:1000],
                    action=name,
                    reason="invalid_params",
                    provider=provider,
                ),
            )
        values = _json_params(params)
        if action.required_permission not in requester.permissions:
            return self._finish(
                requester,
                ChatResult(
                    "declined",
                    reply,
                    action=name,
                    params=values,
                    reason="forbidden_role",
                    provider=provider,
                ),
            )
        if action.requires_confirmation and not confirmed:
            return self._finish(
                requester,
                ChatResult(
                    "confirmation_required",
                    reply,
                    action=name,
                    params=values,
                    provider=provider,
                    requires_confirmation=True,
                ),
            )
        # The called route opens its own transaction; end ours so nothing is held.
        self._session.commit()
        response_ = self._call(action, values, token)
        status: Outcome = "executed" if response_.status < 300 else "failed"
        reason = None if status == "executed" else _error_code(response_.body)
        return self._finish(
            requester,
            ChatResult(
                status,
                reply,
                action=name,
                params=values,
                reason=reason,
                http_status=response_.status,
                result=response_.body,
                provider=provider,
                requires_confirmation=action.requires_confirmation,
            ),
        )

    def _call(self, action: AssistantAction, values: Mapping[str, Any], token: str) -> ApiResponse:
        path_params = {k: v for k, v in values.items() if "{" + k + "}" in action.path}
        path = API_PREFIX + action.path.format(**path_params)
        query = {k: values[k] for k in action.query if k in values}
        body: dict[str, Any] | None = dict(action.body) if action.body is not None else None
        if action.body_params:
            body = {**(body or {}), **{k: values[k] for k in action.body_params if k in values}}
        if body is None and action.http_method == "POST":
            body = {}
        return self._caller(action.http_method, path, token, params=query or None, json=body)

    def _finish(self, requester: Requester, result: ChatResult) -> ChatResult:
        AuditLog(self._session).record(
            "assistant.action",
            requester.email,
            tenant_id=requester.tenant_id,
            action=result.action,
            params=result.params,
            outcome=result.status,
            reason=result.reason,
            http_status=result.http_status,
            confirmed=result.status in ("executed", "failed") and result.requires_confirmation,
        )
        self._session.commit()
        return result


def _error_code(body: Any) -> str:
    if isinstance(body, Mapping) and isinstance(body.get("code"), str):
        return str(body["code"])[:64]
    return "request_failed"
