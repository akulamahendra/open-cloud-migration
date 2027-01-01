"""Unit tests for the Box connector against httpx.MockTransport (Req 3.1).

No network: a small in-test router plays the Box API, upload and token endpoints.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import ssl
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from ocm.connectors import (
    AuthContext,
    AuthExpiredError,
    AuthRefreshError,
    Capability,
    ConnectorError,
    DestRef,
    ItemMeta,
    ItemNotFoundError,
    ItemType,
    Permission,
    RateLimitedError,
    Scope,
    TokenSet,
    TransientConnectorError,
    WriteOptions,
    box,
)
from ocm.connectors.box import (
    BOX_LIMITS,
    BOX_NOTE_MIME,
    HASH_ALGORITHM,
    BoxConflictError,
    BoxConnector,
    error_for_response,
    map_role,
    numbered_name,
)

T0 = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
API = "/2.0"
UPLOAD = "/api/2.0"
TOKEN_PATH = "/oauth2/token"  # noqa: S105 - URL path

Handler = Callable[[httpx.Request], httpx.Response]


def run[T](fn: Callable[[], Awaitable[T]]) -> T:
    async def main() -> T:
        return await fn()

    return asyncio.run(main())


def _constant(response: httpx.Response) -> Handler:
    def handler(_request: httpx.Request) -> httpx.Response:
        return response

    return handler


class Router:
    """Routes (method, path) to queued responses and records every request."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], list[Handler]] = {}
        self.requests: list[httpx.Request] = []

    def on(self, method: str, path: str, *handlers: Handler | httpx.Response) -> None:
        queue = self.routes.setdefault((method, path), [])
        for h in handlers:
            queue.append(_constant(h) if isinstance(h, httpx.Response) else h)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        queue = self.routes.get((request.method, request.url.path))
        if not queue:
            return httpx.Response(404, json={"type": "error", "status": 404, "code": "not_found"})
        handler = queue[0] if len(queue) == 1 else queue.pop(0)
        return handler(request)

    def find(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == path]


def ok(body: dict[str, Any], status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers)


def conflict(item: dict[str, Any], *, as_list: bool = False) -> httpx.Response:
    conflicts: Any = [item] if as_list else item
    body = {
        "type": "error",
        "status": 409,
        "code": "item_name_in_use",
        "context_info": {"conflicts": conflicts},
    }
    return httpx.Response(409, json=body)


def connector(router: Router, **kwargs: Any) -> BoxConnector:
    kwargs.setdefault("tokens", TokenSet("access-1", "refresh-1"))
    return BoxConnector(
        client_id="cid",
        client_secret="secret",  # noqa: S106 - test fixture
        transport=httpx.MockTransport(router),
        clock=lambda: T0,
        **kwargs,
    )


def file_item(item_id: str, name: str, size: int = 3, **extra: Any) -> dict[str, Any]:
    return {
        "type": "file",
        "id": item_id,
        "name": name,
        "size": size,
        "sha1": f"sha-{item_id}",
        "etag": "0",
        "version_number": "2",
        "file_version": {"type": "file_version", "id": f"v-{item_id}"},
        "content_created_at": "2023-05-01T10:00:00-07:00",
        "content_modified_at": "2023-06-01T10:00:00Z",
        "owned_by": {"type": "user", "login": "owner@corp.com"},
        **extra,
    }


def folder_item(item_id: str, name: str, **extra: Any) -> dict[str, Any]:
    return {"type": "folder", "id": item_id, "name": name, "size": 99, **extra}


def path_collection(*names: tuple[str, str]) -> dict[str, Any]:
    entries = [{"type": "folder", "id": "0", "name": "All Files"}]
    entries += [{"type": "folder", "id": i, "name": n} for i, n in names]
    return {"total_count": len(entries), "entries": entries}


async def collect[T](it: AsyncIterator[T]) -> list[T]:
    return [x async for x in it]


async def stream(*chunks: bytes) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


def file_meta(name: str, size: int) -> ItemMeta:
    return ItemMeta(
        source_id="src-1",
        name=name,
        path=f"/{name}",
        type=ItemType.FILE,
        size=size,
        created_at=T0 - timedelta(days=2),
        modified_at=T0 - timedelta(days=1),
    )


def multipart(request: httpx.Request) -> dict[str, bytes]:
    boundary = request.headers["Content-Type"].split("boundary=")[1].encode()
    parts: dict[str, bytes] = {}
    for chunk in request.content.split(b"--" + boundary):
        head, sep, body = chunk.partition(b"\r\n\r\n")
        match = re.search(rb'name="([^"]+)"', head)
        if sep and match:
            parts[match.group(1).decode()] = body.removesuffix(b"\r\n")
    return parts


def _form(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


def b64sha1(data: bytes) -> str:
    return base64.b64encode(hashlib.sha1(data, usedforsecurity=False).digest()).decode()


PARENT = DestRef("100", "/Dest")
PREFLIGHT = f"{API}/files/content"


# ----- limits, TLS, helpers -------------------------------------------------------------


def test_limits_and_capabilities() -> None:
    bx = connector(Router())
    limits = bx.limits()
    assert limits == BOX_LIMITS
    assert limits.max_name_length == 255
    assert {"/", "\\", "\x00"} <= limits.invalid_chars
    assert {".", ".."} <= limits.reserved_names
    assert limits.simple_upload_limit == 50 * 1024 * 1024
    assert connector(Router(), max_file_size=5).limits().max_file_size == 5
    for cap in (
        Capability.HASH,
        Capability.VERSIONS,
        Capability.TIMESTAMPS,
        Capability.CHANGE_FEED,
        Capability.PERMISSIONS,
        Capability.RESUMABLE_UPLOAD,
    ):
        assert bx.supports(cap)
    assert not bx.supports(Capability.EXPORT)


def test_tls_minimum_is_1_2() -> None:
    bx = connector(Router())
    assert bx.tls_context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert bx.tls_context.verify_mode == ssl.CERT_REQUIRED


def test_constructor_validation() -> None:
    with pytest.raises(ValueError):
        connector(Router(), page_size=1001)
    with pytest.raises(ValueError):
        connector(Router(), api_url="http://api.box.com/2.0")
    with pytest.raises(ConnectorError):
        connector(Router(), as_user="1\r\nX-Evil: 1")
    with pytest.raises(ConnectorError):
        connector(Router(), subject_type="enterprise")  # no subject id


def _response(status: int, body: dict[str, Any], **headers: str) -> httpx.Response:
    return httpx.Response(
        status, json=body, headers=headers, request=httpx.Request("GET", "https://api.box.com")
    )


def test_error_mapping() -> None:
    limited = error_for_response(
        _response(429, {"code": "rate_limit_exceeded"}, **{"Retry-After": "7"})
    )
    assert isinstance(limited, RateLimitedError) and limited.retry_after == 7.0
    assert isinstance(error_for_response(_response(503, {})), TransientConnectorError)
    assert isinstance(error_for_response(_response(500, {})), TransientConnectorError)
    assert isinstance(error_for_response(_response(401, {})), AuthExpiredError)
    assert isinstance(error_for_response(_response(404, {"code": "not_found"})), ItemNotFoundError)
    quota = error_for_response(_response(403, {"code": "storage_limit_exceeded"}))
    assert quota.code == "QUOTA_EXCEEDED" and not quota.retryable
    assert error_for_response(_response(507, {})).code == "QUOTA_EXCEEDED"
    body = {
        "code": "item_name_in_use",
        "context_info": {"conflicts": [{"id": "9", "type": "file"}]},
    }
    clash = error_for_response(_response(409, body))
    assert isinstance(clash, BoxConflictError) and clash.conflict == {"id": "9", "type": "file"}
    assert clash.code == "CONFLICT"


def test_numbered_name_and_role_map() -> None:
    assert numbered_name("report.pdf", 1) == "report (1).pdf"
    assert numbered_name(".env", 2) == ".env (2)"
    assert numbered_name("v1.2", 3, folder=True) == "v1.2 (3)"
    long = numbered_name("x" * 255 + ".txt", 12)
    assert len(long) <= 255 and long.endswith(" (12).txt")
    assert map_role("previewer") == ("previewer", False)
    assert map_role("co-owner") == ("co-owner", False)
    assert map_role("writer") == ("editor", False)
    assert map_role("owner") == ("co-owner", True)
    assert map_role("bogus") is None


# ----- OAuth ------------------------------------------------------------------------------


def test_authorization_url() -> None:
    url = urlsplit(connector(Router()).authorization_url("https://app/cb", "st"))
    query = parse_qs(url.query)
    assert url.netloc == "account.box.com"
    assert query == {
        "response_type": ["code"],
        "client_id": ["cid"],
        "redirect_uri": ["https://app/cb"],
        "state": ["st"],
    }


def test_authorization_code_flow_and_rotating_refresh() -> None:
    router = Router()
    router.on(
        "POST",
        TOKEN_PATH,
        ok({"access_token": "a1", "refresh_token": "r1", "expires_in": 3600}),
        ok({"access_token": "a2", "refresh_token": "r2", "expires_in": 3600}),
    )
    bx = connector(router, tokens=None)
    ctx = AuthContext("t1", "c1", redirect_uri="https://app/cb", authorization_code="code-1")
    tokens = run(lambda: bx.authorize(ctx))
    assert (tokens.access_token, tokens.refresh_token) == ("a1", "r1")
    assert tokens.expires_at == T0 + timedelta(hours=1)
    form = _form(router.requests[0])
    assert form == {
        "client_id": "cid",
        "client_secret": "secret",
        "grant_type": "authorization_code",
        "code": "code-1",
    }
    refreshed = run(lambda: bx.refresh(tokens))
    assert refreshed.refresh_token == "r2"  # noqa: S105 - Box rotates refresh tokens
    assert bx.tokens == refreshed
    assert _form(router.requests[1])["refresh_token"] == "r1"  # noqa: S105


def test_client_credentials_grant_and_refresh() -> None:
    router = Router()
    router.on("POST", TOKEN_PATH, ok({"access_token": "ccg", "expires_in": 3600}))
    bx = connector(router, tokens=None)
    params = {
        "grant_type": "client_credentials",
        "box_subject_type": "enterprise",
        "box_subject_id": "555",
    }
    tokens = run(lambda: bx.authorize(AuthContext("t", "c", params=params)))
    assert tokens.access_token == "ccg" and tokens.refresh_token is None  # noqa: S105
    form = _form(router.requests[0])
    assert form["grant_type"] == "client_credentials"
    assert (form["box_subject_type"], form["box_subject_id"]) == ("enterprise", "555")
    run(lambda: bx.refresh(tokens))  # a CCG token is renewed with a new grant
    assert _form(router.requests[1])["grant_type"] == "client_credentials"

    user_ccg = connector(router, tokens=None, subject_type="user", subject_id="77")
    run(lambda: user_ccg.refresh(TokenSet("old")))
    assert _form(router.requests[2])["box_subject_type"] == "user"
    with pytest.raises(ConnectorError) as bad:
        params = {"grant_type": "client_credentials", "box_subject_type": "admin"}
        run(lambda: bx.authorize(AuthContext("t", "c", params=params)))
    assert bad.value.code == "INVALID_REQUEST"


def test_refresh_rejected_raises_auth_refresh_error() -> None:
    router = Router()
    router.on("POST", TOKEN_PATH, ok({"error": "invalid_grant"}, 400))
    bx = connector(router)
    with pytest.raises(AuthRefreshError, match="invalid_grant"):
        run(lambda: bx.refresh(TokenSet("a", "r")))
    with pytest.raises(AuthRefreshError):
        run(lambda: bx.refresh(TokenSet("a")))  # no refresh token and no CCG subject


# ----- enumerate and read -----------------------------------------------------------------


def test_enumerate_marker_paging_parent_before_children() -> None:
    def root_items(request: httpx.Request) -> httpx.Response:
        if request.url.params.get("marker") == "m2":
            return ok({"entries": [file_item("A", "a.txt")], "next_marker": None})
        entries = [folder_item("F", "Docs"), {"type": "web_link", "id": "W", "name": "link"}]
        return ok({"entries": entries, "next_marker": "m2"})

    router = Router()
    router.on("GET", f"{API}/folders/0/items", root_items)
    note = file_item("N", "Plan.boxnote", extension="boxnote")
    router.on("GET", f"{API}/folders/F/items", ok({"entries": [file_item("B", "b.txt"), note]}))
    bx = connector(router, as_user="42")
    items = run(lambda: collect(bx.enumerate(Scope())))
    assert [(i.path, i.type, i.parent_id) for i in items] == [
        ("/Docs", ItemType.FOLDER, None),
        ("/a.txt", ItemType.FILE, None),
        ("/Docs/b.txt", ItemType.FILE, "F"),
        ("/Docs/Plan.boxnote", ItemType.FILE, "F"),
    ]
    folder, a, _, boxnote = items
    assert folder.size == 0 and folder.hash is None
    assert a.hash == "sha-A" and a.hash_algorithm == HASH_ALGORITHM == "sha1"
    assert a.created_at == datetime(2023, 5, 1, 17, tzinfo=UTC)
    assert a.modified_at == datetime(2023, 6, 1, 10, tzinfo=UTC)
    assert a.owner == "owner@corp.com" and a.version_count == 2
    assert a.mime_type == "text/plain" and a.extra["file_version_id"] == "v-A"
    assert boxnote.mime_type == BOX_NOTE_MIME
    first = router.requests[0]
    assert first.headers["Authorization"] == "Bearer access-1"
    assert first.headers["As-User"] == "42"
    assert first.url.params["usemarker"] == "true"
    assert first.url.params["limit"] == "1000"
    assert "sha1" in first.url.params["fields"].split(",")

    since = Scope(modified_since=datetime(2024, 1, 1, tzinfo=UTC))
    assert [i.path for i in run(lambda: collect(bx.enumerate(since)))] == ["/Docs"]


def test_enumerate_offset_paging_fallback() -> None:
    def items(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", "0"))
        entries = [file_item("A", "a.txt")] if offset == 0 else [file_item("B", "b.txt")]
        return ok({"entries": entries, "total_count": 2, "offset": offset, "limit": 1})

    router = Router()
    router.on("GET", f"{API}/folders/0/items", items)
    bx = connector(router, page_size=1)
    assert [i.name for i in run(lambda: collect(bx.enumerate(Scope())))] == ["a.txt", "b.txt"]
    assert router.requests[1].url.params["offset"] == "1"


def test_enumerate_root_ids_uses_path_collection() -> None:
    router = Router()
    raw = folder_item("F", "Q1", parent={"id": "P"}, path_collection=path_collection(("P", "Fin")))
    router.on("GET", f"{API}/folders/F", ok(raw))
    router.on("GET", f"{API}/folders/F/items", ok({"entries": [file_item("C", "c.txt")]}))
    file_raw = file_item("X", "x.txt", parent={"id": "0"}, path_collection=path_collection())
    router.on("GET", f"{API}/files/X", ok(file_raw))  # /folders/X is a 404
    bx = connector(router)
    items = run(lambda: collect(bx.enumerate(Scope(root_ids=("F", "X")))))
    assert [(i.path, i.parent_id) for i in items] == [
        ("/Fin/Q1", "P"),
        ("/x.txt", None),
        ("/Fin/Q1/c.txt", "F"),
    ]


def test_read_follows_redirect_without_auth_or_as_user() -> None:
    router = Router()
    location = "https://dl.boxcloud.com/d/1/abc"
    router.on("GET", f"{API}/files/A/content", httpx.Response(302, headers={"Location": location}))
    router.on("GET", "/d/1/abc", httpx.Response(200, content=b"hello world"))
    bx = connector(router, as_user="42")
    item = ItemMeta("A", "a.txt", "/a.txt", ItemType.FILE, size=11)
    assert run(lambda: collect(bx.read(item, 4))) == [b"hell", b"o wo", b"rld"]
    api_req, dl_req = router.requests
    assert api_req.headers["As-User"] == "42"
    assert "Authorization" not in dl_req.headers and "As-User" not in dl_req.headers


def test_read_maps_errors() -> None:
    router = Router()
    router.on(
        "GET", f"{API}/files/R/content", ok({"code": "rate_limited"}, 429, **{"Retry-After": "3"})
    )
    router.on("GET", f"{API}/files/S/content", ok({}, 502))
    router.on("GET", f"{API}/files/T/content", ok({}, 401))
    bx = connector(router)
    with pytest.raises(RateLimitedError) as limited:
        run(lambda: collect(bx.read(ItemMeta("R", "r", "/r", ItemType.FILE), 4)))
    assert limited.value.retry_after == 3.0
    with pytest.raises(TransientConnectorError):
        run(lambda: collect(bx.read(ItemMeta("S", "s", "/s", ItemType.FILE), 4)))
    with pytest.raises(AuthExpiredError):
        run(lambda: collect(bx.read(ItemMeta("T", "t", "/t", ItemType.FILE), 4)))
    with pytest.raises(ItemNotFoundError):
        run(lambda: collect(bx.read(ItemMeta("U", "u", "/u", ItemType.FILE), 4)))


# ----- write ------------------------------------------------------------------------------


def uploaded(item_id: str, name: str, body: bytes) -> httpx.Response:
    digest = hashlib.sha1(body, usedforsecurity=False).hexdigest()
    entry = {"type": "file", "id": item_id, "name": name, "size": len(body), "sha1": digest}
    return ok({"total_count": 1, "entries": [entry]}, 201)


def test_simple_upload_new_file() -> None:
    router = Router()
    router.on(
        "OPTIONS", PREFLIGHT, ok({"upload_url": "https://upload.box.com/api/2.0/files/content"})
    )
    router.on("POST", f"{UPLOAD}/files/content", uploaded("N1", "a.txt", b"abc"))
    bx = connector(router, as_user="42")
    result = run(
        lambda: bx.write(PARENT, file_meta("a.txt", 3), stream(b"ab", b"c"), WriteOptions())
    )
    assert result.action == "created"
    assert result.ref == DestRef("N1", "/Dest/a.txt")
    assert result.hash == hashlib.sha1(b"abc", usedforsecurity=False).hexdigest()
    assert result.hash_algorithm == "sha1" and result.size == 3
    preflight = json.loads(router.find("OPTIONS", PREFLIGHT)[0].content)
    assert preflight == {"name": "a.txt", "parent": {"id": "100"}, "size": 3}
    upload = router.find("POST", f"{UPLOAD}/files/content")[0]
    assert upload.url.host == "upload.box.com"
    assert upload.headers["As-User"] == "42"
    assert upload.headers["Content-MD5"] == hashlib.sha1(b"abc", usedforsecurity=False).hexdigest()
    parts = multipart(upload)
    assert list(parts) == ["attributes", "file"]  # Box requires attributes first
    assert parts["file"] == b"abc"
    assert json.loads(parts["attributes"]) == {
        "name": "a.txt",
        "parent": {"id": "100"},
        "content_created_at": "2023-12-31T03:04:05+00:00",
        "content_modified_at": "2024-01-01T03:04:05+00:00",
    }


def test_overwrite_uploads_new_version() -> None:
    router = Router()
    existing = {"type": "file", "id": "E1", "name": "a.txt", "file_version": {"id": "fv-1"}}
    router.on("OPTIONS", PREFLIGHT, conflict(existing))
    router.on("POST", f"{UPLOAD}/files/E1/content", uploaded("E1", "a.txt", b"new"))
    bx = connector(router)
    result = run(lambda: bx.write(PARENT, file_meta("a.txt", 3), stream(b"new"), WriteOptions()))
    assert result.action == "overwritten"
    assert result.prior_version_id == "fv-1"
    attrs = json.loads(
        multipart(router.find("POST", f"{UPLOAD}/files/E1/content")[0])["attributes"]
    )
    assert attrs == {"name": "a.txt", "content_modified_at": "2024-01-01T03:04:05+00:00"}
    assert not router.find("POST", f"{UPLOAD}/files/content")


def test_keep_both_renames_and_skip_returns_existing() -> None:
    def preflight(request: httpx.Request) -> httpx.Response:
        name = json.loads(request.content)["name"]
        if name in ("a.txt", "a (1).txt"):
            return conflict({"type": "file", "id": "E1", "name": name}, as_list=True)
        return ok({})

    router = Router()
    router.on("OPTIONS", PREFLIGHT, preflight)
    router.on("POST", f"{UPLOAD}/files/content", uploaded("N2", "a (2).txt", b"x"))
    router.on("GET", f"{API}/files/E1", ok(file_item("E1", "a.txt", size=9)))
    bx = connector(router)
    kept = run(
        lambda: bx.write(PARENT, file_meta("a.txt", 1), stream(b"x"), WriteOptions("keep_both"))
    )
    assert kept.action == "created" and kept.ref.path == "/Dest/a (2).txt"
    attrs = json.loads(multipart(router.find("POST", f"{UPLOAD}/files/content")[0])["attributes"])
    assert attrs["name"] == "a (2).txt"

    skipped = run(
        lambda: bx.write(PARENT, file_meta("a.txt", 1), stream(b"x"), WriteOptions("skip"))
    )
    assert skipped.action == "skipped"
    assert (skipped.ref.dest_id, skipped.size, skipped.hash) == ("E1", 9, "sha-E1")
    assert len(router.find("POST", f"{UPLOAD}/files/content")) == 1


def test_existing_folder_blocks_file_overwrite() -> None:
    router = Router()
    router.on("OPTIONS", PREFLIGHT, conflict({"type": "folder", "id": "D", "name": "a.txt"}))
    bx = connector(router)
    with pytest.raises(ConnectorError) as exc:
        run(lambda: bx.write(PARENT, file_meta("a.txt", 1), stream(b"x"), WriteOptions()))
    assert exc.value.code == "CONFLICT"


def test_name_taken_after_preflight_becomes_new_version() -> None:
    router = Router()
    router.on("OPTIONS", PREFLIGHT, ok({}))
    existing = {"type": "file", "id": "E1", "name": "a.txt", "file_version": {"id": "fv-1"}}
    router.on("POST", f"{UPLOAD}/files/content", conflict(existing))
    router.on("POST", f"{UPLOAD}/files/E1/content", uploaded("E1", "a.txt", b"abc"))
    bx = connector(router)
    result = run(lambda: bx.write(PARENT, file_meta("a.txt", 3), stream(b"abc"), WriteOptions()))
    assert result.action == "overwritten" and result.prior_version_id == "fv-1"
    assert multipart(router.find("POST", f"{UPLOAD}/files/E1/content")[0])["file"] == b"abc"


def test_rejects_invalid_names() -> None:
    bx = connector(Router())

    async def write_all() -> list[str]:
        codes = []
        for name in ("", " lead", "trail ", "a/b", "a\\b", "..", "x" * 256):
            try:
                await bx.write(PARENT, file_meta(name, 1), stream(b"x"), WriteOptions())
            except ConnectorError as exc:
                codes.append(exc.code)
        return codes

    assert run(write_all) == ["INVALID_NAME"] * 7


SESSION_BASE = f"{UPLOAD}/files/upload_sessions/S1"


def _session(part_size: int) -> httpx.Response:
    base = "https://upload.box.com" + SESSION_BASE
    body = {
        "id": "S1",
        "part_size": part_size,
        "total_parts": 3,
        "session_endpoints": {"upload_part": base, "commit": f"{base}/commit", "abort": base},
    }
    return ok(body, 201)


def _part(request: httpx.Request) -> httpx.Response:
    start = int(request.headers["Content-Range"].split()[1].split("-")[0])
    sha = hashlib.sha1(request.content, usedforsecurity=False).hexdigest()
    return ok(
        {
            "part": {
                "part_id": f"p{start}",
                "offset": start,
                "size": len(request.content),
                "sha1": sha,
            }
        }
    )


def test_chunked_upload_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(box, "SIMPLE_UPLOAD_LIMIT", 4)
    payload = b"0123456789"
    sleeps: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    router = Router()
    router.on("OPTIONS", PREFLIGHT, ok({}))
    router.on("POST", f"{UPLOAD}/files/upload_sessions", _session(4))
    router.on("PUT", SESSION_BASE, _part)
    router.on(
        "POST",
        f"{SESSION_BASE}/commit",
        httpx.Response(202, headers={"Retry-After": "2"}),
        uploaded("N3", "big.bin", payload),
    )
    bx = connector(router, sleep=fake_sleep)
    meta = file_meta("big.bin", len(payload))
    result = run(lambda: bx.write(PARENT, meta, stream(b"012", b"3456", b"789"), WriteOptions()))
    assert result.action == "created" and result.ref.dest_id == "N3"
    session_req = json.loads(router.find("POST", f"{UPLOAD}/files/upload_sessions")[0].content)
    assert session_req == {"folder_id": "100", "file_size": 10, "file_name": "big.bin"}
    parts = router.find("PUT", SESSION_BASE)
    assert [p.content for p in parts] == [b"0123", b"4567", b"89"]
    assert [p.headers["Content-Range"] for p in parts] == [
        "bytes 0-3/10",
        "bytes 4-7/10",
        "bytes 8-9/10",
    ]
    assert [p.headers["Digest"] for p in parts] == [f"sha={b64sha1(p.content)}" for p in parts]
    commits = router.find("POST", f"{SESSION_BASE}/commit")
    assert len(commits) == 2 and sleeps == [2.0]
    assert commits[-1].headers["Digest"] == f"sha={b64sha1(payload)}"
    commit_body = json.loads(commits[-1].content)
    assert [p["part_id"] for p in commit_body["parts"]] == ["p0", "p4", "p8"]
    assert commit_body["attributes"]["content_created_at"] == "2023-12-31T03:04:05+00:00"


def test_chunked_upload_aborts_on_size_mismatch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(box, "SIMPLE_UPLOAD_LIMIT", 4)
    router = Router()
    router.on("OPTIONS", PREFLIGHT, ok({}))
    router.on("POST", f"{UPLOAD}/files/upload_sessions", _session(4))
    router.on("PUT", SESSION_BASE, _part)
    router.on("DELETE", SESSION_BASE, httpx.Response(204))
    bx = connector(router)
    with pytest.raises(ConnectorError) as exc:
        meta = file_meta("big.bin", 8)
        run(lambda: bx.write(PARENT, meta, stream(b"01", b"234", b"56789"), WriteOptions()))
    assert exc.value.code == "SIZE_MISMATCH"
    assert router.find("DELETE", SESSION_BASE)

    with pytest.raises(ConnectorError) as unknown:
        meta = file_meta("big.bin", 0)
        run(lambda: bx.write(PARENT, meta, stream(b"0123456789"), WriteOptions()))
    assert unknown.value.code == "SIZE_REQUIRED"


def test_folder_create_merge_and_keep_both() -> None:
    def create(request: httpx.Request) -> httpx.Response:
        name = json.loads(request.content)["name"]
        if name == "Docs":
            return conflict({"type": "folder", "id": "D1", "name": "Docs"}, as_list=True)
        return ok(folder_item("D2", name), 201)

    router = Router()
    router.on("POST", f"{API}/folders", create)
    bx = connector(router)
    meta = ItemMeta("s", "Docs", "/Docs", ItemType.FOLDER)
    merged = run(lambda: bx.write(PARENT, meta, stream(), WriteOptions()))
    assert (merged.action, merged.ref.dest_id, merged.size) == ("skipped", "D1", 0)
    renamed = run(lambda: bx.write(PARENT, meta, stream(), WriteOptions("keep_both")))
    assert renamed.action == "created" and renamed.ref.path == "/Dest/Docs (1)"
    assert json.loads(router.requests[0].content) == {"name": "Docs", "parent": {"id": "100"}}


# ----- permissions ------------------------------------------------------------------------


def test_read_permissions_collaborations_and_shared_link() -> None:
    collabs = {
        "entries": [
            {
                "id": "c1",
                "role": "editor",
                "status": "accepted",
                "accessible_by": {"type": "user", "login": "ann@corp.com"},
                "item": {"type": "folder", "id": "F"},
            },
            {
                "id": "c2",
                "role": "viewer",
                "status": "pending",
                "accessible_by": None,
                "invite_email": "ext@other.com",
                "item": {"type": "folder", "id": "P"},
            },
            {
                "id": "c3",
                "role": "previewer",
                "status": "accepted",
                "accessible_by": {"type": "group", "id": "9", "name": "Finance"},
                "item": {"type": "folder", "id": "F"},
            },
            {"id": "c4", "role": "viewer", "status": "rejected", "accessible_by": {"login": "x@y"}},
        ],
        "next_marker": None,
    }
    router = Router()
    router.on("GET", f"{API}/folders/F/collaborations", ok(collabs))
    router.on("GET", f"{API}/folders/F", ok({"shared_link": {"access": "company"}}))
    bx = connector(router, org_domains=["corp.com"])
    perms = run(lambda: bx.read_permissions(ItemMeta("F", "Docs", "/Docs", ItemType.FOLDER)))
    assert perms == [
        Permission("ann@corp.com", "editor", "user"),
        Permission("ext@other.com", "viewer", "user", external=True, inherited=True),
        Permission("Finance", "previewer", "group"),
        Permission("corp.com", "viewer", "domain"),
    ]


def test_write_permissions_creates_collaborations_without_notification() -> None:
    def collaborate(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if body["accessible_by"].get("login") == "dup@corp.com":
            return ok({"code": "user_already_collaborator"}, 400)
        if body["accessible_by"].get("login") == "bad@corp.com":
            return ok({"code": "access_denied_insufficient_permissions"}, 403)
        return ok({"id": f"col-{len(router.find('POST', f'{API}/collaborations'))}"}, 201)

    router = Router()
    router.on("GET", f"{API}/files/E1", ok({"type": "file", "id": "E1"}))
    router.on("POST", f"{API}/collaborations", collaborate)
    router.on(
        "GET", f"{API}/groups", ok({"entries": [{"id": "77", "name": "Finance"}], "total_count": 1})
    )
    router.on("PUT", f"{API}/files/E1", ok({"shared_link": {"access": "open"}}))
    bx = connector(router)
    perms = [
        Permission("ann@corp.com", "uploader"),
        Permission("bob@corp.com", "owner"),
        Permission("Finance", "viewer", "group"),
        Permission("Nobody", "viewer", "group"),
        Permission("dup@corp.com", "editor"),
        Permission("bad@corp.com", "editor"),
        Permission("eve@corp.com", "superuser"),
        Permission("anyone", "editor", "anyone"),
    ]
    results = run(lambda: bx.write_permissions(DestRef("E1", "/a.txt"), perms, notify=False))
    assert [(r.role, r.outcome, r.applied_id) for r in results] == [
        ("uploader", "applied", "col-1"),
        ("co-owner", "downgraded", "col-2"),
        ("viewer", "applied", "col-3"),
        ("viewer", "skipped_unmapped", None),
        ("editor", "applied", None),
        ("editor", "failed", None),
        ("superuser", "failed", None),
        ("editor", "applied", "shared_link:E1"),
    ]
    assert not any(r.notification_sent for r in results)
    posts = router.find("POST", f"{API}/collaborations")
    assert all(p.url.params["notify"] == "false" for p in posts)
    assert json.loads(posts[0].content) == {
        "item": {"type": "file", "id": "E1"},
        "accessible_by": {"type": "user", "login": "ann@corp.com"},
        "role": "uploader",
    }
    assert json.loads(posts[2].content)["accessible_by"] == {"type": "group", "id": "77"}
    link = json.loads(router.find("PUT", f"{API}/files/E1")[0].content)
    assert link == {
        "shared_link": {"access": "open", "permissions": {"can_download": True, "can_edit": True}}
    }


# ----- delete and versions ----------------------------------------------------------------


def test_delete_probes_type_and_refuses_root() -> None:
    router = Router()
    router.on("GET", f"{API}/folders/D", ok({"type": "folder", "id": "D"}))
    router.on("DELETE", f"{API}/folders/D", httpx.Response(204))
    router.on("DELETE", f"{API}/files/E", httpx.Response(204))
    router.on("GET", f"{API}/files/E", ok({"type": "file", "id": "E"}))
    bx = connector(router)
    run(lambda: bx.delete(DestRef("D", "/Docs")))
    assert router.find("DELETE", f"{API}/folders/D")[0].url.params["recursive"] == "true"
    run(lambda: bx.delete(DestRef("E", "/e.txt")))
    assert router.find("DELETE", f"{API}/files/E")
    with pytest.raises(ConnectorError):
        run(lambda: bx.delete(DestRef("0", "/")))


def test_versions_list_read_and_promote() -> None:
    versions = {
        "entries": [
            {
                "type": "file_version",
                "id": "v3",
                "sha1": "s3",
                "size": 3,
                "modified_at": "2024-01-03T00:00:00Z",
            },
            {"type": "file_version", "id": "v2", "trashed_at": "2024-01-04T00:00:00Z"},
            {
                "type": "file_version",
                "id": "v1",
                "sha1": "s1",
                "size": 1,
                "modified_at": "2024-01-01T00:00:00Z",
            },
        ],
        "total_count": 3,
        "offset": 0,
        "limit": 1000,
    }
    router = Router()
    router.on("GET", f"{API}/files/E/versions", ok(versions))
    router.on("GET", f"{API}/files/E/content", httpx.Response(200, content=b"old"))
    router.on(
        "POST", f"{API}/files/E/versions/current", ok({"type": "file_version", "id": "v9"}, 201)
    )
    bx = connector(router)
    item = ItemMeta("E", "e.txt", "/e.txt", ItemType.FILE)
    listed = run(lambda: bx.list_versions(item))
    assert [(v.version_id, v.hash, v.hash_algorithm, v.size) for v in listed] == [
        ("v1", "s1", "sha1", 1),
        ("v3", "s3", "sha1", 3),
    ]
    assert run(lambda: collect(bx.read_version(item, "v1", 10))) == [b"old"]
    assert router.find("GET", f"{API}/files/E/content")[0].url.params["version"] == "v1"
    run(lambda: bx.restore_version(DestRef("E", "/e.txt"), "v1"))
    promote = router.find("POST", f"{API}/files/E/versions/current")[0]
    assert json.loads(promote.content) == {"type": "file_version", "id": "v1"}


# ----- events -----------------------------------------------------------------------------


def test_initial_changes_enumerate_from_current_position() -> None:
    router = Router()
    router.on("GET", f"{API}/events", ok({"entries": [], "next_stream_position": "500"}))
    router.on("GET", f"{API}/folders/0/items", ok({"entries": [file_item("A", "a.txt")]}))
    bx = connector(router)
    changes = run(lambda: collect(bx.changes(None)))
    assert [(c.kind, c.source_id, c.cursor) for c in changes] == [("created", "A", "500")]
    events = router.find("GET", f"{API}/events")[0]
    assert events.url.params["stream_position"] == "now"
    assert events.url.params["stream_type"] == "changes"


def test_changes_from_event_stream() -> None:
    def events(request: httpx.Request) -> httpx.Response:
        position = request.url.params["stream_position"]
        if position == "100":
            entries = [
                {
                    "event_id": "e1",
                    "event_type": "ITEM_UPLOAD",
                    "source": {"type": "file", "id": "A"},
                },
                {
                    "event_id": "e1",
                    "event_type": "ITEM_UPLOAD",
                    "source": {"type": "file", "id": "A"},
                },
                {
                    "event_id": "e2",
                    "event_type": "ITEM_PREVIEW",
                    "source": {"type": "file", "id": "A"},
                },
                {
                    "event_id": "e3",
                    "event_type": "ITEM_TRASH",
                    "source": {"type": "file", "id": "B"},
                },
            ]
            return ok({"entries": entries, "next_stream_position": "200"})
        if position == "200":
            entries = [
                {
                    "event_id": "e4",
                    "event_type": "ITEM_CREATE",
                    "source": {"type": "folder", "id": "F"},
                },
                {
                    "event_id": "e5",
                    "event_type": "ITEM_RENAME",
                    "source": {"type": "file", "id": "G"},
                },
            ]
            return ok({"entries": entries, "next_stream_position": "300"})
        return ok({"entries": [], "next_stream_position": "300"})

    router = Router()
    router.on("GET", f"{API}/events", events)
    first_upload = file_item(
        "A", "a.txt", version_number="1", path_collection=path_collection(("F", "Docs"))
    )
    router.on("GET", f"{API}/files/A", ok(first_upload))
    router.on(
        "GET", f"{API}/folders/F", ok(folder_item("F", "Docs", path_collection=path_collection()))
    )
    bx = connector(router)
    changes = run(lambda: collect(bx.changes("100")))
    assert [(c.kind, c.source_id, c.cursor) for c in changes] == [
        ("created", "A", "100#ocm-skip=1"),  # first version of a new file
        ("deleted", "B", "200"),
        ("created", "F", "200#ocm-skip=1"),
        ("deleted", "G", "300"),  # 404 when fetched
    ]
    assert changes[0].item is not None and changes[0].item.path == "/Docs/a.txt"
    assert changes[2].item is not None and changes[2].item.type is ItemType.FOLDER

    resumed = run(lambda: collect(bx.changes("200#ocm-skip=1")))
    assert [(c.kind, c.source_id) for c in resumed] == [("deleted", "G")]
    with pytest.raises(ConnectorError) as bad:
        run(lambda: collect(bx.changes("https://evil")))
    assert bad.value.code == "INVALID_CURSOR"
