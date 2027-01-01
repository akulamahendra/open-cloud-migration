"""LLMRouter: which LLM_Provider serves a Tenant's AI requests (Req 14.2, 19.1-19.3).

Rules (:func:`select_provider`, pure):

1. An external provider (OpenAI, then Anthropic) is a candidate only when the Administrator
   enabled it, stored an API key, and confirmed the current Metadata_Allowlist fields
   (every active field is among the confirmed ones; adding a field needs a new
   confirmation).
2. Ollama is a candidate unless the Tenant disabled it. With no external candidate the
   local Ollama server is used (the default).
3. Under a Residency_Policy only providers whose configured region is permitted are
   candidates; a provider with no region is never used under a policy.

The first remaining candidate in the order OpenAI, Anthropic, Ollama wins; none means the
AI features are unavailable.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.ai.providers import AnthropicProvider, LLMProvider, OllamaProvider, OpenAIProvider
from ocm.compliance.residency import allowed_regions
from ocm.config import get_settings
from ocm.credential_store import CredentialStore
from ocm.db.ai import LLMProviderConfig, LLMProviderName
from ocm.db.models import Credential, Tenant

__all__ = [
    "DEFAULT_URLS",
    "EXTERNAL_PROVIDERS",
    "PROVIDER_ORDER",
    "LLMRouter",
    "ProviderFactory",
    "ProviderSettings",
    "build_provider",
    "load_provider_settings",
    "select_provider",
]

PROVIDER_ORDER: Final = (
    LLMProviderName.OPENAI,
    LLMProviderName.ANTHROPIC,
    LLMProviderName.OLLAMA,
)
EXTERNAL_PROVIDERS: Final = frozenset({LLMProviderName.OPENAI, LLMProviderName.ANTHROPIC})
DEFAULT_URLS: Final = {
    LLMProviderName.OPENAI: "https://api.openai.com/v1",
    LLMProviderName.ANTHROPIC: "https://api.anthropic.com/v1",
}
DEFAULT_MODELS: Final = {
    LLMProviderName.OPENAI: "gpt-4o-mini",
    LLMProviderName.ANTHROPIC: "claude-3-5-haiku-latest",
}


@dataclass(frozen=True, slots=True)
class ProviderSettings:
    provider: LLMProviderName
    enabled: bool
    model: str
    base_url: str
    region: str | None = None
    api_key: str | None = field(default=None, repr=False)
    confirmed_fields: frozenset[str] = frozenset()

    @property
    def external(self) -> bool:
        return self.provider in EXTERNAL_PROVIDERS


def select_provider(
    configs: Iterable[ProviderSettings],
    allowed: Sequence[str] | None,
    allowlist_fields: Iterable[str],
) -> ProviderSettings | None:
    """The provider to use, or None (module docstring)."""
    fields = frozenset(allowlist_fields)
    by_name = {c.provider: c for c in configs}
    for name in PROVIDER_ORDER:
        config = by_name.get(name)
        if config is None or not config.enabled:
            continue
        if config.external and (not config.api_key or not fields <= config.confirmed_fields):
            continue
        if allowed is not None and config.region not in allowed:
            continue
        return config
    return None


ProviderFactory = Callable[[ProviderSettings], LLMProvider]


def build_provider(config: ProviderSettings) -> LLMProvider:
    timeout = get_settings().ai_timeout_seconds
    if config.provider is LLMProviderName.OPENAI:
        return OpenAIProvider(
            config.base_url, config.model, config.region, timeout, api_key=config.api_key or ""
        )
    if config.provider is LLMProviderName.ANTHROPIC:
        return AnthropicProvider(
            config.base_url, config.model, config.region, timeout, api_key=config.api_key or ""
        )
    return OllamaProvider(config.base_url, config.model, config.region, timeout)


def default_ollama() -> ProviderSettings:
    settings = get_settings()
    return ProviderSettings(
        LLMProviderName.OLLAMA,
        enabled=True,
        model=settings.ollama_model,
        base_url=settings.ollama_url,
        region=settings.ollama_region,
    )


def _api_key(
    session: Session, store: CredentialStore | None, tenant: Tenant | None, row: LLMProviderConfig
) -> str | None:
    if row.credential_id is None or store is None or tenant is None:
        return None
    credential = session.get(Credential, row.credential_id)
    if credential is None:
        return None
    try:
        secret = json.loads(store.open(tenant, row.id, credential))
    except Exception:  # a key that cannot be opened is no key
        return None
    value = secret.get("api_key") if isinstance(secret, dict) else None
    return value if isinstance(value, str) and value else None


def load_provider_settings(
    session: Session,
    tenant_id: uuid.UUID,
    store: CredentialStore | None = None,
    *,
    with_keys: bool = True,
) -> list[ProviderSettings]:
    """The Tenant's provider settings (Ollama from configuration unless overridden)."""
    rows = {
        r.provider: r
        for r in session.scalars(
            select(LLMProviderConfig).where(LLMProviderConfig.tenant_id == tenant_id)
        )
    }
    tenant = session.get(Tenant, tenant_id) if with_keys else None
    result: list[ProviderSettings] = []
    for name in PROVIDER_ORDER:
        row = rows.get(name)
        if name is LLMProviderName.OLLAMA:
            base = default_ollama()
            if row is None:
                result.append(base)
                continue
            result.append(
                ProviderSettings(
                    name,
                    enabled=row.enabled,
                    model=row.model or base.model,
                    base_url=row.base_url or base.base_url,
                    region=row.region if row.region is not None else base.region,
                )
            )
            continue
        if row is None:
            result.append(ProviderSettings(name, False, DEFAULT_MODELS[name], DEFAULT_URLS[name]))
            continue
        result.append(
            ProviderSettings(
                name,
                enabled=row.enabled,
                model=row.model or DEFAULT_MODELS[name],
                base_url=row.base_url or DEFAULT_URLS[name],
                region=row.region,
                api_key=_api_key(session, store, tenant, row) if with_keys else None,
                confirmed_fields=frozenset(row.confirmed_fields_json or []),
            )
        )
    return result


class LLMRouter:
    """Picks the Tenant's provider (module docstring) and builds its client."""

    def __init__(
        self,
        session: Session,
        store: CredentialStore | None = None,
        factory: ProviderFactory = build_provider,
    ) -> None:
        self._session = session
        self._store = store
        self._factory = factory

    def choose(
        self, tenant_id: uuid.UUID, allowlist_fields: Iterable[str]
    ) -> ProviderSettings | None:
        if not get_settings().ai_enabled:
            return None
        configs = load_provider_settings(self._session, tenant_id, self._store)
        return select_provider(configs, allowed_regions(self._session, tenant_id), allowlist_fields)

    def pick(self, tenant_id: uuid.UUID, allowlist_fields: Iterable[str]) -> LLMProvider | None:
        config = self.choose(tenant_id, allowlist_fields)
        return None if config is None else self._factory(config)
