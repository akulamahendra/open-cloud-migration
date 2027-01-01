"""Shared HTTP plumbing for the Mail_Connectors and Chat connectors (Phases 7 and 8).

:class:`HttpApi` owns one ``httpx.AsyncClient`` (TLS 1.2 or later, no automatic redirects)
and the connector's current :class:`TokenSet`. It sends bearer-authenticated requests, maps
failed responses to :class:`ConnectorError` subclasses through an injected mapper, and runs
the OAuth 2.0 token-endpoint exchange the providers share. The storage connectors predate
this module and keep their own copies of the same logic.

Error mappers: :func:`google_error` (Google APIs and the Google token endpoint) and
:func:`graph_error` (Microsoft Graph, the same mapping the OneDrive connector uses).
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Callable, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx

from .interface import (
    AuthExpiredError,
    AuthRefreshError,
    ConnectorError,
    ItemNotFoundError,
    RateLimitedError,
    TokenSet,
    TransientConnectorError,
)
from .onedrive import error_for_response as graph_error
from .onedrive import parse_retry_after, tls_context

__all__ = [
    "ErrorMapper",
    "HttpApi",
    "Json",
    "format_time",
    "google_error",
    "graph_error",
    "parse_time",
    "token_set",
    "utcnow",
]

type Json = dict[str, Any]
ErrorMapper = Callable[[httpx.Response], ConnectorError]

_GOOGLE_RATE_REASONS: Final = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded", "RESOURCE_EXHAUSTED", "quotaExceeded"}
)
_GOOGLE_CODES: Final = {
    400: "INVALID_REQUEST",
    403: "FORBIDDEN",
    409: "CONFLICT",
    412: "PRECONDITION_FAILED",
    413: "FILE_TOO_LARGE",
}


def utcnow() -> datetime:
    return datetime.now(UTC)


def parse_time(value: object) -> datetime | None:
    """An RFC 3339 timestamp as an aware datetime, or None."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def format_time(value: datetime) -> str:
    """RFC 3339 in UTC with a ``Z`` suffix."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _google_reason(response: httpx.Response) -> tuple[str | None, str]:
    try:
        body = response.json()
    except ValueError:
        return None, ""
    if not isinstance(body, dict):
        return None, ""
    err = body.get("error")
    if isinstance(err, str):  # OAuth token endpoint
        return err, str(body.get("error_description", ""))
    if not isinstance(err, dict):
        return None, ""
    reason: str | None = None
    errors = err.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        raw = errors[0].get("reason")
        reason = str(raw) if raw is not None else None
    if reason is None and err.get("status"):
        reason = str(err["status"])
    return reason, str(err.get("message", ""))


def google_error(response: httpx.Response) -> ConnectorError:
    """Map a failed Google API response to a :class:`ConnectorError`."""
    status = response.status_code
    reason, message = _google_reason(response)
    detail = f"Google HTTP {status}" + (f" {reason}" if reason else "")
    if message:
        detail += f": {message[:200]}"
    retry_after = parse_retry_after(response.headers.get("Retry-After"))
    if status == 401:
        return AuthExpiredError(detail)
    if status == 429 or (status == 403 and reason in _GOOGLE_RATE_REASONS):
        return RateLimitedError(detail, retry_after=retry_after)
    if status == 404:
        return ItemNotFoundError(detail)
    if status >= 500:
        return TransientConnectorError(detail)
    return ConnectorError(detail, code=_GOOGLE_CODES.get(status, f"HTTP_{status}"))


class HttpApi:
    """One provider's HTTP client, bearer token and error mapping."""

    def __init__(
        self,
        *,
        error_mapper: ErrorMapper,
        tokens: TokenSet | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        self.tokens = tokens
        self.tls_context = tls_context()
        self._map = error_mapper
        self._clock = clock
        self._http = httpx.AsyncClient(
            transport=transport,
            verify=self.tls_context,
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    def auth_headers(self, token: str | None = None) -> dict[str, str]:
        if token is None:
            if self.tokens is None:
                raise AuthExpiredError("not authorized")
            token = self.tokens.access_token
        return {"Authorization": f"Bearer {token}"}

    async def request(
        self,
        method: str,
        url: str,
        *,
        auth: bool = True,
        token: str | None = None,
        params: Mapping[str, str] | None = None,
        json: Any = None,
        content: bytes | None = None,
        data: Mapping[str, str] | None = None,
        headers: Mapping[str, str] | None = None,
        ok: frozenset[int] = frozenset(),
    ) -> httpx.Response:
        """Send one request; raise the mapped error unless 2xx or listed in ``ok``."""
        sent = dict(headers or {})
        if auth:
            sent |= self.auth_headers(token)
        try:
            response = await self._http.request(
                method,
                url,
                params=dict(params) if params else None,
                json=json,
                content=content,
                data=dict(data) if data else None,
                headers=sent,
            )
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"network error: {type(exc).__name__}") from None
        if response.is_error and response.status_code not in ok:
            raise self._map(response)
        return response

    async def json(self, method: str, url: str, **kwargs: Any) -> Json:
        response = await self.request(method, url, **kwargs)
        if not response.content:
            return {}
        try:
            body = response.json()
        except ValueError:
            raise ConnectorError("response is not JSON", code="PROVIDER_ERROR") from None
        return body if isinstance(body, dict) else {}

    async def download(
        self,
        url: str,
        chunk_size: int,
        *,
        auth: bool = True,
        params: Mapping[str, str] | None = None,
    ) -> AsyncIterator[bytes]:
        """Stream a response body in chunks of at most ``chunk_size`` bytes."""
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        headers = self.auth_headers() if auth else {}
        try:
            async with self._http.stream(
                "GET", url, params=dict(params) if params else None, headers=headers
            ) as response:
                if response.is_error:
                    await response.aread()
                    raise self._map(response)
                async for chunk in response.aiter_bytes(chunk_size):
                    if chunk:
                        yield chunk
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"network error: {type(exc).__name__}") from None

    async def token_request(
        self, url: str, form: Mapping[str, str], *, refreshing: bool
    ) -> TokenSet:
        """POST ``form`` to an OAuth 2.0 token endpoint and parse the token response."""
        try:
            response = await self._http.post(url, data=dict(form))
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"token endpoint: {type(exc).__name__}") from None
        if response.status_code in (400, 401, 403):
            reason, _ = _google_reason(response)
            detail = reason or f"HTTP {response.status_code}"
            if refreshing:
                raise AuthRefreshError(f"token refresh rejected: {detail}")
            raise ConnectorError(f"authorization rejected: {detail}", code="AUTH_FAILED")
        if response.is_error:
            raise self._map(response)
        try:
            body = response.json()
        except ValueError:
            body = None
        if not isinstance(body, dict):
            raise ConnectorError("token response is not JSON", code="AUTH_FAILED")
        tokens = token_set(body, self._clock())
        if refreshing and tokens.refresh_token is None and self.tokens is not None:
            tokens = TokenSet(
                tokens.access_token, self.tokens.refresh_token, tokens.expires_at, tokens.scopes
            )
        self.tokens = tokens
        return tokens


def token_set(body: Json, now: datetime) -> TokenSet:
    """A :class:`TokenSet` from an OAuth 2.0 token response body."""
    access = body.get("access_token")
    if not isinstance(access, str) or not access:
        raise ConnectorError("token response has no access_token", code="AUTH_FAILED")
    expires_in = body.get("expires_in")
    expires_at = None
    if isinstance(expires_in, int | str) and str(expires_in).isdigit():
        expires_at = now + timedelta(seconds=int(expires_in))
    refresh = body.get("refresh_token")
    scope = body.get("scope")
    scopes = tuple(scope.replace(",", " ").split()) if isinstance(scope, str) else ()
    return TokenSet(access, refresh if isinstance(refresh, str) else None, expires_at, scopes)
