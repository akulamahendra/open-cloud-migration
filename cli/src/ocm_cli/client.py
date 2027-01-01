"""Synchronous HTTP client for ``/api/v1``.

The client sends the token as ``Authorization: Bearer`` only to the configured API URL: it
does not follow redirects and it ignores ``.netrc``. TLS certificates are verified against
the system trust store, or against the configured CA bundle, with TLS 1.2 as the minimum.
Each request carries a fresh ``X-Request-ID`` so an error can be matched to server logs even
when the response has no error envelope.
"""

from __future__ import annotations

import ssl
import uuid
from collections.abc import Generator, Iterable, Iterator
from dataclasses import dataclass
from typing import Any, Final

import httpx

from ocm_cli import __version__
from ocm_cli.config import Settings

__all__ = [
    "ApiClient",
    "ApiError",
    "ServerSentEvent",
    "TransportError",
    "new_request_id",
    "parse_sse",
]

REQUEST_ID_HEADER: Final = "X-Request-ID"
DEFAULT_TIMEOUT: Final = 30.0
# Progress events arrive every few seconds; a silent stream this long is treated as dropped.
STREAM_READ_TIMEOUT: Final = 60.0


def new_request_id() -> str:
    return uuid.uuid4().hex


class ApiError(Exception):
    """A non-2xx response, carrying the server's error envelope."""

    def __init__(self, status: int, code: str, message: str, details: Any, request_id: str) -> None:
        super().__init__(f"{code}: {message}")
        self.status = status
        self.code = code
        self.message = message
        self.details = details
        self.request_id = request_id

    @property
    def is_auth_error(self) -> bool:
        return self.status in (401, 403)

    def envelope(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "code": self.code,
            "message": self.message,
            "details": self.details,
            "request_id": self.request_id,
        }


class TransportError(Exception):
    """The request did not get an HTTP response (DNS, connect, TLS, timeout)."""

    def __init__(self, message: str, request_id: str) -> None:
        super().__init__(message)
        self.message = message
        self.request_id = request_id


@dataclass(frozen=True)
class ServerSentEvent:
    event: str
    data: str


class _BearerAuth(httpx.Auth):
    """Explicit auth also stops httpx from applying ``.netrc`` credentials."""

    def __init__(self, token: str) -> None:
        self._token = token

    def __repr__(self) -> str:
        return "_BearerAuth(<redacted>)"

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response, None]:
        request.headers["Authorization"] = f"Bearer {self._token}"
        yield request


def _ssl_context(settings: Settings) -> ssl.SSLContext:
    cafile = str(settings.ca_bundle) if settings.ca_bundle is not None else None
    ctx = ssl.create_default_context(cafile=cafile)
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def _describe(exc: httpx.HTTPError) -> str:
    if isinstance(exc, httpx.TimeoutException):
        return "request timed out"
    if isinstance(exc, httpx.ConnectError):
        return f"cannot connect: {exc}"
    return f"request failed: {exc}"


def _api_error(response: httpx.Response, request_id: str) -> ApiError:
    rid = response.headers.get(REQUEST_ID_HEADER) or request_id
    try:
        body = response.json()
    except ValueError:
        body = None
    if isinstance(body, dict) and isinstance(body.get("code"), str):
        return ApiError(
            response.status_code,
            body["code"],
            str(body.get("message", "")),
            body.get("details"),
            str(body.get("request_id") or rid),
        )
    return ApiError(
        response.status_code,
        f"HTTP_{response.status_code}",
        response.reason_phrase or "unexpected response",
        None,
        rid,
    )


def parse_sse(lines: Iterable[str]) -> Iterator[ServerSentEvent]:
    """Parse a ``text/event-stream`` body (WHATWG Server-Sent Events)."""
    event = ""
    data: list[str] = []
    for line in lines:
        if line == "":
            if data:
                yield ServerSentEvent(event or "message", "\n".join(data))
            event, data = "", []
            continue
        if line.startswith(":"):
            continue
        name, _, value = line.partition(":")
        value = value.removeprefix(" ")
        if name == "event":
            event = value
        elif name == "data":
            data.append(value)
    if data:
        yield ServerSentEvent(event or "message", "\n".join(data))


class ApiClient:
    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.BaseTransport | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self._http = httpx.Client(
            base_url=settings.api_url,
            auth=_BearerAuth(settings.token),
            headers={"Accept": "application/json", "User-Agent": f"ocm-cli/{__version__}"},
            verify=_ssl_context(settings),
            timeout=timeout,
            follow_redirects=False,
            transport=transport,
        )

    def __enter__(self) -> ApiClient:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def close(self) -> None:
        self._http.close()

    def request(self, method: str, path: str, *, json: Any = None) -> Any:
        request_id = new_request_id()
        try:
            response = self._http.request(
                method, path, json=json, headers={REQUEST_ID_HEADER: request_id}
            )
        except httpx.HTTPError as exc:
            raise TransportError(_describe(exc), request_id) from None
        if not response.is_success:
            raise _api_error(response, request_id)
        try:
            return response.json()
        except ValueError:
            raise ApiError(
                response.status_code,
                "INVALID_RESPONSE",
                "response is not JSON",
                None,
                response.headers.get(REQUEST_ID_HEADER) or request_id,
            ) from None

    def get(self, path: str) -> Any:
        return self.request("GET", path)

    def download(
        self, path: str, *, params: dict[str, str] | None = None
    ) -> tuple[bytes, httpx.Headers]:
        """``GET path`` for a file (CSV, PDF, JSON Lines): the body bytes and the headers."""
        request_id = new_request_id()
        try:
            response = self._http.request(
                "GET",
                path,
                params=params,
                headers={REQUEST_ID_HEADER: request_id, "Accept": "*/*"},
            )
        except httpx.HTTPError as exc:
            raise TransportError(_describe(exc), request_id) from None
        if not response.is_success:
            raise _api_error(response, request_id)
        return response.content, response.headers

    def post(self, path: str, *, json: Any = None) -> Any:
        return self.request("POST", path, json=json)

    def stream_events(
        self, path: str, *, request_id: str | None = None
    ) -> Iterator[ServerSentEvent]:
        """Yield the Server-Sent Events of ``GET path`` until the server ends the stream."""
        rid = request_id or new_request_id()
        timeout = httpx.Timeout(DEFAULT_TIMEOUT, read=STREAM_READ_TIMEOUT)
        try:
            with self._http.stream(
                "GET",
                path,
                headers={REQUEST_ID_HEADER: rid, "Accept": "text/event-stream"},
                timeout=timeout,
            ) as response:
                if not response.is_success:
                    response.read()
                    raise _api_error(response, rid)
                yield from parse_sse(response.iter_lines())
        except httpx.HTTPError as exc:
            raise TransportError(_describe(exc), rid) from None
