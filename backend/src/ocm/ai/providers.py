"""LLM_Provider clients: Ollama (default, local), OpenAI and Anthropic (Req 19).

Only :mod:`ocm.ai.router` and :mod:`ocm.ai.gateway` may import this module (import-linter
contract "Only the AI_Gateway reaches LLM clients"), so every request to an LLM passes the
gateway's Metadata_Allowlist filter and audit (Req 18.1).

Each provider sends one chat request with a system prompt (the task instructions and the
JSON Schema of the expected output) and the filtered payload as JSON, and returns the
parsed JSON object of the reply. Connection failures, timeouts, 429 and 5xx responses raise
:class:`ProviderUnavailableError`; a reply that is not a JSON object raises
:class:`ProviderOutputError`. External providers use HTTPS with TLS 1.2 or later (14.3).
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any, Final, Protocol

import httpx

from ocm.compliance.tls import tls_context
from ocm.netguard import cleartext_key_reason

__all__ = [
    "ANTHROPIC_VERSION",
    "AnthropicProvider",
    "LLMProvider",
    "OllamaProvider",
    "OpenAIProvider",
    "ProviderOutputError",
    "ProviderUnavailableError",
    "parse_json_reply",
    "system_prompt",
]

ANTHROPIC_VERSION: Final = "2023-06-01"
DEFAULT_OPENAI_MODEL: Final = "gpt-4o-mini"
DEFAULT_ANTHROPIC_MODEL: Final = "claude-3-5-haiku-latest"
MAX_OUTPUT_TOKENS: Final = 4096
_FENCE: Final = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.DOTALL)


class ProviderUnavailableError(Exception):
    """The provider could not be reached or refused the request for now."""


class ProviderOutputError(Exception):
    """The provider answered, but not with a JSON object."""


class LLMProvider(Protocol):
    name: str
    region: str | None
    external: bool

    def complete(
        self, instructions: str, payload: dict[str, Any], output_schema: dict[str, Any]
    ) -> Any: ...

    def ping(self) -> bool: ...


def system_prompt(instructions: str, output_schema: dict[str, Any]) -> str:
    schema = json.dumps(output_schema, separators=(",", ":"), sort_keys=True)
    return (
        f"{instructions}\n\nThe user message is a JSON object of metadata. Reply with one "
        f"JSON object only, no prose, matching this JSON Schema:\n{schema}"
    )


def parse_json_reply(text: str) -> Any:
    """The JSON object in ``text`` (bare, or inside a Markdown code fence)."""
    candidate = text.strip()
    fenced = _FENCE.search(candidate)
    if fenced:
        candidate = fenced.group(1)
    try:
        value = json.loads(candidate)
    except ValueError:
        raise ProviderOutputError("the reply is not JSON") from None
    if not isinstance(value, dict):
        raise ProviderOutputError("the reply is not a JSON object")
    return value


def _user_message(payload: dict[str, Any]) -> str:
    return json.dumps(payload, separators=(",", ":"), sort_keys=True, ensure_ascii=False)


@dataclass
class _HttpProvider:
    base_url: str
    model: str
    region: str | None = None
    timeout: float = 120.0
    transport: httpx.BaseTransport | None = field(default=None, repr=False)

    def _client(self, headers: dict[str, str]) -> httpx.Client:
        if headers and self.transport is None and cleartext_key_reason(self.base_url):
            # Never send an API key in cleartext to a host outside the internal network.
            raise ProviderUnavailableError("https_required")
        verify: Any = tls_context() if self.base_url.startswith("https://") else True
        return httpx.Client(
            base_url=self.base_url.rstrip("/"),
            headers=headers,
            timeout=self.timeout,
            transport=self.transport,
            verify=verify,
        )

    def _headers(self) -> dict[str, str]:
        return {}

    def _send(self, method: str, path: str, body: Any = None) -> Any:
        try:
            with self._client(self._headers()) as client:
                response = client.request(method, path, json=body)
        except httpx.HTTPError as exc:
            raise ProviderUnavailableError(type(exc).__name__) from None
        if response.status_code == 429 or response.status_code >= 500:
            raise ProviderUnavailableError(f"HTTP {response.status_code}")
        if response.status_code >= 400:
            # Wrong key, unknown model, bad request: not usable until reconfigured.
            raise ProviderUnavailableError(f"HTTP {response.status_code}")
        try:
            return response.json()
        except ValueError:
            raise ProviderOutputError("the response is not JSON") from None

    def ping(self) -> bool:
        try:
            self._send("GET", self._ping_path())
        except (ProviderUnavailableError, ProviderOutputError):
            return False
        return True

    def _ping_path(self) -> str:
        raise NotImplementedError


@dataclass
class OllamaProvider(_HttpProvider):
    """A local Ollama server (``POST /api/chat`` with ``format`` = the output schema)."""

    name: str = "ollama"
    external: bool = False

    def _ping_path(self) -> str:
        return "/api/tags"

    def complete(
        self, instructions: str, payload: dict[str, Any], output_schema: dict[str, Any]
    ) -> Any:
        reply = self._send(
            "POST",
            "/api/chat",
            {
                "model": self.model,
                "stream": False,
                "format": output_schema,
                "options": {"temperature": 0},
                "messages": [
                    {"role": "system", "content": system_prompt(instructions, output_schema)},
                    {"role": "user", "content": _user_message(payload)},
                ],
            },
        )
        try:
            text = reply["message"]["content"]
        except (KeyError, TypeError):
            raise ProviderOutputError("unexpected Ollama response") from None
        return parse_json_reply(str(text))


@dataclass
class OpenAIProvider(_HttpProvider):
    """OpenAI Chat Completions with a JSON Schema response format."""

    api_key: str = field(default="", repr=False)
    name: str = "openai"
    external: bool = True

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.api_key}"}

    def _ping_path(self) -> str:
        return "/models"

    def complete(
        self, instructions: str, payload: dict[str, Any], output_schema: dict[str, Any]
    ) -> Any:
        reply = self._send(
            "POST",
            "/chat/completions",
            {
                "model": self.model,
                "temperature": 0,
                "response_format": {
                    "type": "json_schema",
                    "json_schema": {"name": "output", "schema": output_schema, "strict": False},
                },
                "messages": [
                    {"role": "system", "content": system_prompt(instructions, output_schema)},
                    {"role": "user", "content": _user_message(payload)},
                ],
            },
        )
        try:
            text = reply["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            raise ProviderOutputError("unexpected OpenAI response") from None
        return parse_json_reply(str(text))


@dataclass
class AnthropicProvider(_HttpProvider):
    """Anthropic Messages API."""

    api_key: str = field(default="", repr=False)
    name: str = "anthropic"
    external: bool = True

    def _headers(self) -> dict[str, str]:
        return {"x-api-key": self.api_key, "anthropic-version": ANTHROPIC_VERSION}

    def _ping_path(self) -> str:
        return "/models"

    def complete(
        self, instructions: str, payload: dict[str, Any], output_schema: dict[str, Any]
    ) -> Any:
        reply = self._send(
            "POST",
            "/messages",
            {
                "model": self.model,
                "max_tokens": MAX_OUTPUT_TOKENS,
                "temperature": 0,
                "system": system_prompt(instructions, output_schema),
                "messages": [{"role": "user", "content": _user_message(payload)}],
            },
        )
        try:
            blocks = reply["content"]
            text = "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
        except (KeyError, TypeError, AttributeError):
            raise ProviderOutputError("unexpected Anthropic response") from None
        return parse_json_reply(text)
