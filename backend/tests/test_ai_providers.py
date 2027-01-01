"""LLM_Provider clients against recorded HTTP responses (task 30.4, Req 19).

Responses come from ``tests/cassettes/phase10/llm.yaml`` through ``httpx.MockTransport``;
nothing reaches a live provider.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml

from ocm.ai.providers import (
    ANTHROPIC_VERSION,
    AnthropicProvider,
    OllamaProvider,
    OpenAIProvider,
    ProviderOutputError,
    ProviderUnavailableError,
    parse_json_reply,
)
from ocm.ai.router import ProviderSettings, build_provider
from ocm.db.ai import LLMProviderName

CASSETTE = Path(__file__).parent / "cassettes" / "phase10" / "llm.yaml"
RECORDED: dict[str, list[dict[str, Any]]] = yaml.safe_load(CASSETTE.read_text(encoding="utf-8"))
SCHEMA = {"type": "object", "properties": {"proposals": {"type": "array"}}}
PAYLOAD = {"source_users": [{"id": "u1", "email": "ann@src.example"}]}
EXPECTED = {"proposals": [{"source_id": "u1", "dest_id": "d1"}]}
KEY = "sk-test-not-a-real-key"


def replay(name: str, seen: list[httpx.Request]) -> httpx.MockTransport:
    by_route = {
        (i["request"]["method"], i["request"]["path"]): i["response"] for i in RECORDED[name]
    }

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        recorded = by_route.get((request.method, request.url.path))
        if recorded is None:
            return httpx.Response(404, json={"error": "not recorded"})
        return httpx.Response(recorded["status"], json=recorded["body"])

    return httpx.MockTransport(handle)


def _strip_confidence(value: dict[str, Any]) -> dict[str, Any]:
    return {
        "proposals": [{k: v for k, v in p.items() if k != "confidence"} for p in value["proposals"]]
    }


def test_ollama_chat_request_and_reply() -> None:
    seen: list[httpx.Request] = []
    provider = OllamaProvider("http://ollama:11434", "llama3.1", transport=replay("ollama", seen))
    reply = provider.complete("Match users.", PAYLOAD, SCHEMA)
    assert _strip_confidence(reply) == EXPECTED and reply["proposals"][0]["confidence"] == 0.92
    body = json.loads(seen[0].content)
    assert str(seen[0].url) == "http://ollama:11434/api/chat"
    assert body["model"] == "llama3.1" and body["stream"] is False and body["format"] == SCHEMA
    assert json.loads(body["messages"][1]["content"]) == PAYLOAD
    assert "Match users." in body["messages"][0]["content"]
    assert provider.ping() is True and provider.external is False


def test_openai_chat_completion_request_and_reply() -> None:
    seen: list[httpx.Request] = []
    provider = OpenAIProvider(
        "https://api.openai.com/v1", "gpt-4o-mini", api_key=KEY, transport=replay("openai", seen)
    )
    reply = provider.complete("Match users.", PAYLOAD, SCHEMA)
    assert _strip_confidence(reply) == EXPECTED
    request = seen[0]
    assert str(request.url) == "https://api.openai.com/v1/chat/completions"
    assert request.headers["Authorization"] == f"Bearer {KEY}"
    body = json.loads(request.content)
    assert body["response_format"]["json_schema"]["schema"] == SCHEMA
    assert json.loads(body["messages"][1]["content"]) == PAYLOAD
    assert provider.ping() is True and provider.external is True
    assert KEY not in repr(provider)


def test_anthropic_messages_request_and_fenced_reply() -> None:
    seen: list[httpx.Request] = []
    provider = AnthropicProvider(
        "https://api.anthropic.com/v1",
        "claude-3-5-haiku-latest",
        api_key=KEY,
        transport=replay("anthropic", seen),
    )
    reply = provider.complete("Match users.", PAYLOAD, SCHEMA)
    assert _strip_confidence(reply) == EXPECTED
    request = seen[0]
    assert str(request.url) == "https://api.anthropic.com/v1/messages"
    assert request.headers["x-api-key"] == KEY
    assert request.headers["anthropic-version"] == ANTHROPIC_VERSION
    body = json.loads(request.content)
    assert (
        json.loads(body["messages"][0]["content"]) == PAYLOAD and "Match users." in body["system"]
    )
    assert provider.ping() is True


def _failing(handler: Callable[[httpx.Request], httpx.Response]) -> OllamaProvider:
    return OllamaProvider("http://ollama:11434", "m", transport=httpx.MockTransport(handler))


def _refuse(request: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused", request=request)


@pytest.mark.parametrize(
    "handler",
    [
        _refuse,
        lambda r: httpx.Response(503, json={}),
        lambda r: httpx.Response(429, json={}),
        lambda r: httpx.Response(401, json={"error": "invalid key"}),
    ],
    ids=["refused", "503", "429", "401"],
)
def test_unreachable_or_refusing_provider_is_unavailable(
    handler: Callable[[httpx.Request], httpx.Response],
) -> None:
    provider = _failing(handler)
    with pytest.raises(ProviderUnavailableError):
        provider.complete("x", {}, SCHEMA)
    assert provider.ping() is False


@pytest.mark.parametrize(
    "content",
    ["not json at all", "[1, 2]", '"a string"'],
)
def test_non_object_reply_is_an_output_error(content: str) -> None:
    provider = _failing(lambda r: httpx.Response(200, json={"message": {"content": content}}))
    with pytest.raises(ProviderOutputError):
        provider.complete("x", {}, SCHEMA)


def test_unexpected_response_shape_is_an_output_error() -> None:
    provider = _failing(lambda r: httpx.Response(200, json={"unexpected": True}))
    with pytest.raises(ProviderOutputError):
        provider.complete("x", {}, SCHEMA)


def test_parse_json_reply_accepts_bare_and_fenced_objects() -> None:
    assert parse_json_reply('  {"a": 1} ') == {"a": 1}
    assert parse_json_reply('Here:\n```json\n{"a": [1]}\n```') == {"a": [1]}


def test_build_provider_maps_settings_to_clients() -> None:
    def settings(name: LLMProviderName) -> ProviderSettings:
        return ProviderSettings(name, True, "m", "https://llm.invalid", "eu", api_key="k")

    assert isinstance(build_provider(settings(LLMProviderName.OLLAMA)), OllamaProvider)
    openai = build_provider(settings(LLMProviderName.OPENAI))
    assert isinstance(openai, OpenAIProvider) and openai.api_key == "k" and openai.region == "eu"
    assert isinstance(build_provider(settings(LLMProviderName.ANTHROPIC)), AnthropicProvider)
