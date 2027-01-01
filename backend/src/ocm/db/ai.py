"""Phase 10 models: Metadata_Allowlist versions and LLM_Provider settings (Req 18, 19).

- :class:`MetadataAllowlist` (Req 18.2, 18.5, 18.8): one version of a Tenant's allowlist of
  payload field paths the AI_Gateway may forward, and the string length limit. Every edit
  adds a row with a higher ``version``; the highest version is active.
- :class:`LLMProviderConfig` (Req 19): per-Tenant settings of one LLM_Provider. An external
  provider (OpenAI, Anthropic) is used only when enabled, given an API key (sealed in
  ``credentials``), and confirmed for the allowlist fields in ``confirmed_fields_json``.
"""

from __future__ import annotations

import enum
import uuid
from datetime import datetime

from sqlalchemy import Boolean, DateTime, ForeignKey, Integer, String, UniqueConstraint, func
from sqlalchemy.orm import Mapped, mapped_column

from ocm.db.base import Base
from ocm.db.models import TenantScoped, _enum
from ocm.db.types import JSONType

__all__ = ["LLMProviderConfig", "LLMProviderName", "MetadataAllowlist"]


class LLMProviderName(enum.StrEnum):
    OLLAMA = "ollama"
    OPENAI = "openai"
    ANTHROPIC = "anthropic"


class MetadataAllowlist(TenantScoped, Base):
    __tablename__ = "metadata_allowlists"
    __table_args__ = (
        UniqueConstraint("tenant_id", "version", name="uq_metadata_allowlists_tenant_id_version"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    version: Mapped[int] = mapped_column(Integer)
    fields_json: Mapped[list[str]] = mapped_column(JSONType, default=list)
    max_len: Mapped[int] = mapped_column(Integer, default=1024)
    created_by: Mapped[str] = mapped_column(String(320))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), server_default=func.now())


class LLMProviderConfig(TenantScoped, Base):
    __tablename__ = "llm_providers"
    __table_args__ = (
        UniqueConstraint("tenant_id", "provider", name="uq_llm_providers_tenant_id_provider"),
    )

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True, default=uuid.uuid4)
    provider: Mapped[LLMProviderName] = mapped_column(_enum(LLMProviderName, "llm_provider"))
    enabled: Mapped[bool] = mapped_column(Boolean, default=False)
    model: Mapped[str | None] = mapped_column(String(200))
    base_url: Mapped[str | None] = mapped_column(String(500))
    region: Mapped[str | None] = mapped_column(String(64))
    credential_id: Mapped[uuid.UUID | None] = mapped_column(
        ForeignKey("credentials.id", ondelete="SET NULL"), index=True
    )
    # The allowlist fields the Administrator saw and confirmed when enabling the provider.
    confirmed_fields_json: Mapped[list[str]] = mapped_column(JSONType, default=list)
    updated_by: Mapped[str] = mapped_column(String(320))
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now()
    )
