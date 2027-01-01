"""Account, login, and API-token operations. No web-framework dependency.

Failures raise :class:`~ocm.errors.AppError` with stable codes. Security-relevant actions are
written to the Audit_Log inside the caller's transaction.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final

from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.audit import AuditLog
from ocm.auth.oidc import OidcIdentity
from ocm.auth.passwords import hash_password, verify_dummy, verify_password
from ocm.auth.rbac import Permission, Role, permissions_for, role_grants
from ocm.auth.tokens import generate_api_token, hash_api_token
from ocm.db.models import DEFAULT_TENANT_ID, ApiToken, User
from ocm.errors import AppError

__all__ = [
    "IssuedApiToken",
    "Principal",
    "authenticate_local",
    "create_local_user",
    "issue_api_token",
    "list_api_tokens",
    "normalize_email",
    "principal_for_api_token",
    "principal_for_user",
    "resolve_oidc_user",
    "revoke_api_token",
]

MAX_TOKEN_LIFETIME: Final = timedelta(days=365)


@dataclass(frozen=True, slots=True)
class Principal:
    """The authenticated caller of a request."""

    user_id: uuid.UUID
    tenant_id: uuid.UUID
    email: str
    role: Role
    permissions: frozenset[Permission]
    method: str  # "password", "oidc", or "api_token"
    token_id: uuid.UUID | None = None

    def can(self, permission: Permission) -> bool:
        return permission in self.permissions


@dataclass(frozen=True, slots=True)
class IssuedApiToken:
    token: ApiToken
    plaintext: str


def normalize_email(email: str) -> str:
    return email.strip().lower()


def _aware(ts: datetime) -> datetime:
    # SQLite returns naive datetimes; the platform stores UTC.
    return ts.replace(tzinfo=UTC) if ts.tzinfo is None else ts


def create_local_user(
    session: Session,
    *,
    email: str,
    password: str,
    role: Role,
    actor: str,
    tenant_id: uuid.UUID = DEFAULT_TENANT_ID,
) -> User:
    normalized = normalize_email(email)
    if "@" not in normalized:
        raise AppError("VALIDATION_ERROR", "errors.auth.invalid_email", status_code=422)
    if session.scalar(select(User.id).where(User.tenant_id == tenant_id, User.email == normalized)):
        raise AppError("USER_EXISTS", "errors.auth.user_exists", status_code=409)
    try:
        password_hash = hash_password(password)
    except ValueError as exc:
        raise AppError("WEAK_PASSWORD", str(exc), status_code=422) from exc
    user = User(tenant_id=tenant_id, email=normalized, password_hash=password_hash, role=role)
    session.add(user)
    session.flush()
    AuditLog(session).record(
        "user.created", actor, tenant_id=tenant_id, user_id=str(user.id), role=role.value
    )
    return user


def authenticate_local(
    session: Session, *, email: str, password: str, tenant_id: uuid.UUID = DEFAULT_TENANT_ID
) -> User:
    normalized = normalize_email(email)
    user = session.scalar(select(User).where(User.tenant_id == tenant_id, User.email == normalized))
    if user is None or user.password_hash is None:
        verify_dummy(password)
        valid, needs_rehash = False, False
    else:
        valid, needs_rehash = verify_password(user.password_hash, password)
    audit = AuditLog(session)
    if user is None or not valid:
        audit.record("auth.login_failed", normalized or "anonymous", tenant_id=tenant_id)
        raise AppError("INVALID_CREDENTIALS", "errors.auth.invalid_credentials", status_code=401)
    if needs_rehash:
        user.password_hash = hash_password(password)
    audit.record("auth.login", user.email, tenant_id=tenant_id, method="password")
    return user


def resolve_oidc_user(
    session: Session,
    identity: OidcIdentity,
    *,
    auto_provision_role: Role | None,
    tenant_id: uuid.UUID = DEFAULT_TENANT_ID,
) -> User:
    """Maps an IdP identity to a User.

    Order: existing link by ``sub``; then a verified email that matches an unlinked account;
    then auto-provisioning when configured. Unverified emails never link to existing accounts.
    """
    audit = AuditLog(session)
    user = session.scalar(
        select(User).where(User.tenant_id == tenant_id, User.oidc_sub == identity.subject)
    )
    if user is None and identity.email and identity.email_verified:
        email = normalize_email(identity.email)
        candidate = session.scalar(
            select(User).where(User.tenant_id == tenant_id, User.email == email)
        )
        if candidate is not None:
            if candidate.oidc_sub is not None:
                raise AppError(
                    "OIDC_USER_NOT_ALLOWED", "errors.auth.oidc_conflict", status_code=403
                )
            candidate.oidc_sub = identity.subject
            audit.record("user.oidc_linked", email, tenant_id=tenant_id, user_id=str(candidate.id))
            user = candidate
        elif auto_provision_role is not None:
            if auto_provision_role in (Role.ADMIN, Role.MSP_ADMIN):
                raise ValueError("OIDC auto-provisioning must not grant an administrator role")
            user = User(
                tenant_id=tenant_id,
                email=email,
                oidc_sub=identity.subject,
                role=auto_provision_role,
            )
            session.add(user)
            session.flush()
            audit.record(
                "user.created",
                "oidc",
                tenant_id=tenant_id,
                user_id=str(user.id),
                role=auto_provision_role.value,
            )
    if user is None:
        audit.record("auth.login_failed", "oidc", tenant_id=tenant_id, reason="no_account")
        raise AppError("OIDC_USER_NOT_ALLOWED", "errors.auth.oidc_not_allowed", status_code=403)
    audit.record("auth.login", user.email, tenant_id=tenant_id, method="oidc")
    return user


def principal_for_user(user: User, method: str) -> Principal:
    return Principal(
        user_id=user.id,
        tenant_id=user.tenant_id,
        email=user.email,
        role=user.role,
        permissions=permissions_for(user.role),
        method=method,
    )


def principal_for_api_token(
    session: Session, plaintext: str, *, now: datetime | None = None
) -> Principal | None:
    token = session.scalar(select(ApiToken).where(ApiToken.hash == hash_api_token(plaintext)))
    if token is None:
        return None
    if token.expires_at is not None and _aware(token.expires_at) <= (now or datetime.now(UTC)):
        return None
    user = session.get(User, token.user_id)
    if user is None or user.tenant_id != token.tenant_id:
        return None
    return Principal(
        user_id=user.id,
        tenant_id=user.tenant_id,
        email=user.email,
        role=token.role,
        permissions=permissions_for(token.role) & permissions_for(user.role),
        method="api_token",
        token_id=token.id,
    )


def issue_api_token(
    session: Session,
    principal: Principal,
    *,
    role: Role | None = None,
    lifetime: timedelta | None = None,
    now: datetime | None = None,
) -> IssuedApiToken:
    """Creates a token for the caller, scoped to ``role`` (default: the caller's role).

    A token cannot carry more permissions than the caller holds, and a token cannot mint
    a token that outlives or outranks it.
    """
    requested = role or principal.role
    if not permissions_for(requested) <= principal.permissions or not role_grants(
        principal.role, requested
    ):
        raise AppError("FORBIDDEN", "errors.auth.token_role_exceeds_caller", status_code=403)
    if lifetime is not None and not timedelta(0) < lifetime <= MAX_TOKEN_LIFETIME:
        raise AppError("VALIDATION_ERROR", "errors.auth.token_lifetime", status_code=422)
    issued_at = now or datetime.now(UTC)
    expires_at = issued_at + (lifetime or MAX_TOKEN_LIFETIME)
    if principal.token_id is not None:
        parent = session.get(ApiToken, principal.token_id)
        if parent is not None and parent.expires_at is not None:
            expires_at = min(expires_at, _aware(parent.expires_at))
    plaintext, digest = generate_api_token()
    token = ApiToken(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        role=requested,
        hash=digest,
        expires_at=expires_at,
    )
    session.add(token)
    session.flush()
    AuditLog(session).record(
        "api_token.created",
        principal.email,
        tenant_id=principal.tenant_id,
        token_id=str(token.id),
        role=requested.value,
    )
    return IssuedApiToken(token=token, plaintext=plaintext)


def list_api_tokens(session: Session, principal: Principal) -> Sequence[ApiToken]:
    return session.scalars(
        select(ApiToken)
        .where(ApiToken.tenant_id == principal.tenant_id, ApiToken.user_id == principal.user_id)
        .order_by(ApiToken.created_at)
    ).all()


def revoke_api_token(session: Session, principal: Principal, token_id: uuid.UUID) -> None:
    token = session.get(ApiToken, token_id)
    if (
        token is None
        or token.user_id != principal.user_id
        or token.tenant_id != principal.tenant_id
    ):
        raise AppError("NOT_FOUND", "errors.auth.token_not_found", status_code=404)
    session.delete(token)
    session.flush()
    AuditLog(session).record(
        "api_token.revoked", principal.email, tenant_id=principal.tenant_id, token_id=str(token_id)
    )
