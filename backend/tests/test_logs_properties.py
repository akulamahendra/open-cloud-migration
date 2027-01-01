"""Property test for log redaction (Req 26.5).

Feature: open-cloud-migration, Property 49: Logs exclude secrets and Content.
For any log event containing tokens, secrets, or Content-typed values, the
emitted log line contains none of those values.
"""

from __future__ import annotations

import io
import logging
import string
from collections.abc import Iterator
from typing import Any

import pytest
import structlog
from hypothesis import given
from hypothesis import strategies as st

from ocm.content import ContentBytes
from ocm.logs import configure_logging

# Secret values carry a fixed prefix so they cannot collide with key names or
# other generated text; the alphabet avoids characters JSON would escape.
_SECRET_ALPHABET = string.ascii_letters + string.digits + "-_."
secrets = st.text(_SECRET_ALPHABET, min_size=6, max_size=40).map(lambda s: f"Zq9{s}")
content_markers = st.text(string.ascii_letters + string.digits, min_size=6, max_size=40).map(
    lambda s: f"CONTENT{s}"
)

_SENSITIVE_KEYS = [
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
    "session_id",
    "signature",
]
sensitive_keys = st.sampled_from(_SENSITIVE_KEYS).flatmap(
    lambda k: st.sampled_from([k, k.upper(), k.lower()])
)
ordinary_keys = st.sampled_from(["item_id", "path", "meta", "conn", "items", "weekend", "job"])

# Free-text shapes in which a secret may be embedded in a message.
_TEXT_TEMPLATES = [
    "Authorization: Bearer {}",
    "auth header basic {}",
    "GET /cb?code=1&access_token={}&state=2",
    "connect failed password={}",
    "{{'client_secret': '{}', 'user': 'a'}}",
    '{{"api_key": "{}"}}',
]
jwt_parts = st.text(string.ascii_letters + string.digits + "-_", min_size=4, max_size=20)
jwts = st.tuples(jwt_parts, jwt_parts, jwt_parts).map(lambda p: f"eyJ{p[0]}.{p[1]}.{p[2]}")


@st.composite
def nested_with(draw: st.DrawFn, leaf: Any) -> Any:
    """Wrap ``leaf`` in a random stack of dicts/lists/tuples with ordinary keys."""
    value = leaf
    for _ in range(draw(st.integers(0, 4))):
        kind = draw(st.sampled_from(["dict", "list", "tuple"]))
        if kind == "dict":
            value = {draw(ordinary_keys): value, "n": draw(st.integers())}
        elif kind == "list":
            value = [draw(st.integers()), value]
        else:
            value = ("ok", value)
    return value


@st.composite
def log_events(draw: st.DrawFn) -> dict[str, Any]:
    secret = draw(secrets)
    content = draw(content_markers)
    jwt = draw(jwts)
    template = draw(st.sampled_from(_TEXT_TEMPLATES))
    key = draw(sensitive_keys)
    secret_leaf = {draw(sensitive_keys): secret}
    return {
        "secret": secret,
        "content": content,
        "jwt": jwt,
        "message": f"{template.format(secret)} jwt {jwt}",
        "key": key,
        "nested_secret": draw(nested_with(secret_leaf)),
        "nested_content": draw(nested_with(ContentBytes(content.encode()))),
        "raise_exc": draw(st.booleans()),
    }


@pytest.fixture(scope="module")
def handler() -> Iterator[logging.Handler]:
    installed = configure_logging(stream=io.StringIO())
    yield installed
    logging.getLogger().removeHandler(installed)
    structlog.reset_defaults()


@given(case=log_events())
def test_property_49_logs_exclude_secrets_and_content(
    handler: logging.StreamHandler[Any], case: dict[str, Any]
) -> None:
    """Feature: open-cloud-migration, Property 49: Logs exclude secrets and Content.

    **Validates: Requirements 26.5**
    """
    stream = io.StringIO()
    handler.setStream(stream)
    secret, content = case["secret"], case["content"]
    chunk = ContentBytes(content.encode())

    log = structlog.get_logger("prop49")
    log.info(
        case["message"],
        **{case["key"]: secret},
        nested=case["nested_secret"],
        body=case["nested_content"],
        chunk=chunk,
        item_id=1,
    )
    logging.getLogger("third.party").warning(
        case["message"], extra={case["key"]: secret, "chunk": chunk}
    )
    if case["raise_exc"]:
        try:
            raise RuntimeError(f"refused: password={secret} bearer {secret}")
        except RuntimeError:
            log.exception("failed", data=chunk)

    output = stream.getvalue()
    assert output, "nothing was logged"
    assert secret not in output
    assert case["jwt"] not in output
    assert content not in output
