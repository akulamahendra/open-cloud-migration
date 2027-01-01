"""Unit tests for log redaction and Content exclusion (Req 26.5)."""

from __future__ import annotations

import io
import json
import logging
from collections.abc import Iterator
from typing import Any

import pytest
import structlog

from ocm.content import ContentBytes
from ocm.logs import REDACTED, configure_logging, redact_event, scrub_text

SECRET = "s3cr3t-VALUE-9f8e7d"  # noqa: S105 - test fixture value


def _redact(event: dict[str, Any]) -> Any:
    return redact_event(None, "info", event)


@pytest.fixture
def log_stream() -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging(stream=stream)
    yield stream
    root = logging.getLogger()
    for handler in [h for h in root.handlers if getattr(h, "_ocm_log_handler", False)]:
        root.removeHandler(handler)
    structlog.reset_defaults()


def _lines(stream: io.StringIO) -> list[dict[str, Any]]:
    return [json.loads(line) for line in stream.getvalue().splitlines() if line]


@pytest.mark.parametrize(
    "key",
    [
        "token",
        "access_token",
        "refreshToken",
        "client_secret",
        "password",
        "db_passwd",
        "X-Api-Key",
        "apikey",
        "Authorization",
        "cookie",
        "credentials",
        "private_key",
        "tenant_kek",
        "dek",
    ],
)
def test_sensitive_keys_are_redacted(key: str) -> None:
    assert _redact({"event": "x", key: SECRET})[key] == REDACTED


def test_ordinary_keys_are_kept() -> None:
    event = {"event": "copied", "item_id": 7, "path": "/a/b.txt", "weekend": True}
    assert _redact(event) == event


def test_nested_secrets_are_redacted() -> None:
    event: dict[str, Any] = {
        "event": "x",
        "conn": {"name": "gdrive", "oauth": {"refresh_token": SECRET}},
        "items": [{"secret": SECRET}, ("ok", {"api_key": SECRET})],
    }
    assert SECRET not in repr(_redact(event))
    assert _redact(event)["conn"]["name"] == "gdrive"


def test_content_bytes_values_are_dropped() -> None:
    content = ContentBytes(b"quarterly numbers")
    event = {"event": "x", "chunk": content, "parts": [content, 1], "meta": {"body": content}}
    assert _redact(event) == {"event": "x", "parts": [1], "meta": {}}


def test_content_bytes_repr_hides_data() -> None:
    assert repr(ContentBytes(b"private")) == "<ContentBytes len=7>"
    assert "private" not in str(ContentBytes(b"private"))


@pytest.mark.parametrize(
    "text",
    [
        f"Authorization: Bearer {SECRET}",
        f"GET /cb?code=1&access_token={SECRET}&state=2",
        f"{{'password': '{SECRET}', 'user': 'a'}}",
        f'{{"client_secret": "{SECRET}"}}',
        f"connect failed password={SECRET}",
    ],
)
def test_secrets_in_free_text_are_scrubbed(text: str) -> None:
    assert SECRET not in scrub_text(text)


def test_jwt_in_text_is_scrubbed() -> None:
    jwt = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.c2lnbmF0dXJl"
    assert jwt not in scrub_text(f"token was {jwt}")


def test_structlog_output_excludes_secrets_and_content(log_stream: io.StringIO) -> None:
    structlog.get_logger("t").info(
        "upload", access_token=SECRET, data=ContentBytes(SECRET.encode()), item_id=3
    )
    (line,) = _lines(log_stream)
    assert SECRET not in log_stream.getvalue()
    assert line["access_token"] == REDACTED
    assert "data" not in line
    assert line["item_id"] == 3


def test_stdlib_records_and_exceptions_are_scrubbed(log_stream: io.StringIO) -> None:
    logger = logging.getLogger("third.party")
    logger.warning("auth header Bearer %s", SECRET, extra={"api_key": SECRET})
    try:
        raise RuntimeError(f"refused: password={SECRET}")
    except RuntimeError:
        structlog.get_logger("t").exception("failed")
    output = log_stream.getvalue()
    assert SECRET not in output
    assert len(_lines(log_stream)) == 2
    assert "RuntimeError" in output


def test_configure_logging_replaces_only_its_own_handler(log_stream: io.StringIO) -> None:
    other = logging.NullHandler()
    root = logging.getLogger()
    root.addHandler(other)
    try:
        handler = configure_logging(stream=log_stream)
        ours = [h for h in root.handlers if h is handler]
        assert len(ours) == 1
        assert other in root.handlers
        assert sum(1 for h in root.handlers if getattr(h, "_ocm_log_handler", False)) == 1
    finally:
        root.removeHandler(other)
