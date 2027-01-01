"""AI_Gateway filtering and truncation (tasks 30.2, 30.3) and allowlist validation (30.1)."""

from __future__ import annotations

from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.ai.allowlist import (
    CONTENT_DENYLIST,
    DEFAULT_FIELDS,
    AllowlistStore,
    InvalidAllowlistError,
    content_paths,
    field_paths,
    filter_payload,
    validate_fields,
)
from ocm.ai.gateway import AIGateway, AIOutputInvalidError, AITask, AIUnavailableError
from ocm.ai.router import LLMRouter, ProviderSettings
from ocm.config import get_settings
from ocm.content import ContentBytes
from ocm.db import DEFAULT_TENANT_ID, AuditEntry
from ocm.db.ai import LLMProviderName
from ocm.db.compliance import ResidencyPolicy
from tests.api_harness import FakeLLM
from tests.engine_harness import memory_engine

KEYS = st.sampled_from(["id", "name", "email", "size", "users", "meta", "path", *CONTENT_DENYLIST])
SCALARS = (
    st.none()
    | st.booleans()
    | st.integers(-(10**6), 10**6)
    | st.text(max_size=40)
    | st.binary(max_size=8)
    | st.binary(max_size=8).map(ContentBytes)
)
VALUES = st.recursive(
    SCALARS,
    lambda children: st.lists(children, max_size=3) | st.dictionaries(KEYS, children, max_size=4),
    max_leaves=20,
)
PAYLOADS = st.dictionaries(KEYS, VALUES, max_size=5)


def _prefixes(path: str) -> list[str]:
    parts = path.split(".")
    return [".".join(parts[:n]) for n in range(1, len(parts) + 1)]


def _all_paths(value: Any, prefix: str = "") -> set[str]:
    """Every field path in a payload, containers included."""
    found: set[str] = set()
    if isinstance(value, dict):
        for key, child in value.items():
            path = f"{prefix}.{key}" if prefix else str(key)
            found |= {path} | _all_paths(child, path)
    elif isinstance(value, list):
        for child in value:
            found |= _all_paths(child, prefix)
    return found


def _leaf_values(value: Any) -> list[Any]:
    if isinstance(value, dict):
        return [v for child in value.values() for v in _leaf_values(child)]
    if isinstance(value, list):
        return [v for child in value for v in _leaf_values(child)]
    return [value]


@st.composite
def _cases(draw: st.DrawFn) -> tuple[dict[str, Any], set[str], set[str]]:
    payload = draw(PAYLOADS)
    paths = sorted(_all_paths(payload))
    extra = st.sampled_from(["users.email", "meta.name", "id", "body", "meta.text"])
    allow = set(draw(st.lists(st.sampled_from(paths) | extra, max_size=6))) if paths else set()
    content = set(draw(st.lists(st.sampled_from(paths), max_size=2))) if paths else set()
    return payload, allow, content


# Feature: open-cloud-migration, Property 35: AI_Gateway forwards only allowlisted metadata
@settings(max_examples=300, deadline=None)
@given(case=_cases(), max_len=st.integers(1, 64))
def test_gateway_forwards_only_allowlisted_metadata(
    case: tuple[dict[str, Any], set[str], set[str]], max_len: int
) -> None:
    payload, allow, content = case
    forwarded, removed = filter_payload(payload, allow, max_len, content=content)
    forwarded_paths = field_paths(forwarded)
    for path in forwarded_paths:
        prefixes = _prefixes(path)
        assert any(p in allow for p in prefixes), path  # allowlisted (or inside one)
        assert not any(part.lower() in CONTENT_DENYLIST for part in path.split(".")), path
        assert not any(p in content for p in prefixes), path  # Content-kind, even if allowed
    assert not any(isinstance(v, bytes | bytearray) for v in _leaf_values(forwarded))
    # Every field that was not forwarded is reported as removed (itself or a parent).
    original = field_paths(payload)
    for path in original - forwarded_paths:
        if any(p in forwarded_paths for p in _prefixes(path)):
            continue
        assert any(p in removed for p in _prefixes(path)), (path, removed)
    assert removed == sorted(set(removed))


# Feature: open-cloud-migration, Property 36: Gateway string truncation
@settings(max_examples=300, deadline=None)
@given(
    value=st.text(max_size=300),
    nested=st.text(max_size=300),
    max_len=st.integers(1, 200),
)
def test_allowlisted_strings_are_truncated_prefixes(value: str, nested: str, max_len: int) -> None:
    payload = {"name": value, "users": [{"email": nested}, {"email": nested + "x"}]}
    forwarded, _ = filter_payload(payload, {"name", "users.email"}, max_len)
    out = [forwarded["name"], *(u["email"] for u in forwarded["users"])]
    for got, original in zip(out, [value, nested, nested + "x"], strict=True):
        assert len(got) <= max_len and original.startswith(got)
        assert got == original[:max_len]


class _Meta(BaseModel):
    name: str
    note: str = Field(json_schema_extra={"kind": "content"})


class _Payload(BaseModel):
    meta: _Meta
    size: int


def test_content_kind_model_fields_are_never_forwarded() -> None:
    model = _Payload(meta=_Meta(name="a", note="secret body"), size=3)
    assert content_paths(_Payload) == {"meta.note"}
    forwarded, removed = filter_payload(model, {"meta", "meta.note", "size"})
    assert forwarded == {"meta": {"name": "a"}, "size": 3}
    assert removed == ["meta.note"]


@pytest.mark.parametrize(
    "fields",
    [["body"], ["users.text"], ["mail.attachment"], ["Document"], ["bad path"], ["a..b"], [""]],
)
def test_allowlist_validator_refuses_content_and_malformed_fields(fields: list[str]) -> None:
    with pytest.raises(InvalidAllowlistError):
        validate_fields(fields)


def test_allowlist_validator_accepts_and_sorts_metadata_fields() -> None:
    assert validate_fields([" users.email", "id", "id"]) == ["id", "users.email"]
    assert validate_fields(DEFAULT_FIELDS) == sorted(DEFAULT_FIELDS)
    with pytest.raises(InvalidAllowlistError):
        validate_fields(["id"], max_len=0)


def test_allowlist_edits_create_increasing_audited_versions() -> None:
    engine = memory_engine()
    with Session(engine) as session:
        store = AllowlistStore(session)
        assert store.active(DEFAULT_TENANT_ID).version == 0
        assert store.active(DEFAULT_TENANT_ID).fields == frozenset(DEFAULT_FIELDS)
        first = store.save(DEFAULT_TENANT_ID, ["id", "name"], 10, actor="admin@example.com")
        second = store.save(DEFAULT_TENANT_ID, ["id"], 20, actor="admin@example.com")
        assert (first.version, second.version) == (1, 2)
        assert store.active(DEFAULT_TENANT_ID) == second
        with pytest.raises(InvalidAllowlistError):
            store.save(DEFAULT_TENANT_ID, ["body"], 10, actor="admin@example.com")
        entries = session.scalars(
            select(AuditEntry).where(AuditEntry.action == "ai.allowlist_updated")
        ).all()
        assert [e.details_json["version"] for e in entries] == [1, 2]
        assert entries[1].details_json["removed"] == ["name"]
    engine.dispose()


# ----- the gateway end to end with a fake provider ----------------------------------------


class _Out(BaseModel):
    answer: int = Field(ge=0)


def _task(check: Any = None) -> AITask[_Out]:
    return AITask(name="demo", instructions="Answer.", output_model=_Out, check=check)


class _Actor:
    email = "op@example.com"
    tenant_id = DEFAULT_TENANT_ID


def _gateway(session: Session, llm: FakeLLM) -> AIGateway:
    return AIGateway(session, LLMRouter(session, None, llm.factory))


@settings(max_examples=40, deadline=None)
@given(case=_cases())
def test_gateway_audits_forwarded_and_removed_fields(
    case: tuple[dict[str, Any], set[str], set[str]],
) -> None:
    payload, allow, content = case
    engine = memory_engine()
    with Session(engine) as session:
        AllowlistStore(session).save(
            DEFAULT_TENANT_ID,
            [a for a in allow if not CONTENT_DENYLIST & set(a.lower().split("."))],
            50,
            actor="t",
        )
        llm = FakeLLM(replies=[{"answer": 1}])
        task = AITask(name="demo", instructions="x", output_model=_Out, content=frozenset(content))
        response = _gateway(session, llm).send(task, payload, _Actor())
        sent = llm.calls[0][1]
        (entry,) = session.scalars(select(AuditEntry).where(AuditEntry.action == "ai.request"))
        assert entry.details_json["provider"] == "ollama" == response.provider
        assert (
            entry.details_json["fields"] == sorted(field_paths(sent)) == response.forwarded_fields
        )
        assert entry.details_json["removed"] == response.removed_fields
        assert response.output.answer == 1
    engine.dispose()


def test_invalid_output_is_discarded_with_an_audit_entry() -> None:
    engine = memory_engine()
    with Session(engine) as session:
        gateway = _gateway(session, FakeLLM(replies=[{"answer": -1}, {"answer": 3}]))
        with pytest.raises(AIOutputInvalidError) as invalid:
            gateway.send(_task(), {"id": 1}, _Actor())
        assert invalid.value.status_code == 422 and invalid.value.code == "AI_OUTPUT_INVALID"
        assert invalid.value.errors[0]["path"] == "/answer"
        with pytest.raises(AIOutputInvalidError):
            gateway.send(_task(lambda out: ["too big"] if out.answer > 2 else []), {}, _Actor())
        actions = list(session.scalars(select(AuditEntry.action).order_by(AuditEntry.id)))
        assert actions == ["ai.request", "ai.output_rejected"] * 2
    engine.dispose()


def test_unreachable_provider_and_no_provider_raise_ai_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = memory_engine()
    with Session(engine) as session:
        with pytest.raises(AIUnavailableError) as unreachable:
            _gateway(session, FakeLLM()).send(_task(), {}, _Actor())
        assert unreachable.value.status_code == 503
        assert unreachable.value.details == {"reason": "unreachable"}
        # The attempted request is on record even though it failed.
        assert session.scalar(select(AuditEntry.action)) == "ai.request"

        # A Residency_Policy excluding the (unlabelled) Ollama server leaves no provider.
        session.add(
            ResidencyPolicy(tenant_id=DEFAULT_TENANT_ID, allowed_regions=["eu"], updated_by="t")
        )
        session.commit()
        llm = FakeLLM(replies=[{"answer": 1}])
        with pytest.raises(AIUnavailableError) as none:
            _gateway(session, llm).send(_task(), {}, _Actor())
        assert none.value.details == {"reason": "no_provider"} and llm.calls == []

        monkeypatch.setenv("OCM_OLLAMA_REGION", "eu")
        get_settings.cache_clear()
        try:
            assert _gateway(session, llm).send(_task(), {}, _Actor()).provider == "ollama"
            monkeypatch.setenv("OCM_AI_ENABLED", "false")
            get_settings.cache_clear()
            assert not _gateway(session, llm).available(_Actor())
        finally:
            monkeypatch.delenv("OCM_OLLAMA_REGION")
            monkeypatch.delenv("OCM_AI_ENABLED")
            get_settings.cache_clear()
    engine.dispose()


def test_provider_settings_repr_hides_the_api_key() -> None:
    config = ProviderSettings(
        LLMProviderName.OPENAI, True, "m", "https://x.invalid", api_key="sk-secret"
    )
    assert "sk-secret" not in repr(config)
