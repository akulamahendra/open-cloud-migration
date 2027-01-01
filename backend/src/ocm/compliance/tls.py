"""TLS 1.2 minimum for outbound HTTP (Req 14.3).

Every provider connector builds its ``httpx`` client with a context whose
``minimum_version`` is TLS 1.2 (see each connector's ``tls_context``). Platform clients that
are not connectors (OIDC discovery, notification webhooks) use :func:`tls_context` here.
"""

from __future__ import annotations

import ssl
from typing import Any, Final

import httpx

__all__ = ["MINIMUM_TLS_VERSION", "http_client", "tls_context"]

MINIMUM_TLS_VERSION: Final = ssl.TLSVersion.TLSv1_2


def tls_context(cafile: str | None = None) -> ssl.SSLContext:
    """A verifying client context (system trust store, or ``cafile``) refusing TLS < 1.2."""
    ctx = ssl.create_default_context(cafile=cafile)
    ctx.minimum_version = MINIMUM_TLS_VERSION
    return ctx


def http_client(**kwargs: Any) -> httpx.Client:
    """An ``httpx.Client`` that verifies certificates and requires TLS 1.2 or later."""
    kwargs.setdefault("verify", tls_context())
    kwargs.setdefault("timeout", 10.0)
    return httpx.Client(**kwargs)
