"""AI_Gateway: the only path from the Platform to an LLM_Provider (Req 18, 19.4, 20.7).

:meth:`AIGateway.send`:

1. loads the Tenant's active Metadata_Allowlist and asks the :class:`LLMRouter` for a
   provider (Ollama by default, residency-filtered); none means ``503 AI_UNAVAILABLE``;
2. filters the payload with :func:`filter_payload` (allowlisted metadata only, Content
   never, strings truncated);
3. records ``ai.request`` in the Audit_Log with the task, the destination provider, the
   forwarded field paths and the removed ones, and commits it before the request leaves,
   so a failed request is still on record (18.3, 18.6);
4. validates the reply against the task's output model and its semantic check. A reply
   that fails is discarded: ``ai.output_rejected`` is audited and ``422
   AI_OUTPUT_INVALID`` raised, so callers change no state (20.7).
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Any, Final, NoReturn, Protocol

import structlog
from pydantic import BaseModel, ValidationError
from sqlalchemy.orm import Session

from ocm.ai.allowlist import AllowlistStore, field_paths, filter_payload
from ocm.ai.providers import ProviderOutputError, ProviderUnavailableError
from ocm.ai.router import LLMRouter
from ocm.audit import AuditLog
from ocm.errors import AppError

__all__ = [
    "AIGateway",
    "AIOutputInvalidError",
    "AIResponse",
    "AITask",
    "AIUnavailableError",
    "Actor",
]

_log = structlog.get_logger(__name__)
MAX_REPORTED_ERRORS: Final = 20


class Actor(Protocol):
    @property
    def email(self) -> str: ...

    @property
    def tenant_id(self) -> uuid.UUID: ...


class AIUnavailableError(AppError):
    def __init__(self, reason: str = "no_provider") -> None:
        super().__init__(
            "AI_UNAVAILABLE",
            "errors.ai.unavailable",
            status_code=503,
            details={"reason": reason},
        )


class AIOutputInvalidError(AppError):
    def __init__(self, errors: list[dict[str, str]]) -> None:
        super().__init__(
            "AI_OUTPUT_INVALID",
            "errors.ai.output_invalid",
            status_code=422,
            details={"errors": errors[:MAX_REPORTED_ERRORS]},
        )
        self.errors = errors


@dataclass(frozen=True)
class AITask[Out: BaseModel]:
    """One AI feature: instructions, output model, and an optional semantic check that
    returns error messages for an output that parses but is not acceptable."""

    name: str
    instructions: str
    output_model: type[Out]
    check: Callable[[Out], list[str]] | None = field(default=None)
    content: frozenset[str] = frozenset()


@dataclass(frozen=True)
class AIResponse[Out: BaseModel]:
    output: Out
    provider: str
    forwarded_fields: list[str]
    removed_fields: list[str]


def _validation_errors(exc: ValidationError) -> list[dict[str, str]]:
    return [
        {"path": "/" + "/".join(str(p) for p in err.get("loc", ())), "message": err.get("msg", "")}
        for err in exc.errors()
    ]


class AIGateway:
    def __init__(
        self,
        session: Session,
        router: LLMRouter,
        allowlists: AllowlistStore | None = None,
    ) -> None:
        self._session = session
        self._router = router
        self._allowlists = allowlists or AllowlistStore(session)

    def available(self, actor: Actor) -> bool:
        allow = self._allowlists.active(actor.tenant_id)
        return self._router.choose(actor.tenant_id, allow.fields) is not None

    def send[Out: BaseModel](
        self, task: AITask[Out], payload: Mapping[str, Any] | BaseModel, actor: Actor
    ) -> AIResponse[Out]:
        allow = self._allowlists.active(actor.tenant_id)
        provider = self._router.pick(actor.tenant_id, allow.fields)
        if provider is None:
            raise AIUnavailableError()
        forwarded, removed = filter_payload(
            payload, allow.fields, allow.max_len, content=task.content
        )
        fields = sorted(field_paths(forwarded))
        audit = AuditLog(self._session)
        audit.record(
            "ai.request",
            actor.email,
            tenant_id=actor.tenant_id,
            task=task.name,
            provider=provider.name,
            region=provider.region,
            allowlist_version=allow.version,
            fields=fields,
            removed=removed,
        )
        self._session.commit()

        schema = task.output_model.model_json_schema()
        try:
            raw = provider.complete(task.instructions, forwarded, schema)
        except ProviderUnavailableError as exc:
            _log.warning("ai_provider_unavailable", provider=provider.name, reason=str(exc))
            raise AIUnavailableError("unreachable") from None
        except ProviderOutputError as exc:
            self._reject(task, provider.name, actor, [{"path": "/", "message": str(exc)}])
        try:
            output = task.output_model.model_validate(raw)
        except ValidationError as exc:
            self._reject(task, provider.name, actor, _validation_errors(exc))
        problems = task.check(output) if task.check is not None else []
        if problems:
            self._reject(
                task, provider.name, actor, [{"path": "/", "message": p} for p in problems]
            )
        return AIResponse(output, provider.name, fields, removed)

    def _reject(
        self, task: AITask[Any], provider: str, actor: Actor, errors: list[dict[str, str]]
    ) -> NoReturn:
        AuditLog(self._session).record(
            "ai.output_rejected",
            actor.email,
            tenant_id=actor.tenant_id,
            task=task.name,
            provider=provider,
            errors=len(errors),
        )
        self._session.commit()
        raise AIOutputInvalidError(errors)
