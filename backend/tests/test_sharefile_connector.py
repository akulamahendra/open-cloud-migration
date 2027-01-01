"""Unit tests for the Citrix ShareFile connector against httpx.MockTransport (Req 3.1).

No network: a small in-test router plays the ShareFile API v3, its storage zone and the
token endpoint.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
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
    CapabilityNotSupportedError,
    ConnectorError,
    DestRef,
    ItemMeta,
    ItemNotFoundError,
    ItemType,
    Permission,
    PermissionResult,
    RateLimitedError,
    Scope,
    TokenSet,
    TransientConnectorError,
    WriteOptions,
)
from ocm.connectors.sharefile import (
    HASH_ALGORITHM,
    MIN_CHUNK,
    SHAREFILE_LIMITS,
    ShareFileConnector,
    error_for_response,
    role_for_flags,
)

T0 = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
API = "/sf/v3"
TOKEN_PATH = "/oauth/token"  # noqa: S105 - URL path
STORAGE = "https://storage-1.sharefile.com"
CHUNK_URI = f"{STORAGE}/upload-streaming-2.aspx?uploadid=up-1"
MD5_A = "a" * 32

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
            body = {"code": "NotFound", "message": {"lang": "en-US", "value": "Item not found"}}
            return httpx.Response(404, json=body)
        handler = queue[0] if len(queue) == 1 else queue.pop(0)
        return handler(request)

    def find(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == path]


def ok(body: Any, status: int = 200, /, **headers: str) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers)


def feed(*values: dict[str, Any]) -> httpx.Response:
    return ok({"value": list(values)})


def connector(router: Router, **kwargs: Any) -> ShareFileConnector:
    kwargs.setdefault("tokens", TokenSet("access-1", "refresh-1"))
    kwargs.setdefault("subdomain", "acme")
    return ShareFileConnector(
        client_id="cid",
        client_secret="secret",  # noqa: S106 - test fixture
        transport=httpx.MockTransport(router),
        clock=lambda: T0,
        **kwargs,
    )


def items(item_id: str, suffix: str = "") -> str:
    return f"{API}/Items({item_id}){suffix}"


def file_raw(item_id: str, name: str, size: int = 3, **extra: Any) -> dict[str, Any]:
    return {
        "odata.type": "ShareFile.Api.Models.File",
        "Id": item_id,
        "Name": name,
        "FileName": name,
        "FileSizeBytes": size,
        "Hash": MD5_A.upper(),
        "CreationDate": "2024-01-01T10:00:00.1234567Z",
        "ClientCreatedDate": "2023-05-01T08:00:00Z",
        "ClientModifiedDate": "2023-06-01T09:30:00.5Z",
        "StreamID": f"st-{item_id}",
        **extra,
    }


def folder_raw(item_id: str, name: str, **extra: Any) -> dict[str, Any]:
    return {
        "odata.type": "ShareFile.Api.Models.Folder",
        "Id": item_id,
        "Name": name,
        "FileName": name,
        "FileCount": 1,
        "CreationDate": "2022-01-01T00:00:00Z",
        "ProgenyEditDate": "2024-01-01T00:00:00Z",
        **extra,
    }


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


def upload_reply(item_id: str, data: bytes) -> httpx.Response:
    md5 = hashlib.md5(data, usedforsecurity=False).hexdigest()
    return ok({"error": False, "value": [{"id": item_id, "md5": md5, "size": len(data)}]})


def body_of(request: httpx.Request) -> Any:
    return json.loads(request.content)


# ----- limits, TLS, helpers -------------------------------------------------------------


def test_limits_and_capabilities() -> None:
    sf = connector(Router())
    limits = sf.limits()
    assert limits is SHAREFILE_LIMITS
    assert limits.max_file_size == 100 * 1000**3
    assert limits.max_name_length == 255
    assert set('\\/:*?"<>|') <= limits.invalid_chars
    for cap in (
        Capability.HASH,
        Capability.VERSIONS,
        Capability.TIMESTAMPS,
        Capability.PERMISSIONS,
        Capability.RESUMABLE_UPLOAD,
    ):
        assert sf.supports(cap)
    assert not sf.supports(Capability.CHANGE_FEED)
    with pytest.raises(CapabilityNotSupportedError):
        sf.changes(None)
    assert connector(Router(), chunk_size=MIN_CHUNK).limits().simple_upload_limit == MIN_CHUNK


def test_tls_minimum_is_1_2() -> None:
    sf = connector(Router())
    assert sf.tls_context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert sf.tls_context.verify_mode == ssl.CERT_REQUIRED


def test_rejects_bad_settings() -> None:
    with pytest.raises(ValueError):
        connector(Router(), chunk_size=MIN_CHUNK - 1)
    with pytest.raises(ValueError):
        connector(Router(), page_size=1001)
    with pytest.raises(ConnectorError):
        connector(Router(), subdomain="evil.com/x")
    with pytest.raises(ConnectorError):
        connector(Router(), apicp="evil.example")
    with pytest.raises(ConnectorError):
        connector(Router(), root_id="fo1)/../x")
    sf = connector(Router(), subdomain="Acme", apicp="SF-API.EU", root_id="AllShared")
    assert sf.api_base == "https://acme.sf-api.eu/sf/v3"
    assert sf.root_id == "allshared"
    with pytest.raises(AuthExpiredError):
        _ = connector(Router(), subdomain=None).api_base


def test_role_for_flags() -> None:
    assert role_for_flags(["CanView"]) == "viewer"
    assert role_for_flags(["CanView", "CanDownload"]) == "downloader"
    assert role_for_flags(["CanDownload"]) == "downloader"  # download implies view
    assert role_for_flags(["CanView", "CanUpload"]) == "uploader"
    assert role_for_flags(["CanView", "CanDownload", "CanUpload"]) == "contributor"
    assert role_for_flags(["CanView", "CanDownload", "CanUpload", "CanDelete"]) == "editor"
    every = ["CanView", "CanDownload", "CanUpload", "CanDelete", "CanManagePermissions"]
    assert role_for_flags(every) == "manager"
    # No exact role: the highest role whose flags are all granted.
    assert role_for_flags(["CanView", "CanDownload", "CanDelete"]) == "downloader"
    assert role_for_flags([]) is None


# ----- error mapping ----------------------------------------------------------------------


def _err(status: int, body: str = "", **headers: str) -> ConnectorError:
    request = httpx.Request("GET", "https://acme.sf-api.com/sf/v3/Items(home)")
    return error_for_response(
        httpx.Response(status, text=body, headers=headers, request=request), T0
    )


def test_error_mapping() -> None:
    assert isinstance(_err(401), AuthExpiredError)
    limited = _err(429, **{"Retry-After": "7"})
    assert isinstance(limited, RateLimitedError)
    assert limited.retry_after == 7.0
    dated = _err(429, **{"Retry-After": "Tue, 02 Jan 2024 03:04:15 GMT"})
    assert isinstance(dated, RateLimitedError)
    assert dated.retry_after == 10.0
    assert isinstance(_err(500), TransientConnectorError)
    assert isinstance(_err(503), TransientConnectorError)
    assert isinstance(_err(404), ItemNotFoundError)
    forbidden = _err(403, '{"code": "Forbidden", "message": {"value": "No access"}}')
    assert forbidden.code == "FORBIDDEN"
    assert "No access" in str(forbidden)
    assert _err(409).code == "CONFLICT"
    assert _err(507).code == "QUOTA_EXCEEDED"
    assert _err(418).code == "HTTP_418"


def test_requests_carry_bearer_and_errors_map() -> None:
    router = Router()
    router.on("GET", items("fo1"), ok(folder_raw("fo1", "A")))
    router.on("GET", items("fo2"), httpx.Response(429, headers={"Retry-After": "3"}))
    sf = connector(router)
    run(lambda: sf._get_json(sf._item_url("fo1")))
    request = router.requests[0]
    assert request.headers["Authorization"] == "Bearer access-1"
    assert request.url.host == "acme.sf-api.com"
    with pytest.raises(RateLimitedError) as info:
        run(lambda: sf._get_json(sf._item_url("fo2")))
    assert info.value.retry_after == 3.0

    def boom(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    broken = ShareFileConnector(
        client_id="c", subdomain="acme", tokens=TokenSet("a"), transport=httpx.MockTransport(boom)
    )
    with pytest.raises(TransientConnectorError):
        run(lambda: broken._get_json(broken._item_url("fo1")))
    with pytest.raises(AuthExpiredError):
        unauth = connector(router, tokens=None)
        run(lambda: unauth._get_json(unauth._item_url("fo1")))


# ----- OAuth ------------------------------------------------------------------------------


def _form(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


def test_authorization_url() -> None:
    url = urlsplit(connector(Router(), subdomain=None).authorization_url("https://app/cb", "st"))
    query = parse_qs(url.query)
    assert url.netloc == "secure.sharefile.com"
    assert url.path == "/oauth/authorize"
    assert query["response_type"] == ["code"]
    assert query["client_id"] == ["cid"]
    assert query["state"] == ["st"]


def test_authorization_code_sets_base_url_and_refresh() -> None:
    router = Router()
    router.on(
        "POST",
        TOKEN_PATH,
        ok(
            {
                "access_token": "a1",
                "refresh_token": "r1",
                "expires_in": 28800,
                "subdomain": "acme",
                "apicp": "sf-api.eu",
                "appcp": "sharefile.eu",
            }
        ),
        ok({"access_token": "a2", "expires_in": 28800}),
    )
    sf = connector(router, tokens=None, subdomain=None)
    ctx = AuthContext(
        "t1",
        "c1",
        redirect_uri="https://app/cb",
        authorization_code="code-1",
        params={"subdomain": "acme", "apicp": "sf-api.com", "appcp": "sharefile.com"},
    )
    tokens = run(lambda: sf.authorize(ctx))
    assert tokens.access_token == "a1"  # noqa: S105
    assert tokens.expires_at == T0 + timedelta(hours=8)
    first = router.requests[0]
    assert first.url.host == "acme.sharefile.com"
    form = _form(first)
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == "code-1"
    assert form["client_id"] == "cid"
    assert form["client_secret"] == "secret"  # noqa: S105
    assert sf.api_base == "https://acme.sf-api.eu/sf/v3"  # from the token response

    refreshed = run(lambda: sf.refresh(tokens))
    assert router.requests[1].url.host == "acme.sharefile.eu"
    assert _form(router.requests[1])["refresh_token"] == "r1"  # noqa: S105
    assert refreshed.access_token == "a2"  # noqa: S105
    assert refreshed.refresh_token == "r1"  # noqa: S105 - kept when none is returned
    assert sf.tokens is refreshed


def test_oauth_failures() -> None:
    router = Router()
    router.on("POST", TOKEN_PATH, ok({"error": "invalid_grant"}, 400))
    sf = connector(router)
    with pytest.raises(AuthRefreshError):
        run(lambda: sf.refresh(TokenSet("a", "bad")))
    with pytest.raises(AuthRefreshError):
        run(lambda: sf.refresh(TokenSet("a")))
    with pytest.raises(ConnectorError) as info:
        run(lambda: sf.authorize(AuthContext("t", "c")))
    assert info.value.code == "INVALID_REQUEST"
    with pytest.raises(ConnectorError) as info:
        run(lambda: sf.authorize(AuthContext("t", "c", authorization_code="x")))
    assert info.value.code == "AUTH_FAILED"

    evil = Router()
    evil.on("POST", TOKEN_PATH, ok({"access_token": "a", "apicp": "evil.example"}))
    sf = connector(evil)
    with pytest.raises(ConnectorError) as info:
        run(lambda: sf.refresh(TokenSet("a", "r")))
    assert info.value.code == "AUTH_FAILED"
    assert sf.apicp == "sf-api.com"

    throttled = Router()
    throttled.on("POST", TOKEN_PATH, httpx.Response(429, headers={"Retry-After": "30"}))
    with pytest.raises(RateLimitedError):
        run(lambda: connector(throttled).refresh(TokenSet("a", "r")))


# ----- enumerate and read -----------------------------------------------------------------


def test_enumerate_home_pages_and_walks_folders() -> None:
    router = Router()
    router.on(
        "GET",
        items("home", "/Children"),
        feed(folder_raw("fo1", "Docs"), file_raw("fi1", "top.txt")),
        feed({"odata.type": "ShareFile.Api.Models.Link", "Id": "li1", "Name": "link"}),
    )
    router.on(
        "GET",
        items("fo1", "/Children"),
        feed(file_raw("fi2", "a.txt", 10), folder_raw("fo1", "Docs")),  # repeat is skipped
        feed(),
    )
    sf = connector(router, page_size=2, owner="owner@acme.com")
    found = run(lambda: collect(sf.enumerate(Scope())))
    assert [(m.source_id, m.path, m.parent_id) for m in found] == [
        ("fo1", "/Docs", None),
        ("fi1", "/top.txt", None),
        ("fi2", "/Docs/a.txt", "fo1"),
    ]
    top = found[1]
    assert top.type is ItemType.FILE
    assert top.hash == MD5_A
    assert top.hash_algorithm == HASH_ALGORITHM
    assert top.created_at == datetime(2023, 5, 1, 8, 0, tzinfo=UTC)
    assert top.modified_at == datetime(2023, 6, 1, 9, 30, 0, 500000, tzinfo=UTC)
    assert top.extra == {"stream_id": "st-fi1"}
    assert top.owner == "owner@acme.com"
    assert found[0].modified_at == datetime(2024, 1, 1, tzinfo=UTC)
    pages = router.find("GET", items("home", "/Children"))
    assert [(p.url.params["$top"], p.url.params["$skip"]) for p in pages] == [
        ("2", "0"),
        ("2", "2"),
    ]
    assert "Hash" in pages[0].url.params["$select"]


def test_enumerate_named_root_and_modified_since() -> None:
    router = Router()
    router.on("GET", items("fo9"), ok(folder_raw("fo9", "Projects")))
    router.on(
        "GET",
        items("fo9", "/Children"),
        feed(
            file_raw("old", "old.txt", ClientModifiedDate="2020-01-01T00:00:00Z"),
            file_raw("new", "new.txt", ClientModifiedDate="2024-01-01T00:00:00Z"),
        ),
    )
    sf = connector(router)
    scope = Scope(root_ids=("fo9",), modified_since=datetime(2023, 1, 1, tzinfo=UTC))
    found = run(lambda: collect(sf.enumerate(scope)))
    assert [(m.source_id, m.path, m.parent_id) for m in found] == [
        ("fo9", "/Projects", None),
        ("new", "/Projects/new.txt", "fo9"),
    ]


def test_read_follows_redirect_without_sending_the_token() -> None:
    router = Router()
    location = f"{STORAGE}/download.ashx?dt=abc"
    router.on("GET", items("fi1", "/Download"), httpx.Response(302, headers={"Location": location}))
    router.on("GET", "/download.ashx", httpx.Response(200, content=b"abcdefg"))
    sf = connector(router)
    meta = ItemMeta("fi1", "a.txt", "/a.txt", ItemType.FILE, size=7)
    assert run(lambda: collect(sf.read(meta, 3))) == [b"abc", b"def", b"g"]
    first, second = router.requests
    assert first.url.params["redirect"] == "true"
    assert first.headers["Authorization"] == "Bearer access-1"
    assert second.url.host == "storage-1.sharefile.com"
    assert "Authorization" not in second.headers

    insecure = Router()
    insecure.on(
        "GET",
        items("fi1", "/Download"),
        httpx.Response(302, headers={"Location": "http://storage-1.sharefile.com/x"}),
    )
    with pytest.raises(ConnectorError) as info:
        run(lambda: collect(connector(insecure).read(meta, 3)))
    assert info.value.code == "INVALID_RESPONSE"


# ----- write ------------------------------------------------------------------------------


def _upload_router(*children: dict[str, Any]) -> Router:
    router = Router()
    router.on("GET", items("fo1", "/Children"), feed(*children))
    router.on("POST", items("fo1", "/Upload2"), ok({"Method": "Standard", "ChunkUri": CHUNK_URI}))
    return router


def test_write_standard_upload() -> None:
    router = _upload_router()
    router.on("POST", "/upload-streaming-2.aspx", upload_reply("fiN", b"hello"))
    sf = connector(router)
    parent = DestRef("fo1", "/Docs")
    result = run(
        lambda: sf.write(parent, file_meta("a.txt", 5), stream(b"he", b"llo"), WriteOptions())
    )
    assert result.ref == DestRef("fiN", "/Docs/a.txt")
    assert result.action == "created"
    assert result.size == 5
    assert result.hash == hashlib.md5(b"hello", usedforsecurity=False).hexdigest()
    assert result.hash_algorithm == "md5"
    assert result.prior_version_id is None
    (spec,) = router.find("POST", items("fo1", "/Upload2"))
    body = body_of(spec)
    assert body["Method"] == "Standard"
    assert body["Raw"] is True
    assert body["FileName"] == "a.txt"
    assert body["FileLength"] == 5
    assert body["Overwrite"] is False
    assert body["Unzip"] is False
    assert body["ClientCreatedDate"] == "2023-12-31T03:04:05.000Z"
    assert body["ClientModifiedDate"] == "2024-01-01T03:04:05.000Z"
    (chunk,) = router.find("POST", "/upload-streaming-2.aspx")
    assert chunk.content == b"hello"
    assert chunk.url.params["uploadid"] == "up-1"
    assert chunk.url.params["fmt"] == "json"
    assert "Authorization" not in chunk.headers


def test_write_conflict_policies() -> None:
    existing = file_raw("fiOld", "a.txt", 3)
    router = _upload_router(existing, file_raw("fiX", "a (1).txt"))
    router.on("POST", "/upload-streaming-2.aspx", upload_reply("fiNew", b"abc"))
    sf = connector(router)
    parent = DestRef("fo1", "/")

    over = run(lambda: sf.write(parent, file_meta("A.TXT", 3), stream(b"abc"), WriteOptions()))
    assert over.action == "overwritten"
    assert over.prior_version_id == "fiOld"
    assert over.ref.dest_id == "fiNew"
    assert body_of(router.find("POST", items("fo1", "/Upload2"))[-1])["Overwrite"] is True

    skip = WriteOptions(conflict="skip")
    skipped = run(lambda: sf.write(parent, file_meta("a.txt", 3), stream(b"abc"), skip))
    assert skipped.action == "skipped"
    assert skipped.ref == DestRef("fiOld", "/a.txt")
    assert skipped.hash == MD5_A
    assert len(router.find("POST", items("fo1", "/Upload2"))) == 1

    both = WriteOptions(conflict="keep_both", preserve_timestamps=False)
    kept = run(lambda: sf.write(parent, file_meta("a.txt", 3), stream(b"abc"), both))
    assert kept.action == "created"
    assert kept.ref.path == "/a (2).txt"
    body = body_of(router.find("POST", items("fo1", "/Upload2"))[-1])
    assert body["FileName"] == "a (2).txt"
    assert body["Overwrite"] is False
    assert "ClientModifiedDate" not in body

    folder_clash = _upload_router(folder_raw("foX", "a.txt"))
    with pytest.raises(ConnectorError) as info:
        run(
            lambda: connector(folder_clash).write(
                parent, file_meta("a.txt", 3), stream(b"abc"), WriteOptions()
            )
        )
    assert info.value.code == "CONFLICT"


def test_write_streamed_upload_in_chunks() -> None:
    data = b"x" * MIN_CHUNK + b"y" * 5
    router = _upload_router()
    router.on(
        "POST",
        "/upload-streaming-2.aspx",
        httpx.Response(200, text="OK"),
        upload_reply("fiBig", data),
    )
    sf = connector(router, chunk_size=MIN_CHUNK)
    meta = file_meta("big.bin", len(data))
    result = run(
        lambda: sf.write(DestRef("fo1", "/"), meta, stream(data[:100], data[100:]), WriteOptions())
    )
    assert result.ref.dest_id == "fiBig"
    assert result.size == len(data)
    assert result.hash == hashlib.md5(data, usedforsecurity=False).hexdigest()
    body = body_of(router.find("POST", items("fo1", "/Upload2"))[0])
    assert body["Method"] == "Streamed"
    assert body["FileLength"] == len(data)
    first, last = router.find("POST", "/upload-streaming-2.aspx")
    assert len(first.content) == MIN_CHUNK
    assert first.url.params["index"] == "0"
    assert first.url.params["byteOffset"] == "0"
    first_hash = hashlib.md5(data[:MIN_CHUNK], usedforsecurity=False).hexdigest()
    assert first.url.params["hash"] == first_hash
    assert "finish" not in first.url.params
    assert last.content == b"y" * 5
    assert last.url.params["index"] == "1"
    assert last.url.params["byteOffset"] == str(MIN_CHUNK)
    assert last.url.params["finish"] == "true"
    assert last.url.params["filehash"] == result.hash
    assert last.url.params["fmt"] == "json"


def test_resumable_small_file_uses_streamed_method() -> None:
    router = _upload_router()
    router.on("POST", "/upload-streaming-2.aspx", upload_reply("fiR", b"abc"))
    sf = connector(router)
    opts = WriteOptions(resumable=True)
    run(lambda: sf.write(DestRef("fo1", "/"), file_meta("r.txt", 3), stream(b"abc"), opts))
    assert body_of(router.find("POST", items("fo1", "/Upload2"))[0])["Method"] == "Streamed"
    (chunk,) = router.find("POST", "/upload-streaming-2.aspx")
    assert chunk.url.params["finish"] == "true"


def test_upload_failures_and_id_lookup() -> None:
    parent = DestRef("fo1", "/")
    failed = _upload_router()
    failed.on(
        "POST",
        "/upload-streaming-2.aspx",
        ok({"error": True, "errorMessage": "System error occurred", "errorCode": 500}),
    )
    with pytest.raises(ConnectorError) as info:
        run(
            lambda: connector(failed).write(
                parent, file_meta("a.txt", 3), stream(b"abc"), WriteOptions()
            )
        )
    assert info.value.code == "UPLOAD_FAILED"

    mismatch = _upload_router()
    mismatch.on("POST", "/upload-streaming-2.aspx", ok({"value": [{"id": "f", "md5": MD5_A}]}))
    with pytest.raises(ConnectorError) as info:
        run(
            lambda: connector(mismatch).write(
                parent, file_meta("a.txt", 3), stream(b"abc"), WriteOptions()
            )
        )
    assert info.value.code == "CHECKSUM_MISMATCH"

    # A plain "OK" reply has no id; the file is found by name in the parent folder.
    plain = Router()
    plain.on("GET", items("fo1", "/Children"), feed(), feed(file_raw("fiK", "a.txt")))
    plain.on("POST", items("fo1", "/Upload2"), ok({"Method": "Standard", "ChunkUri": CHUNK_URI}))
    plain.on("POST", "/upload-streaming-2.aspx", httpx.Response(200, text="OK"))
    result = run(
        lambda: connector(plain).write(
            parent, file_meta("a.txt", 3), stream(b"abc"), WriteOptions()
        )
    )
    assert result.ref.dest_id == "fiK"

    with pytest.raises(ConnectorError) as info:
        run(
            lambda: connector(Router()).write(
                parent, file_meta("a:b.txt", 3), stream(b"abc"), WriteOptions()
            )
        )
    assert info.value.code == "INVALID_NAME"


def test_write_folder_creates_and_merges() -> None:
    router = Router()
    router.on("GET", items("fo1", "/Children"), feed(folder_raw("foE", "Existing")))
    router.on("POST", items("fo1", "/Folder"), ok(folder_raw("foN", "New")))
    sf = connector(router)
    parent = DestRef("fo1", "/P")
    meta = ItemMeta("s", "New", "/New", ItemType.FOLDER)
    created = run(lambda: sf.write(parent, meta, stream(), WriteOptions()))
    assert created.ref == DestRef("foN", "/P/New")
    assert created.action == "created"
    (post,) = router.find("POST", items("fo1", "/Folder"))
    assert body_of(post) == {"Name": "New"}
    assert post.url.params["overwrite"] == "false"

    merged_meta = ItemMeta("s", "existing", "/existing", ItemType.FOLDER)
    merged = run(lambda: sf.write(parent, merged_meta, stream(), WriteOptions()))
    assert merged.action == "skipped"
    assert merged.ref == DestRef("foE", "/P/Existing")


# ----- permissions ------------------------------------------------------------------------


def _control(principal: dict[str, Any], *flags: str, owner: bool = False) -> dict[str, Any]:
    every = ("CanView", "CanDownload", "CanUpload", "CanDelete", "CanManagePermissions")
    return {"Principal": principal, "IsOwner": owner, **{f: f in flags for f in every}}


USER = "ShareFile.Api.Models.User"
GROUP = "ShareFile.Api.Models.Group"


def test_read_permissions_maps_flags_to_roles() -> None:
    router = Router()
    router.on(
        "GET",
        items("fo1", "/AccessControls"),
        feed(
            _control({"odata.type": USER, "Id": "u1", "Email": "own@acme.com"}, owner=True),
            _control({"odata.type": USER, "Id": "u2", "Email": "v@acme.com"}, "CanView"),
            _control(
                {"odata.type": USER, "Id": "u3", "Email": "x@other.com"},
                "CanView",
                "CanDownload",
                "CanUpload",
            ),
            _control({"odata.type": GROUP, "Id": "g1", "Name": "Sales"}, "CanView", "CanDownload"),
            _control({"odata.type": USER, "Id": "u4", "Email": "none@acme.com"}),
        ),
    )
    sf = connector(router, org_domains=["acme.com"])
    folder = ItemMeta("fo1", "A", "/A", ItemType.FOLDER)
    perms = run(lambda: sf.read_permissions(folder))
    assert perms == [
        Permission("own@acme.com", "owner", "user"),
        Permission("v@acme.com", "viewer", "user"),
        Permission("x@other.com", "contributor", "user", external=True),
        Permission("Sales", "downloader", "group"),
    ]
    assert router.find("GET", items("fo1", "/AccessControls"))[0].url.params["$expand"] == (
        "Principal"
    )
    file = ItemMeta("fi1", "a", "/a", ItemType.FILE)
    assert run(lambda: sf.read_permissions(file)) == []


def test_write_permissions_bulk_set_and_verify() -> None:
    router = Router()
    router.on("GET", items("fo1"), ok(folder_raw("fo1", "A")))
    router.on("GET", f"{API}/Groups", feed({"Id": "g1", "Name": "Sales"}))
    router.on("POST", items("fo1", "/AccessControls/BulkSet"), httpx.Response(204))
    router.on(
        "GET",
        items("fo1", "/AccessControls"),
        feed(
            _control({"odata.type": USER, "Id": "u1", "Email": "A@acme.com"}, "CanView"),
            _control({"odata.type": GROUP, "Id": "g1", "Name": "Sales"}, "CanView"),
            _control({"odata.type": USER, "Id": "u2", "Email": "boss@acme.com"}, "CanView"),
        ),
    )
    sf = connector(router)
    perms = [
        Permission("a@acme.com", "editor", "user"),
        Permission("sales", "viewer", "group"),
        Permission("boss@acme.com", "owner", "user"),
        Permission("anyone", "viewer", "anyone"),
        Permission("b@acme.com", "commenter", "user"),
        Permission("ghost@acme.com", "viewer", "user"),
    ]
    results = run(lambda: sf.write_permissions(DestRef("fo1", "/A"), perms, notify=False))
    assert results == [
        PermissionResult("a@acme.com", "editor", "applied", "u1", False),
        PermissionResult("sales", "viewer", "applied", "g1", False),
        PermissionResult("boss@acme.com", "manager", "downgraded", "u2", False),
        PermissionResult("anyone", "viewer", "failed"),
        PermissionResult("b@acme.com", "commenter", "failed"),
        PermissionResult("ghost@acme.com", "viewer", "failed"),  # not found on read-back
    ]
    (bulk,) = router.find("POST", items("fo1", "/AccessControls/BulkSet"))
    body = body_of(bulk)
    assert body["NotifyUser"] is False
    entries = body["AccessControlParams"]
    assert len(entries) == 4
    first = entries[0]
    assert first["NotifyUser"] is False
    assert first["Recursive"] is False
    assert first["AccessControl"] == {
        "Principal": {"Email": "a@acme.com"},
        "CanView": True,
        "CanDownload": True,
        "CanUpload": True,
        "CanDelete": True,
        "CanManagePermissions": False,
    }
    assert entries[1]["AccessControl"]["Principal"] == {"Id": "g1"}
    assert entries[2]["AccessControl"]["CanManagePermissions"] is True


def test_write_permissions_on_file_fails_and_rejected_entries_are_isolated() -> None:
    router = Router()
    router.on("GET", items("fi1"), ok(file_raw("fi1", "a.txt")))
    sf = connector(router)
    perm = Permission("a@acme.com", "viewer", "user")
    assert run(lambda: sf.write_permissions(DestRef("fi1", "/a"), [perm], False)) == [
        PermissionResult("a@acme.com", "viewer", "failed")
    ]

    def bulk(request: httpx.Request) -> httpx.Response:
        entries = body_of(request)["AccessControlParams"]
        emails = [e["AccessControl"]["Principal"]["Email"] for e in entries]
        if "bad@acme.com" in emails:
            return ok({"code": "BadRequest", "message": {"value": "Unknown user"}}, 400)
        return httpx.Response(204)

    router = Router()
    router.on("GET", items("fo1"), ok(folder_raw("fo1", "A")))
    router.on("POST", items("fo1", "/AccessControls/BulkSet"), bulk)
    router.on(
        "GET",
        items("fo1", "/AccessControls"),
        feed(_control({"odata.type": USER, "Id": "u1", "Email": "a@acme.com"}, "CanView")),
    )
    sf = connector(router)
    perms = [perm, Permission("bad@acme.com", "viewer", "user")]
    results = run(lambda: sf.write_permissions(DestRef("fo1", "/A"), perms, True))
    assert results == [
        PermissionResult("a@acme.com", "viewer", "applied", "u1", True),
        PermissionResult("bad@acme.com", "viewer", "failed"),
    ]
    assert len(router.find("POST", items("fo1", "/AccessControls/BulkSet"))) == 3


# ----- delete and versions ----------------------------------------------------------------


def test_delete() -> None:
    router = Router()
    router.on("DELETE", items("fi1"), httpx.Response(204))
    sf = connector(router)
    run(lambda: sf.delete(DestRef("fi1", "/a.txt")))
    (request,) = router.requests
    assert request.url.params["singleversion"] == "false"
    with pytest.raises(ConnectorError) as info:
        run(lambda: sf.delete(DestRef("home", "/")))
    assert info.value.code == "INVALID_REQUEST"
    with pytest.raises(ItemNotFoundError):
        run(lambda: sf.delete(DestRef("fi404", "/x")))


def test_versions_list_read_and_restore() -> None:
    router = Router()
    router.on(
        "GET",
        items("fi3", "/Versions"),
        feed(
            file_raw("fi3", "a.txt", 30, CreationDate="2024-03-01T00:00:00Z"),
            file_raw("fi2", "a.txt", 20, CreationDate="2024-02-01T00:00:00Z"),
            file_raw("fi1", "a.txt", 10, CreationDate="2024-01-01T00:00:00Z", Hash=None),
        ),
    )
    router.on("GET", items("fi1", "/Download"), httpx.Response(200, content=b"old"))
    sf = connector(router)
    meta = ItemMeta("fi3", "a.txt", "/a.txt", ItemType.FILE)
    versions = run(lambda: sf.list_versions(meta))
    assert [(v.version_id, v.size, v.hash) for v in versions] == [
        ("fi1", 10, None),
        ("fi2", 20, MD5_A),
    ]
    assert run(lambda: collect(sf.read_version(meta, "fi1", 2))) == [b"ol", b"d"]

    router.on("GET", items("fi3"), ok(file_raw("fi3", "a.txt", Parent={"Id": "fo1"})))
    router.on("POST", items("fo1", "/Upload2"), ok({"Method": "Standard", "ChunkUri": CHUNK_URI}))
    router.on("POST", "/upload-streaming-2.aspx", upload_reply("fi4", b"old"))
    run(lambda: sf.restore_version(DestRef("fi3", "/a.txt"), "fi1"))
    body = body_of(router.find("POST", items("fo1", "/Upload2"))[0])
    assert body["FileName"] == "a.txt"
    assert body["Overwrite"] is True
    assert router.find("POST", "/upload-streaming-2.aspx")[0].content == b"old"
    assert router.find("GET", items("fi3"))[0].url.params["$expand"] == "Parent"
