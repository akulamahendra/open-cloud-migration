"""Outbound address checks against server-side request forgery (Req 26).

- :func:`blocked_reason` says why a URL must not be called from the Platform: a host that
  resolves to a loopback, private, link-local (cloud metadata), multicast or reserved
  address. Webhooks, which any Administrator (and any Tenant admin in MSP_Mode) can set,
  are checked right before each delivery. ``OCM_ALLOW_PRIVATE_WEBHOOKS=true`` allows
  internal receivers.
- :func:`cleartext_key_reason` refuses sending an LLM API key over plain HTTP to anything
  but an internal host (a local Ollama at ``http://ollama:11434`` stays allowed).
"""

from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlsplit

__all__ = ["blocked_reason", "cleartext_key_reason", "is_internal_host"]

type Address = ipaddress.IPv4Address | ipaddress.IPv6Address


def _addresses(host: str) -> list[Address]:
    try:
        return [ipaddress.ip_address(host)]
    except ValueError:
        pass
    try:
        infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    except (socket.gaierror, UnicodeError):
        return []
    out: list[Address] = []
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
            ip = ip.ipv4_mapped
        out.append(ip)
    return out


def _internal(ip: Address) -> bool:
    return (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def is_internal_host(host: str) -> bool:
    """A single-label name (a container or service name) or a name whose every address is
    internal."""
    host = host.strip("[]").rstrip(".").lower()
    if not host:
        return False
    if "." not in host and ":" not in host:
        return True
    addresses = _addresses(host)
    return bool(addresses) and all(_internal(ip) for ip in addresses)


def blocked_reason(url: str) -> str | None:
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return "invalid_url"
    addresses = _addresses(parts.hostname)
    if not addresses:
        return "unresolvable_host"
    if any(_internal(ip) for ip in addresses):
        return "internal_address"
    return None


def cleartext_key_reason(url: str | None) -> str | None:
    if not url:
        return None
    parts = urlsplit(url)
    if parts.scheme == "http" and not is_internal_host(parts.hostname or ""):
        return "https_required"
    return None
