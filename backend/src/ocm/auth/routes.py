"""Authentication API: local login, OIDC login, current user, and API tokens."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from typing import Annotated, Final

import structlog
from fastapi import APIRouter, Depends, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError

from ocm.audit import AuditLog
from ocm.auth.dependencies import SessionDep, get_oidc_provider, get_token_signer
from ocm.auth.oidc import OidcError, OidcProvider, new_flow_secrets, pkce_challenge
from ocm.auth.rbac import Permission, Role
from ocm.auth.registry import public, requires
from ocm.auth.service import (
    Principal,
    authenticate_local,
    issue_api_token,
    list_api_tokens,
    resolve_oidc_user,
    revoke_api_token,
)
from ocm.auth.throttle import LoginThrottle
from ocm.auth.tokens import SessionClaims, TokenSigner
from ocm.config import get_settings
from ocm.db.models import ItemStatus, MigrationItem, MigrationJob, Tenant, User
from ocm.errors import AppError

__all__ = ["router"]

_STATE_AUDIENCE: Final = "ocm-oidc-state"
_STATE_TTL: Final = timedelta(minutes=10)

log = structlog.get_logger(__name__)
router = APIRouter(prefix="/auth", tags=["auth"])

SignerDep = Annotated[TokenSigner, Depends(get_token_signer)]
OidcDep = Annotated[OidcProvider | None, Depends(get_oidc_provider)]


class _Body(BaseModel):
    model_config = ConfigDict(extra="forbid")


class LoginRequest(_Body):
    email: str = Field(min_length=3, max_length=320)
    password: str = Field(min_length=1, max_length=1024)


class SessionResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"  # noqa: S105 - OAuth token type, not a secret
    expires_at: datetime


class OidcStartResponse(BaseModel):
    authorization_url: str
    state_token: str


class OidcCallbackRequest(_Body):
    code: str = Field(min_length=1, max_length=4096)
    state: str = Field(min_length=1, max_length=512)
    state_token: str = Field(min_length=1, max_length=4096)


class MeResponse(BaseModel):
    id: uuid.UUID
    tenant_id: uuid.UUID
    email: str
    role: Role
    method: str
    permissions: list[Permission]
    msp_enabled: bool | None = None
    branding_name: str | None = None


class CreateTokenRequest(_Body):
    role: Role | None = None
    expires_in_days: int | None = Field(default=None, ge=1, le=365)


class ApiTokenInfo(BaseModel):
    id: uuid.UUID
    role: Role
    expires_at: datetime | None
    created_at: datetime | None


class CreatedApiToken(ApiTokenInfo):
    token: str = Field(description="Shown once; store it securely.")


def _session_response(
    signer: TokenSigner, user_id: uuid.UUID, tenant_id: uuid.UUID, method: str
) -> SessionResponse:
    token, expires_at = signer.issue_session(user_id, tenant_id, method)
    return SessionResponse(access_token=token, expires_at=expires_at)


def _client_address(request: Request) -> str | None:
    return request.client.host if request.client else None


def _throttle(request: Request) -> LoginThrottle:
    throttle = getattr(request.app.state, "login_throttle", None)
    if throttle is None:
        throttle = request.app.state.login_throttle = LoginThrottle()
    return throttle


@router.post("/login", dependencies=[public()])
def login(
    body: LoginRequest, request: Request, session: SessionDep, signer: SignerDep
) -> SessionResponse:
    throttle = _throttle(request)
    keys = throttle.keys(body.email, _client_address(request))
    wait = throttle.retry_after(keys)
    if wait is not None:
        log.warning("login_throttled", retry_after=wait)
        raise AppError(
            "TOO_MANY_ATTEMPTS",
            "errors.auth.too_many_attempts",
            status_code=429,
            details={"retry_after": wait},
            headers={"Retry-After": str(wait)},
        )
    try:
        user = authenticate_local(session, email=body.email, password=body.password)
    except AppError:
        throttle.failure(keys)
        session.commit()  # keep the auth.login_failed audit entry
        raise
    throttle.success(body.email)
    session.commit()
    return _session_response(signer, user.id, user.tenant_id, "password")


@router.post("/logout", status_code=204)
def logout(
    request: Request,
    principal: Annotated[Principal, requires(Permission.SELF_READ)],
    session: SessionDep,
) -> Response:
    """End every session of the signed-in user (all browsers). API tokens are revoked
    separately, and calling this with an API token changes nothing."""
    claims = getattr(request.state, "session_claims", None)
    if isinstance(claims, SessionClaims):
        user = session.get(User, claims.user_id)
        if user is not None:
            user.sessions_valid_after = datetime.now(UTC)
            AuditLog(session).record("auth.logout", user.email, tenant_id=principal.tenant_id)
            session.commit()
    return Response(status_code=204)


def _require_oidc(provider: OidcProvider | None) -> OidcProvider:
    if provider is None:
        raise AppError("OIDC_NOT_CONFIGURED", "errors.auth.oidc_not_configured", status_code=404)
    return provider


@router.post("/oidc/start", dependencies=[public()])
def oidc_start(signer: SignerDep, provider: OidcDep) -> OidcStartResponse:
    oidc = _require_oidc(provider)
    flow = new_flow_secrets()
    try:
        url = oidc.authorization_url(
            state=flow.state, nonce=flow.nonce, code_challenge=pkce_challenge(flow.code_verifier)
        )
    except OidcError as exc:
        log.warning("oidc_start_failed", reason=str(exc))
        raise AppError("OIDC_UNAVAILABLE", "errors.auth.oidc_unavailable", status_code=503) from exc
    state_token = signer.sign(
        _STATE_AUDIENCE,
        {
            "state": flow.state,
            "nonce": flow.nonce,
            "cv": flow.code_verifier,
            "exp": datetime.now(UTC) + _STATE_TTL,
        },
    )
    return OidcStartResponse(authorization_url=url, state_token=state_token)


@router.post("/oidc/callback", dependencies=[public()])
def oidc_callback(
    body: OidcCallbackRequest, session: SessionDep, signer: SignerDep, provider: OidcDep
) -> SessionResponse:
    oidc = _require_oidc(provider)
    claims = signer.verify(_STATE_AUDIENCE, body.state_token, required=("state", "nonce", "cv"))
    if claims is None or claims["state"] != body.state:
        raise AppError("OIDC_STATE_INVALID", "errors.auth.oidc_state_invalid", status_code=400)
    try:
        identity = oidc.exchange_code(
            code=body.code, code_verifier=str(claims["cv"]), nonce=str(claims["nonce"])
        )
    except OidcError as exc:
        log.warning("oidc_exchange_failed", reason=str(exc))
        raise AppError(
            "OIDC_LOGIN_FAILED", "errors.auth.oidc_login_failed", status_code=401
        ) from exc
    role_setting = get_settings().oidc_auto_provision_role
    try:
        user = resolve_oidc_user(
            session, identity, auto_provision_role=Role(role_setting) if role_setting else None
        )
    except AppError:
        session.commit()  # keep the auth.login_failed audit entry
        raise
    session.commit()
    return _session_response(signer, user.id, user.tenant_id, "oidc")


@router.get("/me")
def me(
    principal: Annotated[Principal, requires(Permission.SELF_READ)], session: SessionDep
) -> MeResponse:
    enabled = get_settings().msp_enabled
    tenant = session.get(Tenant, principal.tenant_id) if enabled else None
    return MeResponse(
        id=principal.user_id,
        tenant_id=principal.tenant_id,
        email=principal.email,
        role=principal.role,
        method=principal.method,
        permissions=sorted(principal.permissions),
        msp_enabled=enabled,
        branding_name=tenant.branding_name if tenant else None,
    )


@router.get("/tokens")
def get_tokens(
    session: SessionDep, principal: Annotated[Principal, requires(Permission.TOKENS_SELF)]
) -> list[ApiTokenInfo]:
    return [
        ApiTokenInfo(id=t.id, role=t.role, expires_at=t.expires_at, created_at=t.created_at)
        for t in list_api_tokens(session, principal)
    ]


@router.post("/tokens", status_code=201)
def create_token(
    body: CreateTokenRequest,
    session: SessionDep,
    principal: Annotated[Principal, requires(Permission.TOKENS_SELF)],
) -> CreatedApiToken:
    lifetime = timedelta(days=body.expires_in_days) if body.expires_in_days else None
    issued = issue_api_token(session, principal, role=body.role, lifetime=lifetime)
    session.commit()
    return CreatedApiToken(
        id=issued.token.id,
        role=issued.token.role,
        expires_at=issued.token.expires_at,
        created_at=issued.token.created_at,
        token=issued.plaintext,
    )


@router.delete("/tokens/{token_id}", status_code=204)
def delete_token(
    token_id: uuid.UUID,
    session: SessionDep,
    principal: Annotated[Principal, requires(Permission.TOKENS_SELF)],
) -> Response:
    revoke_api_token(session, principal, token_id)
    session.commit()
    return Response(status_code=204)


class TenantCreate(_Body):
    name: str = Field(min_length=1, max_length=200)
    slug: str = Field(pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    branding_name: str | None = Field(default=None, max_length=200)
    worker_quota: int | None = Field(default=None, ge=1, le=10000)


class TenantUsage(TenantCreate):
    id: uuid.UUID
    jobs: int
    completed_items: int = 0
    completed_bytes: int = 0


Manager = Annotated[Principal, requires(Permission.TENANTS_MANAGE)]


def _require_msp(principal: Principal) -> None:
    if not get_settings().msp_enabled or principal.method == "api_token":
        raise AppError("MSP_DISABLED", "errors.msp_disabled", status_code=403)


@router.get("/tenants")
def tenants(principal: Manager, session: SessionDep) -> list[TenantUsage]:
    _require_msp(principal)
    usage = {
        tid: (n, size)
        for tid, n, size in session.execute(
            select(
                MigrationItem.tenant_id,
                func.count(MigrationItem.id),
                func.coalesce(func.sum(MigrationItem.size), 0),
            )
            .where(MigrationItem.status == ItemStatus.DONE)
            .group_by(MigrationItem.tenant_id)
        )
    }
    rows = session.execute(
        select(Tenant, func.count(MigrationJob.id))
        .outerjoin(MigrationJob, MigrationJob.tenant_id == Tenant.id)
        .group_by(Tenant.id)
        .order_by(Tenant.name)
    )
    return [
        TenantUsage(
            id=t.id,
            name=t.name,
            slug=t.slug,
            branding_name=t.branding_name,
            worker_quota=t.worker_quota,
            jobs=count,
            completed_items=usage.get(t.id, (0, 0))[0],
            completed_bytes=usage.get(t.id, (0, 0))[1],
        )
        for t, count in rows
    ]


@router.post("/tenants", status_code=201)
def create_tenant(body: TenantCreate, principal: Manager, session: SessionDep) -> TenantUsage:
    _require_msp(principal)
    tenant = Tenant(**body.model_dump())
    session.add(tenant)
    try:
        session.flush()
    except IntegrityError:
        session.rollback()
        raise AppError("TENANT_CONFLICT", "errors.tenant_conflict", status_code=409) from None
    result = TenantUsage(id=tenant.id, jobs=0, **body.model_dump())
    AuditLog(session).record(
        "tenant.create", principal.email, tenant_id=principal.tenant_id, target=str(tenant.id)
    )
    session.commit()
    return result


@router.post("/tenants/{tenant_id}/switch")
def switch_tenant(
    tenant_id: uuid.UUID,
    request: Request,
    principal: Manager,
    session: SessionDep,
    signer: SignerDep,
) -> SessionResponse:
    _require_msp(principal)
    claims: SessionClaims = request.state.session_claims
    if session.get(Tenant, tenant_id) is None:
        raise AppError("TENANT_NOT_FOUND", "errors.tenant_not_found", status_code=404)
    token, expires = signer.issue_session(
        claims.user_id,
        claims.tenant_id,
        claims.method,
        workspace=tenant_id if tenant_id != claims.tenant_id else None,
        expires_limit=claims.expires_at,
    )
    AuditLog(session).record(
        "tenant.switch",
        principal.email,
        tenant_id=tenant_id,
        previous=str(principal.tenant_id),
        home=str(claims.tenant_id),
    )
    session.commit()
    return SessionResponse(access_token=token, expires_at=expires)
