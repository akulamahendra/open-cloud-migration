"""OIDC single sign-on (Req 26.2): provider interface and a discovery-based implementation.

The login flow is authorization code with PKCE (S256) and a nonce. The API never stores
flow state: ``/auth/oidc/start`` returns a signed, ten-minute ``state_token`` holding the
state, nonce, and PKCE verifier, and the SPA or CLI sends it back with the code.

:class:`OidcProvider` is the seam tests replace; :class:`DiscoveryOidcProvider` talks to a
real IdP through its ``/.well-known/openid-configuration`` document and validates the ID
token signature (JWKS), issuer, audience, expiry, and nonce.
"""

from __future__ import annotations

import base64
import hashlib
import json
import secrets
from dataclasses import dataclass
from typing import Any, Final, Protocol
from urllib.parse import urlencode

import httpx
import jwt

from ocm.compliance.tls import tls_context

__all__ = [
    "DiscoveryOidcProvider",
    "OidcError",
    "OidcIdentity",
    "OidcProvider",
    "new_flow_secrets",
    "pkce_challenge",
]

_ALLOWED_ALGS: Final = frozenset({"RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256"})
_LEEWAY_SECONDS: Final = 60


class OidcError(Exception):
    """The IdP response could not be trusted or used. The message is safe to log."""


@dataclass(frozen=True, slots=True)
class OidcIdentity:
    subject: str
    email: str | None
    email_verified: bool


class OidcProvider(Protocol):
    def authorization_url(self, *, state: str, nonce: str, code_challenge: str) -> str: ...

    def exchange_code(self, *, code: str, code_verifier: str, nonce: str) -> OidcIdentity: ...


@dataclass(frozen=True, slots=True)
class FlowSecrets:
    state: str
    nonce: str
    code_verifier: str


def new_flow_secrets() -> FlowSecrets:
    return FlowSecrets(
        state=secrets.token_urlsafe(24),
        nonce=secrets.token_urlsafe(24),
        code_verifier=secrets.token_urlsafe(48),
    )


def pkce_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


class DiscoveryOidcProvider:
    def __init__(
        self,
        *,
        issuer: str,
        client_id: str,
        client_secret: str | None,
        redirect_uri: str,
        scopes: str = "openid email profile",
        http: httpx.Client | None = None,
    ) -> None:
        self.issuer = issuer.rstrip("/")
        self.client_id = client_id
        self._client_secret = client_secret
        self.redirect_uri = redirect_uri
        self.scopes = scopes
        self._http = http or httpx.Client(timeout=10.0, verify=tls_context())
        self._metadata: dict[str, Any] | None = None

    def _discover(self) -> dict[str, Any]:
        if self._metadata is None:
            doc = self._get_json(f"{self.issuer}/.well-known/openid-configuration")
            if str(doc.get("issuer", "")).rstrip("/") != self.issuer:
                raise OidcError("discovery issuer does not match the configured issuer")
            for key in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
                if not isinstance(doc.get(key), str):
                    raise OidcError(f"discovery document lacks {key}")
            self._metadata = doc
        return self._metadata

    def authorization_url(self, *, state: str, nonce: str, code_challenge: str) -> str:
        endpoint = str(self._discover()["authorization_endpoint"])
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "scope": self.scopes,
                "state": state,
                "nonce": nonce,
                "code_challenge": code_challenge,
                "code_challenge_method": "S256",
            }
        )
        separator = "&" if "?" in endpoint else "?"
        return f"{endpoint}{separator}{query}"

    def exchange_code(self, *, code: str, code_verifier: str, nonce: str) -> OidcIdentity:
        meta = self._discover()
        form = {
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": self.redirect_uri,
            "code_verifier": code_verifier,
            "client_id": self.client_id,
        }
        endpoint = str(meta["token_endpoint"])
        try:
            if self._client_secret:  # client_secret_basic
                auth = httpx.BasicAuth(self.client_id, self._client_secret)
                response = self._http.post(endpoint, data=form, auth=auth)
            else:  # public client relying on PKCE
                response = self._http.post(endpoint, data=form)
        except httpx.HTTPError as exc:
            raise OidcError(f"token request failed: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise OidcError(f"token endpoint returned HTTP {response.status_code}")
        id_token = _json(response).get("id_token")
        if not isinstance(id_token, str):
            raise OidcError("token response has no id_token")
        claims = self._validate_id_token(id_token, nonce)
        email = claims.get("email")
        return OidcIdentity(
            subject=str(claims["sub"]),
            email=email if isinstance(email, str) and email else None,
            email_verified=claims.get("email_verified") is True,
        )

    def _validate_id_token(self, id_token: str, nonce: str) -> dict[str, Any]:
        try:
            header = jwt.get_unverified_header(id_token)
        except jwt.InvalidTokenError as exc:
            raise OidcError("id_token is malformed") from exc
        alg = header.get("alg")
        if alg not in _ALLOWED_ALGS:
            raise OidcError("id_token uses a disallowed algorithm")
        jwks = self._get_json(str(self._discover()["jwks_uri"]))
        try:
            key_set = jwt.PyJWKSet.from_dict(jwks)
        except jwt.PyJWTError as exc:
            raise OidcError("JWKS is invalid") from exc
        kid = header.get("kid")
        candidates = [k for k in key_set.keys if kid is None or k.key_id == kid]
        if not candidates:
            raise OidcError("no JWKS key matches the id_token kid")
        try:
            claims: dict[str, Any] = jwt.decode(
                id_token,
                candidates[0].key,
                algorithms=[alg],
                audience=self.client_id,
                issuer=str(self._discover()["issuer"]),
                leeway=_LEEWAY_SECONDS,
                options={"require": ["exp", "iat", "iss", "aud", "sub"]},
            )
        except jwt.InvalidTokenError as exc:
            raise OidcError(f"id_token rejected: {type(exc).__name__}") from exc
        if not secrets.compare_digest(str(claims.get("nonce", "")), nonce):
            raise OidcError("id_token nonce does not match")
        azp = claims.get("azp")
        if isinstance(claims.get("aud"), list) and len(claims["aud"]) > 1 and azp != self.client_id:
            raise OidcError("id_token azp does not match the client")
        return claims

    def _get_json(self, url: str) -> dict[str, Any]:
        try:
            response = self._http.get(url)
        except httpx.HTTPError as exc:
            raise OidcError(f"request to IdP failed: {type(exc).__name__}") from exc
        if response.status_code != 200:
            raise OidcError(f"IdP returned HTTP {response.status_code}")
        return _json(response)


def _json(response: httpx.Response) -> dict[str, Any]:
    try:
        data = response.json()
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise OidcError("IdP returned invalid JSON") from exc
    if not isinstance(data, dict):
        raise OidcError("IdP returned a non-object JSON body")
    return data
