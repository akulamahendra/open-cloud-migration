"""Request IDs and error-envelope responses for the FastAPI app.

:class:`RequestIdMiddleware` assigns each HTTP request an ID (taken from a
well-formed incoming ``X-Request-ID`` header or generated), binds it to the
structlog context, echoes it in the response header, and turns any unhandled
exception into a ``500 INTERNAL_ERROR`` envelope without leaking its text.
The exception handlers render :class:`~ocm.errors.AppError`, HTTP errors, and
request validation errors as :class:`~ocm.errors.ErrorEnvelope`.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from contextvars import ContextVar
from http import HTTPStatus
from typing import Any, Final

import structlog
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from ocm.errors import AppError, ErrorEnvelope

REQUEST_ID_HEADER: Final = "X-Request-ID"
_VALID_REQUEST_ID: Final = re.compile(r"[A-Za-z0-9._-]{1,128}")
_request_id: ContextVar[str | None] = ContextVar("ocm_request_id", default=None)

_STATUS_CODES: Final[dict[int, str]] = {
    400: "BAD_REQUEST",
    401: "UNAUTHENTICATED",
    403: "FORBIDDEN",
    404: "NOT_FOUND",
    405: "METHOD_NOT_ALLOWED",
    409: "CONFLICT",
    413: "PAYLOAD_TOO_LARGE",
    422: "VALIDATION_ERROR",
    429: "RATE_LIMITED",
    500: "INTERNAL_ERROR",
    503: "SERVICE_UNAVAILABLE",
}

log = structlog.get_logger(__name__)


def get_request_id() -> str | None:
    """Return the ID of the HTTP request being handled, if any."""
    return _request_id.get()


def code_for_status(status_code: int) -> str:
    return _STATUS_CODES.get(status_code, f"HTTP_{status_code}")


def error_response(
    status_code: int,
    code: str,
    message: str,
    details: Any = None,
    headers: Mapping[str, str] | None = None,
) -> JSONResponse:
    envelope = ErrorEnvelope(
        code=code,
        message=message,
        details=details,
        request_id=get_request_id() or uuid.uuid4().hex,
    )
    return JSONResponse(envelope.model_dump(mode="json"), status_code=status_code, headers=headers)


class RequestIdMiddleware:
    """Pure ASGI middleware so the request ID context is shared with handlers."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        incoming = Headers(scope=scope).get(REQUEST_ID_HEADER)
        request_id = (
            incoming
            if incoming is not None and _VALID_REQUEST_ID.fullmatch(incoming)
            else uuid.uuid4().hex
        )
        response_started = False

        async def send_with_id(message: Message) -> None:
            nonlocal response_started
            if message["type"] == "http.response.start":
                response_started = True
                MutableHeaders(scope=message)[REQUEST_ID_HEADER] = request_id
            await send(message)

        token = _request_id.set(request_id)
        try:
            with structlog.contextvars.bound_contextvars(request_id=request_id):
                try:
                    await self.app(scope, receive, send_with_id)
                except Exception:
                    log.exception(
                        "unhandled_error", method=scope.get("method"), path=scope.get("path")
                    )
                    if response_started:
                        raise
                    response = error_response(500, "INTERNAL_ERROR", "errors.internal")
                    await response(scope, receive, send_with_id)
        finally:
            _request_id.reset(token)


async def _app_error_handler(_request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, AppError):  # registration guarantees the type
        raise TypeError(type(exc).__name__)
    return error_response(exc.status_code, exc.code, exc.message, exc.details, exc.headers)


async def _http_error_handler(_request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, StarletteHTTPException):
        raise TypeError(type(exc).__name__)
    if isinstance(exc.detail, str):
        message, details = exc.detail, None
    else:
        message, details = HTTPStatus(exc.status_code).phrase, exc.detail
    return error_response(
        exc.status_code, code_for_status(exc.status_code), message, details, exc.headers
    )


async def _validation_error_handler(_request: Request, exc: Exception) -> JSONResponse:
    if not isinstance(exc, RequestValidationError):
        raise TypeError(type(exc).__name__)
    # Keep location, message, and type only: `input` can echo submitted secrets and
    # `ctx` can hold non-serializable exception objects.
    details = [
        {"loc": list(err.get("loc", ())), "msg": err.get("msg", ""), "type": err.get("type", "")}
        for err in exc.errors()
    ]
    return error_response(422, "VALIDATION_ERROR", "errors.validation", details)


def install_error_handling(app: FastAPI) -> None:
    """Add request IDs and error-envelope handlers to ``app``."""
    app.add_middleware(RequestIdMiddleware)
    app.add_exception_handler(AppError, _app_error_handler)
    app.add_exception_handler(StarletteHTTPException, _http_error_handler)
    app.add_exception_handler(RequestValidationError, _validation_error_handler)
