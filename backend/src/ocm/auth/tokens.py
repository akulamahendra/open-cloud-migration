"""Bearer credentials: role-scoped API tokens and signed session tokens.

API tokens (Req 26.6) are for the CLI and automation. The plaintext ``ocm_pat_<random>`` is
shown once; only its SHA-256 digest is stored (the token has 256 bits of entropy, so a fast
hash is sufficient and allows lookup by digest). A token carries a role no stronger than its
owner's, and its effective permissions are re-intersected with the owner's current role on
every request, so demoting a user also limits their tokens.

Session tokens are HS256 JWTs issued after a local or OIDC login. They name the user only;
the role is read from the database on every request.
"""

from __future__ import annotations

import hashlib
import secrets
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import jwt
import structlog

__all__ = [
    "API_TOKEN_PREFIX",
    "SessionClaims",
    "TokenSigner",
    "generate_api_token",
    "hash_api_token",
    "is_api_token",
]

API_TOKEN_PREFIX: Final = "ocm_pat_"  # noqa: S105 - public prefix, not a secret
_ISSUER: Final = "ocm"
_SESSION_AUDIENCE: Final = "ocm-session"
_ALGORITHM: Final = "HS256"
_MIN_SECRET_BYTES: Final = 32

log = structlog.get_logger(__name__)


def generate_api_token() -> tuple[str, str]:
    """Returns ``(plaintext, digest)``."""
    plaintext = API_TOKEN_PREFIX + secrets.token_urlsafe(32)
    return plaintext, hash_api_token(plaintext)


def hash_api_token(plaintext: str) -> str:
    return hashlib.sha256(plaintext.encode("utf-8")).hexdigest()


def is_api_token(credential: str) -> bool:
    return credential.startswith(API_TOKEN_PREFIX)


@dataclass(frozen=True, slots=True)
class SessionClaims:
    user_id: uuid.UUID
    tenant_id: uuid.UUID
    method: str  # "password" or "oidc"
    expires_at: datetime
    workspace: uuid.UUID | None = None
    issued_at: datetime | None = None


class TokenSigner:
    """Signs and verifies session tokens and short-lived purpose-bound blobs (OIDC state)."""

    def __init__(self, secret: bytes, *, session_ttl: timedelta = timedelta(hours=12)) -> None:
        if len(secret) < _MIN_SECRET_BYTES:
            raise ValueError(f"session secret must be at least {_MIN_SECRET_BYTES} bytes")
        self._secret = secret
        self.session_ttl = session_ttl

    @classmethod
    def from_settings(cls, secret: str | None, ttl_minutes: int) -> TokenSigner:
        if secret is None:
            log.warning("session_secret_unset", detail="using a random per-process key")
            key = secrets.token_bytes(32)
        else:
            key = secret.encode("utf-8")
        return cls(key, session_ttl=timedelta(minutes=ttl_minutes))

    def issue_session(
        self,
        user_id: uuid.UUID,
        tenant_id: uuid.UUID,
        method: str,
        *,
        now: datetime | None = None,
        workspace: uuid.UUID | None = None,
        expires_limit: datetime | None = None,
    ) -> tuple[str, datetime]:
        issued = now or datetime.now(UTC)
        expires = issued + self.session_ttl
        if expires_limit is not None:
            expires = min(expires, expires_limit)
        claims = {
            "sub": str(user_id),
            "tid": str(tenant_id),
            "amr": method,
            "iat": issued,
            "exp": expires,
        }
        if workspace is not None:
            claims["workspace"] = str(workspace)
        return self.sign(_SESSION_AUDIENCE, claims), expires

    def verify_session(self, token: str) -> SessionClaims | None:
        claims = self.verify(_SESSION_AUDIENCE, token, required=("sub", "tid", "amr", "exp"))
        if claims is None:
            return None
        try:
            return SessionClaims(
                user_id=uuid.UUID(claims["sub"]),
                tenant_id=uuid.UUID(claims["tid"]),
                method=str(claims["amr"]),
                workspace=uuid.UUID(claims["workspace"]) if "workspace" in claims else None,
                expires_at=datetime.fromtimestamp(claims["exp"], UTC),
                issued_at=(datetime.fromtimestamp(claims["iat"], UTC) if "iat" in claims else None),
            )
        except (TypeError, ValueError):
            return None

    def sign(self, audience: str, claims: dict[str, Any]) -> str:
        return jwt.encode(
            {**claims, "iss": _ISSUER, "aud": audience}, self._secret, algorithm=_ALGORITHM
        )

    def verify(
        self, audience: str, token: str, *, required: tuple[str, ...] = ("exp",)
    ) -> dict[str, Any] | None:
        try:
            claims: dict[str, Any] = jwt.decode(
                token,
                self._secret,
                algorithms=[_ALGORITHM],
                audience=audience,
                issuer=_ISSUER,
                options={"require": ["exp", "iss", "aud", *required]},
            )
        except jwt.InvalidTokenError:
            return None
        return claims
