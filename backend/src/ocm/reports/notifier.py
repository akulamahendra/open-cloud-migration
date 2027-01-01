"""Job notifications by email (SMTP) and signed webhook (Req 12.7).

When a Migration_Job completes or fails (and when residency blocks it, Req 14.1), the
worker builds a :class:`JobEvent` and :class:`Notifier` sends it on every channel the
Tenant enabled in its platform settings (``notifications`` section, set in the setup
wizard).

Webhooks are ``POST`` requests with a JSON body and these headers:

- ``X-OCM-Event``: the event name, e.g. ``job.completed``;
- ``X-OCM-Timestamp``: Unix seconds when the request was signed;
- ``X-OCM-Signature``: ``sha256=<hex HMAC-SHA256 of "<timestamp>.<body>">`` keyed with the
  configured ``webhook_secret``. Receivers should recompute it, compare in constant time,
  and reject old timestamps. Without a secret the header is omitted.

Email uses STARTTLS (or implicit TLS on port 465) with the TLS 1.2 minimum context.
Delivery failures are logged and reported in the result, never raised: a broken SMTP
server must not fail the job. No secret, token, or Content is ever logged.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import smtplib
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from email.message import EmailMessage
from typing import Any, Final, Protocol

import httpx
import structlog

from ocm.compliance.tls import tls_context
from ocm.config import get_settings
from ocm.netguard import blocked_reason

__all__ = [
    "EVENT_HEADER",
    "SIGNATURE_HEADER",
    "TIMESTAMP_HEADER",
    "Delivery",
    "JobEvent",
    "Notifier",
    "NotifierConfig",
    "SmtpClient",
    "sign_webhook",
    "verify_webhook",
]

_log = structlog.get_logger(__name__)

EVENT_HEADER: Final = "X-OCM-Event"
TIMESTAMP_HEADER: Final = "X-OCM-Timestamp"
SIGNATURE_HEADER: Final = "X-OCM-Signature"
WEBHOOK_TIMEOUT: Final = 10.0
SMTP_TIMEOUT: Final = 15.0


@dataclass(frozen=True, slots=True)
class NotifierConfig:
    email_enabled: bool = False
    smtp_host: str | None = None
    smtp_port: int = 587
    smtp_username: str | None = None
    smtp_password: str | None = field(default=None, repr=False)
    smtp_starttls: bool = True
    from_address: str | None = None
    recipients: tuple[str, ...] = ()
    webhook_enabled: bool = False
    webhook_url: str | None = None
    webhook_secret: str | None = field(default=None, repr=False)

    @classmethod
    def from_settings(cls, document: Mapping[str, Any] | None) -> NotifierConfig:
        """From the ``notifications`` section of the stored platform settings."""
        raw = (document or {}).get("notifications") or {}
        return cls(
            email_enabled=bool(raw.get("email_enabled")),
            smtp_host=raw.get("smtp_host"),
            smtp_port=int(raw.get("smtp_port") or 587),
            smtp_username=raw.get("smtp_username"),
            smtp_password=raw.get("smtp_password"),
            smtp_starttls=bool(raw.get("smtp_starttls", True)),
            from_address=raw.get("from_address"),
            recipients=tuple(raw.get("recipients") or ()),
            webhook_enabled=bool(raw.get("webhook_enabled")),
            webhook_url=raw.get("webhook_url"),
            webhook_secret=raw.get("webhook_secret"),
        )


@dataclass(frozen=True, slots=True)
class JobEvent:
    """What a notification says. Counts and sizes only; no item names or Content."""

    event: str  # job.completed | job.failed | job.blocked_residency
    tenant_id: str
    job_id: str
    status: str
    counts: Mapping[str, int] = field(default_factory=dict)
    bytes_done: int = 0
    bytes_total: int = 0
    occurred_at: str = ""

    def to_json(self) -> dict[str, Any]:
        return {
            "event": self.event,
            "tenant_id": self.tenant_id,
            "job_id": self.job_id,
            "status": self.status,
            "counts": dict(sorted(self.counts.items())),
            "bytes_done": self.bytes_done,
            "bytes_total": self.bytes_total,
            "occurred_at": self.occurred_at,
        }

    def body(self) -> bytes:
        return json.dumps(self.to_json(), sort_keys=True, separators=(",", ":")).encode()


@dataclass(frozen=True, slots=True)
class Delivery:
    channel: str  # email | webhook
    ok: bool
    error: str | None = None


def sign_webhook(secret: str, timestamp: int, body: bytes) -> str:
    """``sha256=<hex>`` of HMAC-SHA256(secret, ``"<timestamp>." + body``)."""
    message = f"{timestamp}.".encode() + body
    digest = hmac.new(secret.encode(), message, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


def verify_webhook(secret: str, timestamp: int, body: bytes, signature: str) -> bool:
    return hmac.compare_digest(sign_webhook(secret, timestamp, body), signature)


class SmtpClient(Protocol):
    def send_message(self, msg: EmailMessage) -> object: ...

    def quit(self) -> object: ...


SmtpFactory = Callable[[NotifierConfig], SmtpClient]


def _default_smtp(config: NotifierConfig) -> SmtpClient:
    host = config.smtp_host or ""
    smtp: smtplib.SMTP
    if config.smtp_port == 465:
        smtp = smtplib.SMTP_SSL(host, config.smtp_port, timeout=SMTP_TIMEOUT, context=tls_context())
    else:
        smtp = smtplib.SMTP(host, config.smtp_port, timeout=SMTP_TIMEOUT)
        if config.smtp_starttls:
            smtp.starttls(context=tls_context())
    if config.smtp_username and config.smtp_password:
        smtp.login(config.smtp_username, config.smtp_password)
    return smtp


def _subject(event: JobEvent) -> str:
    return f"[Open Cloud Migration] Job {event.job_id} {event.status}"


def _text(event: JobEvent) -> str:
    lines = [
        f"Job {event.job_id} is {event.status} ({event.event}).",
        f"Bytes transferred: {event.bytes_done} of {event.bytes_total}",
        "Items by status:",
        *(f"  {status}: {count}" for status, count in sorted(event.counts.items())),
    ]
    return "\n".join(lines) + "\n"


class Notifier:
    """Sends a :class:`JobEvent` on the enabled channels (module docstring)."""

    def __init__(
        self,
        config: NotifierConfig,
        *,
        http: httpx.Client | None = None,
        smtp_factory: SmtpFactory = _default_smtp,
        clock: Callable[[], float] = time.time,
    ) -> None:
        self.config = config
        self._http = http
        self._smtp_factory = smtp_factory
        self._clock = clock

    def notify(self, event: JobEvent) -> list[Delivery]:
        deliveries: list[Delivery] = []
        if self.config.email_enabled and self.config.recipients:
            deliveries.append(self._email(event))
        if self.config.webhook_enabled and self.config.webhook_url:
            deliveries.append(self._webhook(event))
        return deliveries

    def _email(self, event: JobEvent) -> Delivery:
        msg = EmailMessage()
        msg["Subject"] = _subject(event)
        msg["From"] = self.config.from_address or ""
        msg["To"] = ", ".join(self.config.recipients)
        msg.set_content(_text(event))
        try:
            smtp = self._smtp_factory(self.config)
            try:
                smtp.send_message(msg)
            finally:
                smtp.quit()
        except (OSError, smtplib.SMTPException) as exc:
            _log.warning("notification_failed", channel="email", error=type(exc).__name__)
            return Delivery("email", False, type(exc).__name__)
        return Delivery("email", True)

    def headers(self, event: JobEvent, body: bytes) -> dict[str, str]:
        timestamp = int(self._clock())
        headers = {
            "Content-Type": "application/json",
            EVENT_HEADER: event.event,
            TIMESTAMP_HEADER: str(timestamp),
        }
        if self.config.webhook_secret:
            headers[SIGNATURE_HEADER] = sign_webhook(self.config.webhook_secret, timestamp, body)
        return headers

    def _webhook(self, event: JobEvent) -> Delivery:
        body = event.body()
        headers = self.headers(event, body)
        own = self._http is None
        if own and not get_settings().allow_private_webhooks:
            reason = blocked_reason(str(self.config.webhook_url))
            if reason is not None:
                _log.warning("notification_blocked", channel="webhook", reason=reason)
                return Delivery("webhook", False, reason)
        client = self._http or httpx.Client(
            verify=tls_context(), timeout=WEBHOOK_TIMEOUT, follow_redirects=False
        )
        try:
            response = client.post(str(self.config.webhook_url), content=body, headers=headers)
        except httpx.HTTPError as exc:
            _log.warning("notification_failed", channel="webhook", error=type(exc).__name__)
            return Delivery("webhook", False, type(exc).__name__)
        finally:
            if own:
                client.close()
        if not response.is_success:
            _log.warning("notification_failed", channel="webhook", status=response.status_code)
            return Delivery("webhook", False, f"HTTP {response.status_code}")
        return Delivery("webhook", True)


def summarize(deliveries: Sequence[Delivery]) -> dict[str, bool]:
    return {d.channel: d.ok for d in deliveries}
