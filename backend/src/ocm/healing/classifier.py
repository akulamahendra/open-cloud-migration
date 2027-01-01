"""ErrorClassifier: assigns a failed Migration_Item an error class (Req 23.1).

Rules come first: the item's error code (exact, then patterns such as HTTP 5xx). When no
rule matches and an LLM_Provider is available, the AI_Assistant classifies the failure from
metadata only (error code, path, size, MIME type) through the AI_Gateway; it may also
propose an action. Anything else is ``unclassified``.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from typing import Final, Literal

from pydantic import BaseModel, ConfigDict, Field

from ocm.ai.gateway import AIGateway, AIOutputInvalidError, AITask, AIUnavailableError

__all__ = [
    "UNCLASSIFIED",
    "Classification",
    "ErrorClassifier",
    "FailureInfo",
    "HealingActor",
    "classify_by_rules",
]

UNCLASSIFIED: Final = "unclassified"

_EXACT: Final[dict[str, str]] = {
    "INVALID_NAME": "invalid_chars",
    "INVALID_PATH": "invalid_chars",
    "PATH_TOO_LONG": "path_too_long",
    "RATE_LIMITED": "throttled",
    "RESOURCE_EXHAUSTED": "throttled",
    "RATELIMITEXCEEDED": "throttled",
    "USERRATELIMITEXCEEDED": "throttled",
    "TOO_MANY_REQUESTS": "throttled",
    "HTTP_429": "throttled",
    "AUTH_EXPIRED": "token_expired",
    "TOKEN_EXPIRED": "token_expired",
    "HTTP_401": "token_expired",
    "TRANSIENT": "transient_network",
    "IO_ERROR": "transient_network",
    "NETWORK_ERROR": "transient_network",
    "TIMEOUT": "transient_network",
    "LEASE_EXPIRED": "transient_network",
    "PROVIDER_ERROR": "transient_network",
}
_PATTERNS: Final = (
    (re.compile(r"^HTTP_5\d\d$"), "transient_network"),
    (re.compile(r"THROTTL|RATE_?LIMIT"), "throttled"),
    (re.compile(r"TIMEOUT|TIMED_OUT|CONNECTION_(RESET|REFUSED|ABORTED)"), "transient_network"),
)


@dataclass(frozen=True, slots=True)
class HealingActor:
    """The AI_Gateway actor for self-healing requests (audited as ``self-healing``)."""

    tenant_id: uuid.UUID
    email: str = "self-healing"


@dataclass(frozen=True, slots=True)
class FailureInfo:
    error_code: str | None
    path: str | None = None
    size: int | None = None
    mime_type: str | None = None


@dataclass(frozen=True, slots=True)
class Classification:
    error_class: str
    classified_by: Literal["rules", "ai", "none"]
    proposed_action: str | None = None


def classify_by_rules(error_code: str | None) -> str | None:
    if not error_code:
        return None
    code = error_code.strip().upper()
    if code in _EXACT:
        return _EXACT[code]
    for pattern, error_class in _PATTERNS:
        if pattern.search(code):
            return error_class
    return None


class _ClassOut(BaseModel):
    model_config = ConfigDict(extra="ignore")

    error_class: str = Field(pattern=r"^[a-z][a-z0-9_]{0,63}$")
    action: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,63}$")
    confidence: float = Field(default=0.5, ge=0, le=1)


_TASK: Final = AITask(
    name="classify_error",
    instructions=(
        "You classify a failed file migration item from its metadata. Answer an error_class "
        "(snake_case) such as invalid_chars, path_too_long, throttled, token_expired, "
        "transient_network or another short class, an optional remediation action name "
        "and a confidence between 0 and 1. Never propose deleting items or changing "
        "permissions."
    ),
    output_model=_ClassOut,
)


class ErrorClassifier:
    def __init__(self, gateway: AIGateway | None = None) -> None:
        self._gateway = gateway

    def classify(self, failure: FailureInfo, tenant_id: uuid.UUID) -> Classification:
        by_rule = classify_by_rules(failure.error_code)
        if by_rule is not None:
            return Classification(by_rule, "rules")
        if self._gateway is None:
            return Classification(UNCLASSIFIED, "none")
        actor = HealingActor(tenant_id)
        try:
            if not self._gateway.available(actor):
                return Classification(UNCLASSIFIED, "none")
            response = self._gateway.send(
                _TASK,
                {
                    "error": {
                        "error_code": failure.error_code,
                        "path": failure.path,
                        "size": failure.size,
                        "mime_type": failure.mime_type,
                    }
                },
                actor,
            )
        except (AIUnavailableError, AIOutputInvalidError):
            return Classification(UNCLASSIFIED, "none")
        out = response.output
        return Classification(out.error_class, "ai", out.action)
