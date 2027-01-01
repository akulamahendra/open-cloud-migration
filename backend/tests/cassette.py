"""Cassette record and replay for the httpx-based connectors (task 5.3).

A cassette is a YAML file holding one scenario's HTTP interactions in the order they happen::

    scenario: one-line description
    params: {share_with: a@example.com}     # non-secret inputs the scenario needs
    interactions:
      - request:
          method: GET
          url: https://www.googleapis.com/drive/v3/files   # no query string
          query: {pageSize: "2"}                            # every parameter, decoded
          headers: {Authorization: Bearer REDACTED_ACCESS_TOKEN}
          json: {...}       # or form: {...}, multipart: {...}, or body_size + body_sha256
        response:
          status: 200
          headers: {Content-Type: application/json}
          json: {...}       # or text: "...", or body_b64: "..."

:class:`ReplayTransport` is strict. Request *n* must match interaction *n* exactly (method,
URL, the whole query, the body, the listed headers), and an ``Authorization`` header must
appear exactly when the cassette lists one. Anything else raises
:class:`CassetteMismatchError`, which is not an ``httpx.TransportError``, so connectors do
not mistake it for a network error and retry. Every failure is also kept in
``ReplayTransport.errors`` so a mismatch that a connector swallows still fails the test,
and :meth:`ReplayTransport.verify` fails when interactions were left unplayed.

:class:`RecordingTransport` wraps a live transport and stores scrubbed interactions: bearer
tokens, OAuth form secrets, token fields in JSON bodies, and upload-session or download
credentials in URLs (``upload_id``, ``tempauth``, ShareFile ``uploadid``/``dt``/``h``, and
the Box download token in ``dl.boxcloud.com`` paths) become fixed ``REDACTED_*`` placeholders.
Replays use the same placeholders as credentials, so a recorded cassette replays unchanged.
:meth:`RecordingTransport.cassette` refuses to produce a cassette that still contains any
secret value it saw.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, NoReturn
from urllib.parse import parse_qsl

import httpx
import yaml

CASSETTE_DIR: Final = Path(__file__).resolve().parent / "cassettes"
RECORD_ENV: Final = "OCM_VCR_RECORD"

ACCESS_TOKEN: Final = "REDACTED_ACCESS_TOKEN"  # noqa: S105 - placeholder, not a secret
REFRESH_TOKEN: Final = "REDACTED_REFRESH_TOKEN"  # noqa: S105
CLIENT_ID: Final = "REDACTED_CLIENT_ID"
CLIENT_SECRET: Final = "REDACTED_CLIENT_SECRET"  # noqa: S105
AUTH_CODE: Final = "REDACTED_AUTH_CODE"

SECRET_FORM_FIELDS: Final[Mapping[str, str]] = {
    "client_id": CLIENT_ID,
    "client_secret": CLIENT_SECRET,
    "code": AUTH_CODE,
    "code_verifier": "REDACTED_CODE_VERIFIER",
    "refresh_token": REFRESH_TOKEN,
    "assertion": "REDACTED_ASSERTION",
}
SECRET_JSON_FIELDS: Final[Mapping[str, str]] = {
    "access_token": ACCESS_TOKEN,
    "refresh_token": REFRESH_TOKEN,
    "id_token": "REDACTED_ID_TOKEN",
    "uploadid": "REDACTED_UPLOAD_ID",  # ShareFile upload replies echo the ChunkUri's id
}
SECRET_QUERY_PARAMS: Final[Mapping[str, str]] = {
    "upload_id": "REDACTED_UPLOAD_ID",
    "tempauth": "REDACTED_TEMPAUTH",
    "access_token": ACCESS_TOKEN,
    "key": "REDACTED_API_KEY",
    # ShareFile storage-zone URLs: upload ChunkUri and download token and signature.
    "uploadid": "REDACTED_UPLOAD_ID",
    "dt": "REDACTED_DOWNLOAD_TOKEN",
    "h": "REDACTED_SIGNATURE",
}
SECRET_PATH_SEGMENTS: Final[tuple[tuple[re.Pattern[str], str], ...]] = (
    # Box download redirects carry a pre-authenticated token as a path segment.
    (re.compile(r"^(https://dl\.boxcloud\.com/d/1/)([^/?#]+)"), "REDACTED_DOWNLOAD_TOKEN"),
)
RECORDED_REQUEST_HEADERS: Final = (
    "Content-Range",
    "X-Upload-Content-Type",
    # Dropbox: call arguments, team space root and team member selection.
    "Dropbox-API-Arg",
    "Dropbox-API-Path-Root",
    "Dropbox-API-Select-User",
    "Dropbox-API-Select-Admin",
    # Box: acting user and upload checksums.
    "As-User",
    "Content-MD5",
    "Digest",
    # Egnyte: acting user, upload checksums, chunked-upload state and modified time.
    "X-Egnyte-Act-As",
    "X-Sha512-Checksum",
    "X-Egnyte-Upload-Id",
    "X-Egnyte-Chunk-Num",
    "X-Egnyte-Last-Chunk",
    "X-Egnyte-Chunk-Sha512-Checksum",
    "Last-Modified",
)
RECORDED_RESPONSE_HEADERS: Final = (
    "Content-Type",
    "Location",
    "Range",
    "Retry-After",
    "X-Egnyte-Upload-Id",
    "X-Egnyte-Chunk-Sha512-Checksum",
    "X-Sha512-Checksum",
)
BODY_KEYS: Final = ("json", "form", "multipart", "body_size", "body_sha256")
_HOP_HEADERS: Final = frozenset({"content-encoding", "content-length", "transfer-encoding"})
_MIN_SECRET_LENGTH: Final = 8

Json = dict[str, Any]


class CassetteMismatchError(AssertionError):
    """A request the cassette does not expect, or interactions left unplayed."""


def record_mode() -> bool:
    """True when ``OCM_VCR_RECORD=1``: the record tests talk to the live providers."""
    return os.environ.get(RECORD_ENV) == "1"


# ----- cassette files -------------------------------------------------------------------


@dataclass
class Cassette:
    scenario: str
    params: dict[str, str] = field(default_factory=dict)
    interactions: list[Json] = field(default_factory=list)


def load_cassette(path: Path) -> Cassette:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("interactions"), list):
        raise ValueError(f"{path.name}: not a cassette")
    for index, entry in enumerate(raw["interactions"], start=1):
        if not (
            isinstance(entry, dict)
            and isinstance(entry.get("request"), dict)
            and isinstance(entry.get("response"), dict)
            and isinstance(entry["response"].get("status"), int)
        ):
            raise ValueError(f"{path.name}: interaction {index} is malformed")
    params = raw.get("params") or {}
    return Cassette(
        scenario=str(raw.get("scenario", "")),
        params={str(k): str(v) for k, v in params.items()},
        interactions=list(raw["interactions"]),
    )


def dump_cassette(cassette: Cassette) -> str:
    data = {
        "scenario": cassette.scenario,
        "params": cassette.params,
        "interactions": cassette.interactions,
    }
    return yaml.safe_dump(data, sort_keys=False, allow_unicode=True, width=100)


# ----- scrubbing ------------------------------------------------------------------------


def scrub_url(url: str) -> str:
    """Replace credential query parameters, keeping the rest of the URL byte for byte."""
    for name, placeholder in SECRET_QUERY_PARAMS.items():
        url = re.sub(rf"([?&]{re.escape(name)}=)[^&#]*", rf"\g<1>{placeholder}", url)
    return scrub_path(url)


def scrub_path(url: str) -> str:
    """Replace credentials carried in URL path segments (see ``SECRET_PATH_SEGMENTS``)."""
    for pattern, placeholder in SECRET_PATH_SEGMENTS:
        url = pattern.sub(rf"\g<1>{placeholder}", url)
    return url


def scrub_json(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            k: (
                SECRET_JSON_FIELDS[k]
                if k in SECRET_JSON_FIELDS and isinstance(v, str)
                else scrub_json(v)
            )
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [scrub_json(v) for v in value]
    if isinstance(value, str) and value.startswith("https://"):
        return scrub_url(value)
    return value


def scrub_authorization(value: str) -> str:
    return f"Bearer {ACCESS_TOKEN}" if value.lower().startswith("bearer ") else "REDACTED"


# ----- describing requests and responses ------------------------------------------------


def _base_url(url: httpx.URL) -> str:
    return f"{url.scheme}://{url.netloc.decode('ascii')}{url.path}"


def _query(url: httpx.URL) -> dict[str, str]:
    return dict(parse_qsl(url.query.decode("ascii"), keep_blank_values=True))


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def parse_multipart(content_type: str, body: bytes) -> Json:
    """Summarize a two-part ``multipart/related`` upload (JSON metadata, then media)."""
    match = re.search(r"boundary=\"?([^\";]+)\"?", content_type)
    if match is None:
        raise ValueError("multipart body without boundary")
    delimiter = b"--" + match.group(1).encode()
    chunks = body.split(delimiter)
    if len(chunks) != 4 or chunks[0] != b"" or not chunks[3].startswith(b"--"):
        raise ValueError("expected a two-part multipart/related body")
    parts: list[tuple[str, bytes]] = []
    for chunk in chunks[1:3]:
        head, sep, payload = chunk.removeprefix(b"\r\n").partition(b"\r\n\r\n")
        if not sep or not payload.endswith(b"\r\n"):
            raise ValueError("malformed multipart part")
        part_type = ""
        for line in head.decode("latin-1").split("\r\n"):
            name, _, value = line.partition(":")
            if name.strip().lower() == "content-type":
                part_type = value.strip()
        parts.append((part_type, payload[:-2]))
    (_, metadata), (media_type, media) = parts
    return {
        "metadata": json.loads(metadata),
        "media_type": media_type,
        "media_size": len(media),
        "media_sha256": _sha256(media),
    }


def describe_request(request: httpx.Request, *, scrub: bool) -> Json:
    """The cassette form of ``request``; ``scrub`` replaces credentials with placeholders."""
    query = _query(request.url)
    if scrub:
        query = {k: SECRET_QUERY_PARAMS.get(k, v) for k, v in query.items()}
    url = _base_url(request.url)
    out: Json = {"method": request.method, "url": scrub_path(url) if scrub else url}
    if query:
        out["query"] = query
    headers: dict[str, str] = {}
    auth = request.headers.get("Authorization")
    if auth is not None:
        headers["Authorization"] = scrub_authorization(auth) if scrub else auth
    for name in RECORDED_REQUEST_HEADERS:
        if name in request.headers:
            headers[name] = request.headers[name]
    body = request.content
    content_type = request.headers.get("Content-Type", "")
    mime = content_type.split(";")[0].strip().lower()
    if body:
        if mime == "application/json":
            out["json"] = scrub_json(json.loads(body)) if scrub else json.loads(body)
        elif mime == "application/x-www-form-urlencoded":
            form = dict(parse_qsl(body.decode("ascii"), keep_blank_values=True))
            if scrub:
                form = {k: SECRET_FORM_FIELDS.get(k, v) for k, v in form.items()}
            out["form"] = form
        elif mime.startswith("multipart/"):
            out["multipart"] = parse_multipart(content_type, body)
        else:
            if content_type:
                headers["Content-Type"] = content_type
            out["body_size"] = len(body)
            out["body_sha256"] = _sha256(body)
    if headers:
        out["headers"] = headers
    return out


def describe_response(status: int, headers: httpx.Headers, content: bytes) -> Json:
    out: Json = {"status": status}
    kept: dict[str, str] = {}
    for name in RECORDED_RESPONSE_HEADERS:
        if name in headers:
            value = headers[name]
            kept[name] = scrub_url(value) if name == "Location" else value
    if kept:
        out["headers"] = kept
    if content:
        mime = headers.get("Content-Type", "").split(";")[0].strip().lower()
        if mime.endswith("json"):
            try:
                out["json"] = scrub_json(json.loads(content))
            except ValueError:
                out["text"] = content.decode("utf-8", "replace")
        elif mime.startswith("text/"):
            try:
                out["text"] = content.decode("utf-8")
            except UnicodeDecodeError:
                out["body_b64"] = base64.b64encode(content).decode("ascii")
        else:
            out["body_b64"] = base64.b64encode(content).decode("ascii")
    return out


def build_response(spec: Json, request: httpx.Request) -> httpx.Response:
    headers = httpx.Headers(spec.get("headers") or {})
    if "json" in spec:
        content = json.dumps(spec["json"]).encode()
        if "Content-Type" not in headers:
            headers["Content-Type"] = "application/json; charset=UTF-8"
    elif "text" in spec:
        content = str(spec["text"]).encode()
        if "Content-Type" not in headers:
            headers["Content-Type"] = "text/plain; charset=utf-8"
    elif "body_b64" in spec:
        content = base64.b64decode(spec["body_b64"])
    else:
        content = b""
    return httpx.Response(int(spec["status"]), headers=headers, content=content, request=request)


# ----- matching -------------------------------------------------------------------------


def match_request(expected: Json, request: httpx.Request) -> list[str]:
    """Differences between a cassette request and an actual request (empty: a match)."""
    try:
        actual = describe_request(request, scrub=False)
    except ValueError as exc:
        return [f"unreadable request body: {exc}"]
    problems: list[str] = []
    if str(expected.get("method", "")).upper() != actual["method"]:
        problems.append(f"method {actual['method']} != {expected.get('method')}")
    want_url = _base_url(httpx.URL(str(expected.get("url", ""))))
    if want_url != actual["url"]:
        problems.append(f"url {actual['url']} != {want_url}")
    want_query = {str(k): str(v) for k, v in (expected.get("query") or {}).items()}
    if want_query != actual.get("query", {}):
        problems.append(f"query {actual.get('query', {})} != {want_query}")
    want_headers = httpx.Headers(expected.get("headers") or {})
    for name, value in want_headers.items():
        got = request.headers.get(name)
        if got != value:
            problems.append(f"header {name}: {got!r} != {value!r}")
    if "authorization" not in want_headers and "authorization" in request.headers:
        problems.append("unexpected Authorization header")
    want_body = {k: expected[k] for k in BODY_KEYS if k in expected}
    got_body = {k: actual[k] for k in BODY_KEYS if k in actual}
    if want_body != got_body:
        problems.append(f"body {got_body} != {want_body}")
    return problems


class ReplayTransport(httpx.AsyncBaseTransport):
    """Serve a cassette's responses in order; fail on any request it does not expect."""

    def __init__(self, cassette: Cassette, name: str = "cassette") -> None:
        self.cassette = cassette
        self.name = name
        self.played = 0
        self.errors: list[str] = []

    def _fail(self, message: str) -> NoReturn:
        self.errors.append(message)
        raise CassetteMismatchError(message)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        index = self.played
        label = f"{self.name}: request #{index + 1} {request.method} {_base_url(request.url)}"
        if index >= len(self.cassette.interactions):
            self._fail(f"{label} is past the end of the cassette")
        interaction = self.cassette.interactions[index]
        problems = match_request(interaction["request"], request)
        if problems:
            self._fail(f"{label} does not match the cassette:\n  " + "\n  ".join(problems))
        self.played += 1
        return build_response(interaction["response"], request)

    def verify(self) -> None:
        """Raise if any request mismatched (even if swallowed) or interactions are unplayed."""
        if self.errors:
            raise CassetteMismatchError(self.errors[0])
        left = len(self.cassette.interactions) - self.played
        if left:
            nxt = self.cassette.interactions[self.played]["request"]
            raise CassetteMismatchError(
                f"{self.name}: {left} interaction(s) not played, next is "
                f"{nxt.get('method')} {nxt.get('url')}"
            )


class RecordingTransport(httpx.AsyncBaseTransport):
    """Pass requests to a live transport and keep scrubbed copies of every interaction."""

    def __init__(self, inner: httpx.AsyncBaseTransport) -> None:
        self.inner = inner
        self.interactions: list[Json] = []
        self._secrets: set[str] = set()

    def _remember(self, value: object) -> None:
        if isinstance(value, str) and len(value) >= _MIN_SECRET_LENGTH:
            self._secrets.add(value)

    def _collect(self, request: httpx.Request, response: httpx.Response, content: bytes) -> None:
        auth = request.headers.get("Authorization", "")
        self._remember(auth.partition(" ")[2])
        mime = request.headers.get("Content-Type", "").split(";")[0].strip().lower()
        if mime == "application/x-www-form-urlencoded":
            for k, v in parse_qsl(request.content.decode("ascii"), keep_blank_values=True):
                if k in SECRET_FORM_FIELDS:
                    self._remember(v)
        urls = [str(request.url), response.headers.get("Location", "")]
        if response.headers.get("Content-Type", "").split(";")[0].strip().endswith("json"):
            try:
                body = json.loads(content)
            except ValueError:
                body = None
            stack: list[Any] = [body]
            while stack:
                node = stack.pop()
                if isinstance(node, dict):
                    for k, v in node.items():
                        if k in SECRET_JSON_FIELDS:
                            self._remember(v)
                        stack.append(v)
                elif isinstance(node, list):
                    stack.extend(node)
                elif isinstance(node, str) and node.startswith("https://"):
                    urls.append(node)
        for url in urls:
            for k, v in parse_qsl(url.partition("?")[2], keep_blank_values=True):
                if k in SECRET_QUERY_PARAMS:
                    self._remember(v)
            for pattern, _ in SECRET_PATH_SEGMENTS:
                found = pattern.match(url)
                if found:
                    self._remember(found.group(2))

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        await request.aread()
        response = await self.inner.handle_async_request(request)
        try:
            content = await response.aread()
        finally:
            await response.aclose()
        self._collect(request, response, content)
        self.interactions.append(
            {
                "request": describe_request(request, scrub=True),
                "response": describe_response(response.status_code, response.headers, content),
            }
        )
        headers = [
            (k, v) for k, v in response.headers.multi_items() if k.lower() not in _HOP_HEADERS
        ]
        return httpx.Response(
            response.status_code, headers=headers, content=content, request=request
        )

    def cassette(self, scenario: str, params: Mapping[str, str]) -> Cassette:
        """The recorded cassette; raises if a secret survived scrubbing."""
        cassette = Cassette(scenario, dict(params), list(self.interactions))
        text = dump_cassette(cassette)
        leaked = [s for s in self._secrets if s in text and not s.startswith("REDACTED")]
        if leaked:
            raise AssertionError(f"{len(leaked)} secret value(s) survived scrubbing")
        return cassette

    async def aclose(self) -> None:
        await self.inner.aclose()
