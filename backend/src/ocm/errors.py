"""Common error envelope and the application error type.

Every API error response body is an :class:`ErrorEnvelope`
``{code, message, details, request_id}`` (design: Error Handling). ``code`` is a
stable machine-readable identifier such as ``TENANT_MISMATCH``; ``message`` is
an i18n key or default English text that the frontend localizes.

This module has no web-framework dependency so workers and services can raise
:class:`AppError`; :mod:`ocm.http_errors` turns it into an HTTP response.
"""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, ConfigDict


class ErrorEnvelope(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    code: str
    message: str
    details: Any = None
    request_id: str


class AppError(Exception):
    """An expected failure with a stable code, rendered as an ErrorEnvelope."""

    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        details: Any = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.details = details
        self.headers = headers
