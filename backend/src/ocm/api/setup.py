"""``/api/v1/setup``: first-run setup wizard (Req 27.6).

``GET /status`` and ``POST /admin`` are public so a fresh install can create its first
Administrator. ``POST /admin`` is refused with ``409 SETUP_COMPLETE`` once any user exists.
The platform settings (TLS, notifications, optional LLM_Provider) need ``settings:manage``.

Settings hold secrets (SMTP password, LLM API key, TLS private key), so the whole document is
sealed by the Credential_Store into one Credential row with a fixed per-Tenant id. Responses
never return a secret; they report only whether one is stored. A ``PUT`` that leaves a secret
empty keeps the stored value.
"""

from __future__ import annotations

import hmac
import json
import uuid
from typing import Annotated, Any, Final, Literal

from fastapi import APIRouter, Depends
from pydantic import AnyHttpUrl, BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import func, select, text
from sqlalchemy.orm import Session

from ocm.api.deps import CredentialStoreProvider, CredentialStoreProviderDep
from ocm.audit import AuditLog
from ocm.auth.dependencies import SessionDep, get_token_signer
from ocm.auth.rbac import Permission, Role
from ocm.auth.registry import public, requires
from ocm.auth.routes import SessionResponse
from ocm.auth.service import Principal, create_local_user
from ocm.auth.tokens import TokenSigner
from ocm.config import get_settings
from ocm.db.models import DEFAULT_TENANT_ID, Credential, Tenant, User
from ocm.errors import AppError

__all__ = ["PlatformSettings", "SettingsOut", "SetupStatus", "router", "settings_credential_id"]

router = APIRouter(prefix="/setup", tags=["setup"])

_SETTINGS_NAMESPACE: Final = uuid.UUID("6f1c7a52-3a4e-4d0b-9a57-0c5f3c1e2d10")
_SETUP_LOCK_KEY: Final = 0x0C3_5E7_0001
_SECRET_FIELDS: Final = (
    ("tls", "private_key_pem"),
    ("notifications", "smtp_password"),
    ("llm", "api_key"),
    ("notifications", "webhook_secret"),
)

Admin = Annotated[Principal, requires(Permission.SETTINGS_MANAGE)]


def settings_credential_id(tenant_id: uuid.UUID) -> uuid.UUID:
    """The fixed Credential id (and AAD subject) of a Tenant's platform settings."""
    return uuid.uuid5(_SETTINGS_NAMESPACE, str(tenant_id))


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


Text = Annotated[str, Field(max_length=500)]
Secret = Annotated[str, Field(max_length=64 * 1024)]


class SetupStatus(BaseModel):
    needs_admin: bool = Field(description="No user exists yet; the wizard creates the first one.")
    settings_configured: bool


class AdminCreate(_Body):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=12, max_length=1024)
    setup_token: str | None = Field(
        default=None,
        max_length=200,
        description="The install's one-time setup token (secrets dir file setup_token).",
    )


class TlsSettings(_Body):
    mode: Literal["self_signed", "acme", "provided", "proxy"] = "self_signed"
    hostname: Text | None = None
    acme_email: Text | None = None
    certificate_pem: Secret | None = None
    private_key_pem: Secret | None = None


class NotificationSettings(_Body):
    email_enabled: bool = False
    smtp_host: Text | None = None
    smtp_port: int = Field(default=587, ge=1, le=65535)
    smtp_username: Text | None = None
    smtp_password: Secret | None = None
    smtp_starttls: bool = True
    from_address: Text | None = None
    recipients: list[Annotated[str, Field(max_length=320)]] = Field(default=[], max_length=50)
    webhook_enabled: bool = False
    webhook_url: AnyHttpUrl | None = None
    webhook_secret: Secret | None = Field(
        default=None,
        description="Shared secret for the X-OCM-Signature HMAC-SHA256 header of webhooks.",
    )


class LlmSettings(_Body):
    enabled: bool = False
    provider: Literal["ollama", "openai", "anthropic"] = "ollama"
    base_url: AnyHttpUrl | None = None
    model: Text | None = None
    api_key: Secret | None = None
    external_confirmed: bool = Field(
        default=False,
        description="An Administrator confirmed that prompts leave the network (Req 19.3).",
    )


class PlatformSettings(_Body):
    tls: TlsSettings = TlsSettings()
    notifications: NotificationSettings = NotificationSettings()
    llm: LlmSettings = LlmSettings()

    @model_validator(mode="after")
    def _check(self) -> PlatformSettings:
        tls, notify, llm = self.tls, self.notifications, self.llm
        if tls.mode in ("acme", "provided") and not tls.hostname:
            raise ValueError("tls.hostname is required for acme and provided certificates")
        if tls.mode == "acme" and not tls.acme_email:
            raise ValueError("tls.acme_email is required for acme")
        if tls.mode == "provided" and not tls.certificate_pem:
            raise ValueError("tls.certificate_pem is required for provided certificates")
        if notify.email_enabled and not (notify.smtp_host and notify.from_address):
            raise ValueError("notifications.smtp_host and from_address are required for email")
        if notify.webhook_enabled and notify.webhook_url is None:
            raise ValueError("notifications.webhook_url is required for webhooks")
        if llm.enabled and llm.provider != "ollama" and not llm.external_confirmed:
            raise ValueError("an external LLM_Provider needs explicit confirmation")
        return self


class TlsOut(BaseModel):
    mode: str
    hostname: str | None
    acme_email: str | None
    certificate_pem: str | None
    has_private_key: bool


class NotificationsOut(BaseModel):
    email_enabled: bool
    smtp_host: str | None
    smtp_port: int
    smtp_username: str | None
    has_smtp_password: bool
    smtp_starttls: bool
    from_address: str | None
    recipients: list[str]
    webhook_enabled: bool
    webhook_url: str | None
    has_webhook_secret: bool = False


class LlmOut(BaseModel):
    enabled: bool
    provider: str
    base_url: str | None
    model: str | None
    has_api_key: bool
    external_confirmed: bool


class SettingsOut(BaseModel):
    configured: bool
    tls: TlsOut
    notifications: NotificationsOut
    llm: LlmOut


def _user_count(session: Session) -> int:
    return session.scalar(select(func.count()).select_from(User)) or 0


def _settings_row(session: Session, tenant_id: uuid.UUID) -> Credential | None:
    return session.scalar(
        select(Credential).where(
            Credential.id == settings_credential_id(tenant_id), Credential.tenant_id == tenant_id
        )
    )


def _tenant(session: Session, tenant_id: uuid.UUID) -> Tenant:
    tenant = session.get(Tenant, tenant_id)
    if tenant is None:
        raise AppError("TENANT_NOT_FOUND", "errors.tenant_not_found", status_code=404)
    return tenant


def _out(document: dict[str, Any], *, configured: bool) -> SettingsOut:
    stored = PlatformSettings.model_validate(document)
    tls, notify, llm = stored.tls, stored.notifications, stored.llm
    return SettingsOut(
        configured=configured,
        tls=TlsOut(
            mode=tls.mode,
            hostname=tls.hostname,
            acme_email=tls.acme_email,
            certificate_pem=tls.certificate_pem,
            has_private_key=bool(tls.private_key_pem),
        ),
        notifications=NotificationsOut(
            email_enabled=notify.email_enabled,
            smtp_host=notify.smtp_host,
            smtp_port=notify.smtp_port,
            smtp_username=notify.smtp_username,
            has_smtp_password=bool(notify.smtp_password),
            smtp_starttls=notify.smtp_starttls,
            from_address=notify.from_address,
            recipients=notify.recipients,
            webhook_enabled=notify.webhook_enabled,
            webhook_url=str(notify.webhook_url) if notify.webhook_url else None,
            has_webhook_secret=bool(notify.webhook_secret),
        ),
        llm=LlmOut(
            enabled=llm.enabled,
            provider=llm.provider,
            base_url=str(llm.base_url) if llm.base_url else None,
            model=llm.model,
            has_api_key=bool(llm.api_key),
            external_confirmed=llm.external_confirmed,
        ),
    )


@router.get("/status", dependencies=[public()])
def setup_status(session: SessionDep) -> SetupStatus:
    return SetupStatus(
        needs_admin=_user_count(session) == 0,
        settings_configured=_settings_row(session, DEFAULT_TENANT_ID) is not None,
    )


@router.post("/admin", status_code=201, dependencies=[public()])
def create_first_admin(
    body: AdminCreate,
    session: SessionDep,
    signer: Annotated[TokenSigner, Depends(get_token_signer)],
) -> SessionResponse:
    bind = session.get_bind()
    if bind.dialect.name == "postgresql":
        # Serializes concurrent first-run requests so only one Administrator is created.
        session.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": _SETUP_LOCK_KEY})
    if _user_count(session) > 0:
        raise AppError("SETUP_COMPLETE", "errors.setup.complete", status_code=409)
    expected = get_settings().setup_token
    if expected is not None and not hmac.compare_digest(
        (body.setup_token or "").encode(), expected.get_secret_value().encode()
    ):
        raise AppError("SETUP_TOKEN_INVALID", "errors.setup.token_invalid", status_code=403)
    user = create_local_user(
        session, email=body.email, password=body.password, role=Role.ADMIN, actor="setup"
    )
    session.commit()
    token, expires_at = signer.issue_session(user.id, user.tenant_id, "password")
    return SessionResponse(access_token=token, expires_at=expires_at)


def _load(
    session: Session, store_provider: CredentialStoreProvider, tenant: Tenant
) -> dict[str, Any] | None:
    row = _settings_row(session, tenant.id)
    if row is None:
        return None
    plaintext = store_provider().open(tenant, settings_credential_id(tenant.id), row)
    document: dict[str, Any] = json.loads(plaintext)
    return document


@router.get("/settings")
def get_settings_document(
    principal: Admin, session: SessionDep, store_provider: CredentialStoreProviderDep
) -> SettingsOut:
    tenant = _tenant(session, principal.tenant_id)
    document = _load(session, store_provider, tenant)
    return _out(document or {}, configured=document is not None)


@router.put("/settings")
def put_settings(
    body: PlatformSettings,
    principal: Admin,
    session: SessionDep,
    store_provider: CredentialStoreProviderDep,
) -> SettingsOut:
    tenant = _tenant(session, principal.tenant_id)
    previous = _load(session, store_provider, tenant) or {}
    document = body.model_dump(mode="json")
    for section, field in _SECRET_FIELDS:
        if not document[section].get(field):
            document[section][field] = previous.get(section, {}).get(field)
    if body.tls.mode == "provided" and not document["tls"]["private_key_pem"]:
        raise AppError("VALIDATION_ERROR", "errors.setup.tls_private_key_required", status_code=422)
    if body.llm.enabled and body.llm.provider != "ollama" and not document["llm"]["api_key"]:
        # Req 19.2: an external LLM_Provider is used only with an API key.
        raise AppError("VALIDATION_ERROR", "errors.setup.llm_api_key_required", status_code=422)
    store = store_provider()
    subject = settings_credential_id(tenant.id)
    sealed = store.seal(
        tenant, subject, json.dumps(document, separators=(",", ":"), sort_keys=True).encode()
    )
    row = _settings_row(session, tenant.id)
    if row is None:
        sealed.id = subject
        session.add(sealed)
    else:
        row.ciphertext, row.nonce, row.aad = sealed.ciphertext, sealed.nonce, sealed.aad
    AuditLog(session).record(
        "settings.updated",
        principal.email,
        tenant_id=tenant.id,
        tls_mode=body.tls.mode,
        email_notifications=body.notifications.email_enabled,
        webhook_notifications=body.notifications.webhook_enabled,
        llm_provider=body.llm.provider if body.llm.enabled else None,
    )
    session.commit()
    return _out(document, configured=True)
