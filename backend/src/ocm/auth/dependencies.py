"""FastAPI dependencies that authenticate the caller (Req 26.1).

Credentials arrive as ``Authorization: Bearer <credential>``. A credential starting with
``ocm_pat_`` is an API token; anything else must be a session token from a login.
Missing or invalid credentials give ``401 UNAUTHENTICATED`` with ``WWW-Authenticate: Bearer``.
"""

from __future__ import annotations

from dataclasses import replace
from datetime import UTC, timedelta
from functools import lru_cache
from typing import Annotated

from fastapi import Depends, HTTPException, Request
from sqlalchemy.orm import Session

from ocm.auth.oidc import DiscoveryOidcProvider, OidcProvider
from ocm.auth.rbac import Permission, Role
from ocm.auth.service import Principal, principal_for_api_token, principal_for_user
from ocm.auth.tokens import SessionClaims, TokenSigner, is_api_token
from ocm.config import get_settings
from ocm.db.isolation import bind_scope
from ocm.db.models import Tenant, User
from ocm.db.session import get_session

__all__ = ["SessionDep", "get_oidc_provider", "get_principal", "get_token_signer"]

SessionDep = Annotated[Session, Depends(get_session)]


@lru_cache
def get_token_signer() -> TokenSigner:
    settings = get_settings()
    secret = settings.session_secret.get_secret_value() if settings.session_secret else None
    return TokenSigner.from_settings(secret, settings.session_ttl_minutes)


@lru_cache
def get_oidc_provider() -> OidcProvider | None:
    settings = get_settings()
    if not (settings.oidc_issuer and settings.oidc_client_id and settings.oidc_redirect_uri):
        return None
    secret = settings.oidc_client_secret
    return DiscoveryOidcProvider(
        issuer=settings.oidc_issuer,
        client_id=settings.oidc_client_id,
        client_secret=secret.get_secret_value() if secret else None,
        redirect_uri=settings.oidc_redirect_uri,
        scopes=settings.oidc_scopes,
    )


def _unauthenticated() -> HTTPException:
    return HTTPException(
        status_code=401, detail="errors.unauthenticated", headers={"WWW-Authenticate": "Bearer"}
    )


def _bearer(request: Request) -> str | None:
    header = request.headers.get("Authorization")
    if header is None:
        return None
    scheme, _, credential = header.partition(" ")
    credential = credential.strip()
    if scheme.lower() != "bearer" or not credential or len(credential) > 4096:
        return None
    return credential


def _revoked(user: User, claims: SessionClaims) -> bool:
    """A session issued before the user signed out (sessions_valid_after) is rejected.
    ``iat`` has whole-second precision."""
    cutoff = user.sessions_valid_after
    if cutoff is None:
        return False
    if cutoff.tzinfo is None:
        cutoff = cutoff.replace(tzinfo=UTC)
    if cutoff.microsecond:
        # Round up: a token issued earlier in the same second must not survive sign-out
        # (at worst a sign-in in that same second has to be repeated).
        cutoff = cutoff.replace(microsecond=0) + timedelta(seconds=1)
    return claims.issued_at is None or claims.issued_at < cutoff


def get_principal(
    request: Request,
    session: SessionDep,
    signer: Annotated[TokenSigner, Depends(get_token_signer)],
) -> Principal:
    credential = _bearer(request)
    if credential is None:
        raise _unauthenticated()
    if is_api_token(credential):
        principal = principal_for_api_token(session, credential)
        if principal is None:
            raise _unauthenticated()
        bind_scope(session, principal.tenant_id)
        return principal
    claims = signer.verify_session(credential)
    if claims is None:
        raise _unauthenticated()
    user = session.get(User, claims.user_id)
    if user is None or user.tenant_id != claims.tenant_id or _revoked(user, claims):
        raise _unauthenticated()
    principal = principal_for_user(user, claims.method)
    if claims.workspace is not None:
        if (
            not get_settings().msp_enabled
            or user.role is not Role.MSP_ADMIN
            or session.get(Tenant, claims.workspace) is None
        ):
            raise _unauthenticated()
        principal = replace(
            principal,
            tenant_id=claims.workspace,
            permissions=principal.permissions - {Permission.TOKENS_SELF},
        )
    if not (user.role is Role.MSP_ADMIN and request.url.path.startswith("/auth/tenants")):
        bind_scope(session, principal.tenant_id)
    request.state.session_claims = claims
    return principal
