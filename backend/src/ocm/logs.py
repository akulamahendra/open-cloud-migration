"""Structured logging with secret redaction and Content exclusion (Req 26.5).

Every log event, whether emitted through structlog or the standard ``logging``
module (uvicorn, Celery, SQLAlchemy), passes through :func:`redact_event`
before it is rendered:

* values under keys that look like tokens or secrets are replaced with
  ``[REDACTED]``, at any nesting depth;
* values typed :class:`~ocm.content.ContentBytes` are dropped entirely;
* free text (the event message, formatted exceptions, any string value) is
  scrubbed of bearer/basic credentials, JWTs, and ``secret=value`` pairs.
"""

from __future__ import annotations

import logging
import re
import sys
from collections.abc import Mapping
from typing import IO, Any, Final

import structlog
from structlog.typing import EventDict, Processor, WrappedLogger

from ocm.content import ContentBytes

REDACTED: Final = "[REDACTED]"
MAX_DEPTH: Final = 8
_TRUNCATED: Final = "[TRUNCATED]"

# Key names whose values are credentials. Matched as a substring, case-insensitively,
# so `access_token`, `X-Api-Key`, `clientSecret`, and `db_password` all match.
# `kek`/`dek` must be a whole `_`/`-` separated segment to avoid matching words like "weekend".
_SENSITIVE_KEY: Final = re.compile(
    r"token|secret|passw(?:or)?d|passphrase|pwd|api[-_]?key|authorization|cookie"
    r"|credential|private[-_]?key|signature|session[-_]?id|(?:^|[-_])(?:kek|dek)(?:$|[-_])",
    re.IGNORECASE,
)

_CREDENTIAL_WORD: Final = (
    r"[\w-]*(?:token|secret|passw(?:or)?d|api[-_]?key|signature|credential)[\w-]*"
)
_TEXT_PATTERNS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    # Authorization header values: "Bearer abc", "Basic dXNlcjpwYXNz".
    (re.compile(r"\b(bearer|basic)\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE), rf"\1 {REDACTED}"),
    # JSON Web Tokens.
    (re.compile(r"\beyJ[\w-]*\.[\w-]+\.[\w-]*"), REDACTED),
    # Quoted pairs from dict reprs or JSON: 'password': 'x', "api_key": "y".
    (
        re.compile(rf"""(["']{_CREDENTIAL_WORD}["']\s*:\s*)(["'])(?:(?!\2).)*\2""", re.IGNORECASE),
        rf"\1\2{REDACTED}\2",
    ),
    # Query strings and key=value text: access_token=abc&x=1, password=hunter2.
    (re.compile(rf"""\b({_CREDENTIAL_WORD}=)[^&\s#,;'"]+""", re.IGNORECASE), rf"\1{REDACTED}"),
)

_HANDLER_MARK: Final = "_ocm_log_handler"


class _Drop:
    """Sentinel for values removed from the event."""


_DROP: Final = _Drop()


def is_sensitive_key(key: object) -> bool:
    """Return True when a mapping key names a token, secret, or credential."""
    return _SENSITIVE_KEY.search(str(key)) is not None


def scrub_text(text: str) -> str:
    """Remove credentials embedded in free text."""
    for pattern, replacement in _TEXT_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def _scrub(value: Any, depth: int) -> Any:
    if isinstance(value, ContentBytes):
        return _DROP
    if isinstance(value, str):
        return scrub_text(value)
    if isinstance(value, (bool, int, float)) or value is None:
        return value
    if depth >= MAX_DEPTH:
        return _TRUNCATED
    if isinstance(value, Mapping):
        return _scrub_mapping(value, depth + 1)
    if isinstance(value, (list, tuple, set, frozenset)):
        items = [_scrub(item, depth + 1) for item in value]
        kept = [item for item in items if item is not _DROP]
        return kept if isinstance(value, list) else tuple(kept)
    if isinstance(value, BaseException):
        return scrub_text(f"{type(value).__name__}: {value}")
    return value


def _scrub_mapping(mapping: Mapping[Any, Any], depth: int) -> dict[Any, Any]:
    result: dict[Any, Any] = {}
    for key, value in mapping.items():
        if isinstance(value, ContentBytes):
            continue
        if is_sensitive_key(key):
            result[key] = REDACTED
            continue
        scrubbed = _scrub(value, depth)
        if scrubbed is not _DROP:
            result[key] = scrubbed
    return result


def redact_event(_logger: WrappedLogger, _method_name: str, event_dict: EventDict) -> EventDict:
    """structlog processor: redact secrets and drop Content from a log event."""
    return _scrub_mapping(event_dict, 0)


def configure_logging(
    level: int | str = logging.INFO,
    *,
    json_output: bool = True,
    stream: IO[str] | None = None,
) -> logging.Handler:
    """Route structlog and stdlib logging through one redacting formatter.

    Safe to call more than once: the handler installed by a previous call is
    replaced, and handlers installed by others (e.g. pytest's caplog) are kept.
    Returns the installed handler.
    """
    timestamper = structlog.processors.TimeStamper(fmt="iso", utc=True)
    pre_chain: list[Processor] = [
        structlog.contextvars.merge_contextvars,
        structlog.stdlib.add_log_level,
        structlog.stdlib.add_logger_name,
        timestamper,
    ]
    structlog.configure(
        processors=[
            *pre_chain,
            structlog.stdlib.PositionalArgumentsFormatter(),
            structlog.processors.StackInfoRenderer(),
            structlog.stdlib.ProcessorFormatter.wrap_for_formatter,
        ],
        logger_factory=structlog.stdlib.LoggerFactory(),
        wrapper_class=structlog.stdlib.BoundLogger,
        cache_logger_on_first_use=False,
    )
    renderer: Processor = (
        structlog.processors.JSONRenderer()
        if json_output
        else structlog.dev.ConsoleRenderer(colors=False)
    )
    formatter = structlog.stdlib.ProcessorFormatter(
        foreign_pre_chain=[*pre_chain, structlog.stdlib.ExtraAdder()],
        processors=[
            structlog.stdlib.ProcessorFormatter.remove_processors_meta,
            structlog.processors.format_exc_info,
            redact_event,
            renderer,
        ],
    )
    handler = logging.StreamHandler(stream if stream is not None else sys.stderr)
    handler.setFormatter(formatter)
    setattr(handler, _HANDLER_MARK, True)

    root = logging.getLogger()
    for existing in list(root.handlers):
        if getattr(existing, _HANDLER_MARK, False):
            root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level)
    return handler
