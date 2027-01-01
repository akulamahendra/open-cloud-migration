"""Unit tests for the Egnyte connector against httpx.MockTransport (Req 3.1).

No network: a small in-test router plays the Egnyte Public API and token endpoint.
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
)
from ocm.connectors.egnyte import (
    CHUNKED_HASH_ALGORITHM,
    EGNYTE_LIMITS,
    HASH_ALGORITHM,
    MIN_CHUNK,
    EgnyteConnector,
    classify_checksum,
    composite_checksum,
    encode_path,
    error_for_response,
)

T0 = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
FS = "/pubapi/v1/fs"
CONTENT = "/pubapi/v1/fs-content"
TOKEN_PATH = "/puboauth/token"  # noqa: S105 - URL path
SHA_A = "a" * 128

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
            return httpx.Response(404, json={"errorMessage": "Item not found"})
        handler = queue[0] if len(queue) == 1 else queue.pop(0)
        return handler(request)

    def find(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == path]


def ok(body: dict[str, Any], status: int = 200, /, **headers: str) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers)


def connector(router: Router, **kwargs: Any) -> EgnyteConnector:
    kwargs.setdefault("tokens", TokenSet("access-1", "refresh-1"))
    return EgnyteConnector(
        domain="acme",
        client_id="cid",
        client_secret="secret",  # noqa: S106 - test fixture
        transport=httpx.MockTransport(router),
        clock=lambda: T0,
        **kwargs,
    )


def file_raw(group_id: str, path: str, size: int = 3, **extra: Any) -> dict[str, Any]:
    return {
        "is_folder": False,
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "group_id": group_id,
        "entry_id": f"e-{group_id}",
        "size": size,
        "checksum": SHA_A,
        "last_modified": "Tue, 02 Apr 2019 05:12:44 GMT",
        "uploaded_by": "jsmith",
        "num_versions": 1,
        **extra,
    }


def folder_raw(folder_id: str, path: str, **extra: Any) -> dict[str, Any]:
    return {
        "is_folder": True,
        "name": path.rsplit("/", 1)[-1],
        "path": path,
        "folder_id": folder_id,
        "lastModified": 1554182069000,
        "uploaded": 1554178564015,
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
        modified_at=T0 - timedelta(days=1),
    )


# ----- limits, TLS, helpers -------------------------------------------------------------


def test_limits_and_capabilities() -> None:
    eg = connector(Router())
    limits = eg.limits()
    assert limits is EGNYTE_LIMITS
    assert limits.max_path_length == 5000
    assert limits.max_name_length == 245
    assert set('\\/":<>|*?') <= limits.invalid_chars
    assert {"desktop.ini", ".ds_store"} <= limits.reserved_names
    assert limits.simple_upload_limit == 100 * 1024 * 1024
    for cap in (
        Capability.HASH,
        Capability.VERSIONS,
        Capability.TIMESTAMPS,
        Capability.CHANGE_FEED,
        Capability.PERMISSIONS,
        Capability.RESUMABLE_UPLOAD,
    ):
        assert eg.supports(cap)
    assert not eg.supports(Capability.EXPORT)


def test_tls_minimum_is_1_2() -> None:
    eg = connector(Router())
    assert eg.tls_context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert eg.tls_context.verify_mode == ssl.CERT_REQUIRED


def test_rejects_bad_settings() -> None:
    with pytest.raises(ValueError):
        connector(Router(), chunk_size=MIN_CHUNK - 1)
    with pytest.raises(ValueError):
        connector(Router(), base_url="http://acme.egnyte.com")
    with pytest.raises(ConnectorError):
        EgnyteConnector(domain="evil.com/x", client_id="c")
    assert EgnyteConnector(domain="Acme.egnyte.com", client_id="c").domain == "acme"


def test_encode_path_and_checksums() -> None:
    assert encode_path("/Shared/example?path/$file.txt") == "/Shared/example%3Fpath/%24file.txt"
    assert encode_path("/") == "/"
    assert classify_checksum(SHA_A.upper()) == (SHA_A, HASH_ALGORITHM)
    composite = "2-3-10485761-" + "b" * 128
    assert classify_checksum(composite) == (composite, CHUNKED_HASH_ALGORITHM)
    assert classify_checksum("nope") == (None, None)
    # Worked example from Egnyte's chunked-upload documentation.
    digests = [
        "886a81ec5f9e4f66aaa77d95ccb58dc6ca4000bfb12d13351adf8cd6fb09933e0e16d057983eb8a81fffc71d71f6fc5c1649d08b20b0dc30d64ea449850b4f41",
        "8ae7b487d9ad803e0ad85dee9320a1c3203f021e2fffe07573588e2869f097589eaa97923d75ada6f84a5eaeb7ad63f7f0a0ddc1e78053f570b8a6363abcd9f3",
        "eef77c3e9fef9277e0a3bbc8a4faaf2727481296b3d6e0143c5c661d2cd1441eeccc54d4bc086c29ea3ee918a79dcba122bd077fe3232f30f54afc7ed452cc8d",
    ]
    assert composite_checksum(digests, 10485761) == (
        "2-3-10485761-41e3a616682407fd721ef2843ac5f3966c73ae2ef0bc00fc3d8c27d69327fc3d"
        "326ce64b13163cbc7664be3e1bc1a9f8bf4c1d257fdfdab20919edbc6813f30f"
    )


# ----- error mapping ----------------------------------------------------------------------


def _err(status: int, body: str = "", **headers: str) -> ConnectorError:
    request = httpx.Request("GET", "https://acme.egnyte.com/pubapi/v1/fs/Shared")
    return error_for_response(
        httpx.Response(status, text=body, headers=headers, request=request), T0
    )


def test_error_mapping() -> None:
    assert isinstance(_err(401), AuthExpiredError)
    limited = _err(429, **{"Retry-After": "7"})
    assert isinstance(limited, RateLimitedError)
    assert limited.retry_after == 7.0
    qps = _err(403, "<h1>Developer Over Qps</h1>")
    assert isinstance(qps, RateLimitedError)
    assert qps.retry_after == 1.0
    quota = _err(403, "", **{"X-Mashery-Error-Code": "ERR_403_DEVELOPER_OVER_RATE"})
    assert isinstance(quota, RateLimitedError)
    assert quota.retry_after == (datetime(2024, 1, 3, tzinfo=UTC) - T0).total_seconds()
    assert isinstance(_err(403, "", **{"Retry-After": "3"}), RateLimitedError)
    assert isinstance(_err(409, "", **{"Retry-After": "60"}), RateLimitedError)
    forbidden = _err(403, '{"errorMessage": "Access denied"}')
    assert not isinstance(forbidden, RateLimitedError)
    assert forbidden.code == "FORBIDDEN"
    assert _err(409).code == "CONFLICT"
    assert isinstance(_err(503), TransientConnectorError)
    assert isinstance(_err(404), ItemNotFoundError)
    assert _err(507).code == "QUOTA_EXCEEDED"


def test_requests_carry_bearer_and_act_as_and_network_errors_are_transient() -> None:
    router = Router()
    router.on("GET", f"{FS}/ids/folder/f1", ok(folder_raw("f1", "/Shared/A")))
    eg = connector(router, act_as="admin")
    assert run(lambda: eg._folder_path("f1")) == "/Shared/A"
    request = router.requests[0]
    assert request.headers["Authorization"] == "Bearer access-1"
    assert request.headers["X-Egnyte-Act-As"] == "admin"
    assert request.url.host == "acme.egnyte.com"

    def boom(_request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    broken = EgnyteConnector(
        domain="acme", client_id="c", tokens=TokenSet("a"), transport=httpx.MockTransport(boom)
    )
    with pytest.raises(TransientConnectorError):
        run(lambda: broken._folder_path("f1"))
    with pytest.raises(AuthExpiredError):
        run(lambda: connector(router, tokens=None)._folder_path("f2"))


# ----- OAuth ------------------------------------------------------------------------------


def _form(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


def test_authorization_url() -> None:
    url = urlsplit(connector(Router()).authorization_url("https://app/cb", "st"))
    query = parse_qs(url.query)
    assert url.netloc == "acme.egnyte.com"
    assert url.path == TOKEN_PATH
    assert query["response_type"] == ["code"]
    assert query["scope"] == ["Egnyte.filesystem Egnyte.permission Egnyte.user"]
    assert query["state"] == ["st"]


def test_authorization_code_password_and_refresh() -> None:
    router = Router()
    router.on(
        "POST",
        TOKEN_PATH,
        ok({"access_token": "a1", "refresh_token": "r1", "expires_in": 2592000}),
        ok({"access_token": "a2", "refresh_token": "r2", "expires_in": 2592000}),
        ok({"access_token": "a3", "expires_in": -1}),
    )
    eg = connector(router, tokens=None)
    ctx = AuthContext("t1", "c1", redirect_uri="https://app/cb", authorization_code="code-1")
    tokens = run(lambda: eg.authorize(ctx))
    assert tokens.access_token == "a1"  # noqa: S105
    assert tokens.expires_at == T0 + timedelta(days=30)
    form = _form(router.requests[0])
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == "code-1"
    assert form["client_secret"] == "secret"  # noqa: S105

    pw = AuthContext(
        "t1", "c1", params={"grant_type": "password", "username": "u", "password": "p"}
    )
    tokens = run(lambda: eg.authorize(pw))
    assert tokens.refresh_token == "r2"  # noqa: S105
    form = _form(router.requests[1])
    assert form["grant_type"] == "password"
    assert form["username"] == "u"

    refreshed = run(lambda: eg.refresh(tokens))
    assert refreshed.access_token == "a3"  # noqa: S105
    assert refreshed.refresh_token == "r2"  # noqa: S105 - kept when none is returned
    assert refreshed.expires_at is None
    assert _form(router.requests[2])["refresh_token"] == "r2"  # noqa: S105
    assert eg.tokens is refreshed


def test_refresh_failures() -> None:
    router = Router()
    router.on("POST", TOKEN_PATH, ok({"message": "Invalid Refresh Token"}, 400))
    eg = connector(router)
    with pytest.raises(AuthRefreshError):
        run(lambda: eg.refresh(TokenSet("a", "bad")))
    with pytest.raises(AuthRefreshError):
        run(lambda: eg.refresh(TokenSet("a")))
    with pytest.raises(ConnectorError) as info:
        run(lambda: eg.authorize(AuthContext("t", "c")))
    assert info.value.code == "INVALID_REQUEST"
    throttled = Router()
    throttled.on("POST", TOKEN_PATH, httpx.Response(409, headers={"Retry-After": "30"}))
    with pytest.raises(RateLimitedError):
        run(lambda: connector(throttled).refresh(TokenSet("a", "r")))


# ----- enumerate and read -----------------------------------------------------------------


def test_enumerate_pages_and_nests() -> None:
    router = Router()
    first_page = {
        "path": "/Shared",
        "total_count": 3,
        "folders": [folder_raw("fA", "/Shared/A")],
        "files": [file_raw("g1", "/Shared/top.txt")],
    }
    second_page = {"path": "/Shared", "total_count": 3, "files": [file_raw("g2", "/Shared/z.txt")]}

    def shared(request: httpx.Request) -> httpx.Response:
        offset = parse_qs(request.url.query.decode())["offset"][0]
        return ok(first_page if offset == "0" else second_page)

    router.on("GET", f"{FS}/Shared", shared)
    router.on(
        "GET",
        f"{FS}/Shared/A",
        ok({"total_count": 1, "files": [file_raw("g3", "/Shared/A/in a.txt", num_versions=3)]}),
    )
    eg = connector(router, page_size=2)
    items = run(lambda: collect(eg.enumerate(Scope())))
    assert [(i.path, i.parent_id) for i in items] == [
        ("/A", None),
        ("/top.txt", None),
        ("/z.txt", None),
        ("/A/in a.txt", "fA"),
    ]
    folder, top = items[0], items[1]
    assert folder.type is ItemType.FOLDER
    assert folder.modified_at == datetime.fromtimestamp(1554182069, UTC)
    assert top.hash == SHA_A
    assert top.hash_algorithm == HASH_ALGORITHM
    assert top.modified_at == datetime(2019, 4, 2, 5, 12, 44, tzinfo=UTC)
    assert top.owner == "jsmith"
    assert top.extra["egnyte_path"] == "/Shared/top.txt"
    assert items[3].version_count == 3
    pages = router.find("GET", f"{FS}/Shared")
    assert [parse_qs(r.url.query.decode())["offset"] for r in pages] == [["0"], ["2"]]
    assert parse_qs(pages[0].url.query.decode())["count"] == ["2"]
    assert parse_qs(pages[0].url.query.decode())["list_content"] == ["true"]

    later = Scope(modified_since=datetime(2020, 1, 1, tzinfo=UTC))
    assert [i.type for i in run(lambda: collect(eg.enumerate(later)))] == [ItemType.FOLDER]


def test_enumerate_root_ids_and_read() -> None:
    router = Router()
    router.on("GET", f"{FS}/ids/folder/fA", ok(folder_raw("fA", "/Shared/A")))
    router.on("GET", f"{FS}/Shared/A", ok({"files": [file_raw("g3", "/Shared/A/b.txt")]}))
    router.on("GET", f"{CONTENT}/ids/file/g3", httpx.Response(200, content=b"hello world"))
    eg = connector(router)
    items = run(lambda: collect(eg.enumerate(Scope(root_ids=("fA",)))))
    assert [(i.source_id, i.path, i.parent_id) for i in items] == [
        ("fA", "/A", None),
        ("g3", "/A/b.txt", "fA"),
    ]
    chunks = run(lambda: collect(eg.read(items[1], 4)))
    assert b"".join(chunks) == b"hello world"
    assert max(len(c) for c in chunks) <= 4


# ----- write ------------------------------------------------------------------------------


def _upload_ok(group_id: str) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        digest = hashlib.sha512(request.content).hexdigest()
        body = {"checksum": digest, "group_id": group_id, "entry_id": f"e-{group_id}"}
        return ok(body, **{"X-Sha512-Checksum": digest})

    return handler


def test_simple_upload_creates_with_checksum_and_last_modified() -> None:
    router = Router()
    router.on("GET", f"{FS}/ids/folder/fA", ok(folder_raw("fA", "/Shared/A")))
    router.on("POST", f"{CONTENT}/Shared/A/new.txt", _upload_ok("gN"))
    eg = connector(router)
    result = run(
        lambda: eg.write(
            DestRef("fA", "/A"), file_meta("new.txt", 3), stream(b"ab", b"c"), WriteOptions()
        )
    )
    assert result.action == "created"
    assert result.ref == DestRef("gN", "/A/new.txt")
    assert result.size == 3
    assert result.hash == hashlib.sha512(b"abc").hexdigest()
    assert result.hash_algorithm == HASH_ALGORITHM
    upload = router.find("POST", f"{CONTENT}/Shared/A/new.txt")[0]
    assert upload.content == b"abc"
    assert upload.headers["X-Sha512-Checksum"] == hashlib.sha512(b"abc").hexdigest()
    assert upload.headers["Last-Modified"] == "Mon, 01 Jan 2024 03:04:05 GMT"


def test_upload_reads_back_ids_and_detects_checksum_mismatch() -> None:
    router = Router()
    router.on("GET", f"{FS}/Shared/x.txt", ok({}, 404), ok(file_raw("gX", "/Shared/x.txt")))
    router.on("POST", f"{CONTENT}/Shared/x.txt", httpx.Response(200))
    eg = connector(router)
    opts = WriteOptions(preserve_timestamps=False)
    result = run(lambda: eg.write(DestRef("root", "/"), file_meta("x.txt", 1), stream(b"x"), opts))
    assert result.ref.dest_id == "gX"
    assert "Last-Modified" not in router.find("POST", f"{CONTENT}/Shared/x.txt")[0].headers

    bad = Router()
    bad.on("POST", f"{CONTENT}/Shared/y.txt", ok({"group_id": "g"}, **{"X-Sha512-Checksum": SHA_A}))
    with pytest.raises(ConnectorError) as info:
        run(
            lambda: connector(bad).write(
                DestRef("root", "/"), file_meta("y.txt", 1), stream(b"y"), opts
            )
        )
    assert info.value.code == "CHECKSUM_MISMATCH"


def test_conflict_policies() -> None:
    router = Router()
    existing = file_raw("gOld", "/Shared/a.txt", entry_id="e-old")
    router.on("GET", f"{FS}/Shared/a.txt", ok(existing))
    router.on("GET", f"{FS}/Shared/a (1).txt", ok(file_raw("g1", "/Shared/a (1).txt")))
    router.on("POST", f"{CONTENT}/Shared/a.txt", _upload_ok("gOld"))
    router.on("POST", f"{CONTENT}/Shared/a (2).txt", _upload_ok("g2"))
    eg = connector(router)
    root = DestRef("root", "/")

    def write(policy: str) -> Any:
        opts = WriteOptions(conflict=policy)  # type: ignore[arg-type]
        return run(lambda: eg.write(root, file_meta("a.txt", 1), stream(b"z"), opts))

    skipped = write("skip")
    assert skipped.action == "skipped"
    assert skipped.ref == DestRef("gOld", "/a.txt")
    assert not router.find("POST", f"{CONTENT}/Shared/a.txt")

    over = write("overwrite")
    assert over.action == "overwritten"
    assert over.prior_version_id == "e-old"

    both = write("keep_both")
    assert both.action == "created"
    assert both.ref == DestRef("g2", "/a (2).txt")


def test_write_folder_create_merge_and_type_conflict() -> None:
    router = Router()
    router.on("GET", f"{FS}/Shared/Docs", ok({}, 404))
    router.on("POST", f"{FS}/Shared/Docs", ok({"path": "/Shared/Docs", "folder_id": "fD"}, 201))
    router.on("GET", f"{FS}/Shared/Old", ok(folder_raw("fO", "/Shared/Old")))
    router.on("GET", f"{FS}/Shared/f.txt", ok(file_raw("gF", "/Shared/f.txt")))
    eg = connector(router)
    root = DestRef("root", "/")
    folder = ItemMeta("s", "Docs", "/Docs", ItemType.FOLDER)
    created = run(lambda: eg.write(root, folder, stream(), WriteOptions()))
    assert created.action == "created"
    assert created.ref == DestRef("fD", "/Docs")
    assert json.loads(router.find("POST", f"{FS}/Shared/Docs")[0].content) == {
        "action": "add_folder"
    }
    assert run(lambda: eg._folder_path("fD")) == "/Shared/Docs"

    old = ItemMeta("s", "Old", "/Old", ItemType.FOLDER)
    merged = run(lambda: eg.write(root, old, stream(), WriteOptions()))
    assert merged.action == "skipped"
    assert merged.ref.dest_id == "fO"

    as_folder = ItemMeta("s", "f.txt", "/f.txt", ItemType.FOLDER)
    with pytest.raises(ConnectorError) as info:
        run(lambda: eg.write(root, as_folder, stream(), WriteOptions()))
    assert info.value.code == "CONFLICT"


def test_invalid_names_are_rejected() -> None:
    eg = connector(Router())
    for name in ("a:b", "trail.", " lead", "desktop.ini", "~$doc.docx", "x.tmp", "a" * 246):
        with pytest.raises(ConnectorError) as info:
            run(
                lambda n=name: eg.write(  # type: ignore[misc]
                    DestRef("root", "/"), file_meta(n, 1), stream(b"x"), WriteOptions()
                )
            )
        assert info.value.code == "INVALID_NAME"


def test_chunked_upload() -> None:
    router = Router()
    data = b"x" * MIN_CHUNK + b"y" * 5
    digests = [
        hashlib.sha512(data[:MIN_CHUNK]).hexdigest(),
        hashlib.sha512(data[MIN_CHUNK:]).hexdigest(),
    ]
    path = "/pubapi/v1/fs-content-chunked/Shared/big.bin"

    def chunk(request: httpx.Request) -> httpx.Response:
        num = request.headers["X-Egnyte-Chunk-Num"]
        headers = {"X-Egnyte-Upload-Id": "up-1", "X-Egnyte-Chunk-Num": num}
        if request.headers.get("X-Egnyte-Last-Chunk") == "true":
            body = {"checksum": composite_checksum(digests, MIN_CHUNK), "group_id": "gB"}
            return ok(body, **headers)
        return httpx.Response(200, headers=headers)

    router.on("GET", f"{FS}/Shared/big.bin", ok({}, 404))
    router.on("POST", path, chunk)
    eg = connector(router, chunk_size=MIN_CHUNK)
    pieces = [data[i : i + 3 * 1024 * 1024] for i in range(0, len(data), 3 * 1024 * 1024)]
    result = run(
        lambda: eg.write(
            DestRef("root", "/"), file_meta("big.bin", len(data)), stream(*pieces), WriteOptions()
        )
    )
    assert result.ref.dest_id == "gB"
    assert result.size == len(data)
    assert result.hash == hashlib.sha512(data).hexdigest()
    first, last = router.find("POST", path)
    assert first.headers["X-Egnyte-Chunk-Num"] == "1"
    assert first.headers["X-Egnyte-Chunk-Sha512-Checksum"] == digests[0]
    assert "X-Egnyte-Upload-Id" not in first.headers
    assert "X-Egnyte-Last-Chunk" not in first.headers
    assert len(first.content) == MIN_CHUNK
    assert last.headers["X-Egnyte-Chunk-Num"] == "2"
    assert last.headers["X-Egnyte-Upload-Id"] == "up-1"
    assert last.headers["X-Egnyte-Last-Chunk"] == "true"
    assert last.content == b"y" * 5


# ----- permissions ------------------------------------------------------------------------


def test_read_permissions_resolves_emails() -> None:
    router = Router()
    router.on(
        "GET",
        "/pubapi/v2/perms/Shared/A",
        ok(
            {
                "userPerms": {"jsmith": "Full", "gone": "None", "ext": "Viewer"},
                "groupPerms": {"Marketing Team": "Editor"},
                "inheritsPermissions": False,
            }
        ),
    )

    def users(request: httpx.Request) -> httpx.Response:
        flt = parse_qs(request.url.query.decode())["filter"][0]
        if flt == 'userName eq "jsmith"':
            return ok({"resources": [{"userName": "jsmith", "email": "j@acme.com"}]})
        if flt == 'userName eq "ext"':
            return ok({"resources": [{"userName": "ext", "email": "e@other.org"}]})
        return ok({"resources": []})

    router.on("GET", "/pubapi/v2/users", users)
    eg = connector(router, org_domains=["acme.com"])
    item = ItemMeta("fA", "A", "/A", ItemType.FOLDER, extra={"egnyte_path": "/Shared/A"})
    perms = run(lambda: eg.read_permissions(item))
    assert perms == [
        Permission("j@acme.com", "Full", "user"),
        Permission("e@other.org", "Viewer", "user", external=True),
        Permission("Marketing Team", "Editor", "group"),
    ]
    assert run(lambda: eg.read_permissions(file_meta("f", 1))) == []


def test_write_permissions_batches_and_isolates_failures() -> None:
    router = Router()
    router.on("GET", f"{FS}/ids/folder/fA", ok(folder_raw("fA", "/Shared/A")))
    router.on(
        "GET",
        "/pubapi/v2/users",
        ok({"resources": [{"userName": "jsmith", "email": "j@acme.com"}]}),
    )

    def perms(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        if "Nobody" in body.get("groupPerms", {}):
            return ok({"errorMessage": "Group does not exist"}, 400)
        return httpx.Response(200)

    router.on("POST", "/pubapi/v2/perms/Shared/A", perms)
    eg = connector(router)
    results = run(
        lambda: eg.write_permissions(
            DestRef("fA", "/A"),
            [
                Permission("j@acme.com", "editor", "user"),
                Permission("Nobody", "Viewer", "group"),
                Permission("anyone", "Viewer", "anyone"),
                Permission("x@acme.com", "Commenter", "user"),
            ],
            notify=True,
        )
    )
    assert [(r.outcome, r.role, r.applied_id, r.notification_sent) for r in results] == [
        ("applied", "Editor", "user:jsmith", False),
        ("failed", "Viewer", None, False),
        ("failed", "Viewer", None, False),
        ("failed", "Commenter", None, False),
    ]
    posts = router.find("POST", "/pubapi/v2/perms/Shared/A")
    assert json.loads(posts[0].content) == {
        "userPerms": {"jsmith": "Editor"},
        "groupPerms": {"Nobody": "Viewer"},
    }
    assert len(posts) == 3  # batch, then one call per entry


def test_write_permissions_on_a_file_fail() -> None:
    router = Router()
    router.on("GET", f"{FS}/ids/file/gF", ok(file_raw("gF", "/Shared/f.txt")))
    eg = connector(router)
    results = run(
        lambda: eg.write_permissions(
            DestRef("gF", "/f.txt"), [Permission("Team", "Viewer", "group")], notify=False
        )
    )
    assert [r.outcome for r in results] == ["failed"]


# ----- delete and versions ----------------------------------------------------------------


def test_delete_file_folder_and_root() -> None:
    router = Router()
    router.on("DELETE", f"{FS}/ids/file/gF", ok({"parent_folder_path": "/Shared"}))
    router.on("GET", f"{FS}/ids/folder/fA", ok(folder_raw("fA", "/Shared/A")))
    router.on("DELETE", f"{FS}/ids/folder/fA", ok({}))
    router.on("GET", f"{FS}/ids/folder/fS", ok(folder_raw("fS", "/Shared")))
    eg = connector(router)
    run(lambda: eg.delete(DestRef("gF", "/f.txt")))
    run(lambda: eg.delete(DestRef("fA", "/A")))
    assert router.find("DELETE", f"{FS}/ids/folder/fA")
    for ref in (DestRef("root", "/"), DestRef("fS", "/")):
        with pytest.raises(ConnectorError) as info:
            run(lambda r=ref: eg.delete(r))  # type: ignore[misc]
        assert info.value.code == "INVALID_REQUEST"
    with pytest.raises(ItemNotFoundError):
        run(lambda: eg.delete(DestRef("missing", "/m")))


def test_versions_list_read_and_restore() -> None:
    router = Router()
    raw = file_raw(
        "gV",
        "/Shared/v.txt",
        entry_id="e3",
        versions=[
            {
                "entry_id": "e2",
                "size": 2,
                "checksum": SHA_A,
                "uploaded": 2000,
                "last_modified": "Tue, 02 Apr 2019 04:50:14 GMT",
            },
            {
                "entry_id": "e1",
                "size": 1,
                "uploaded": 1000,
                "last_modified": "Fri, 29 Mar 2019 16:31:53 GMT",
            },
        ],
    )
    router.on("GET", f"{FS}/ids/file/gV", ok(raw))
    router.on("GET", f"{CONTENT}/ids/file/gV", httpx.Response(200, content=b"old"))
    router.on("POST", f"{CONTENT}/Shared/v.txt", _upload_ok("gV"))
    eg = connector(router)
    item = ItemMeta("gV", "v.txt", "/v.txt", ItemType.FILE)
    versions = run(lambda: eg.list_versions(item))
    assert [(v.version_id, v.size, v.hash_algorithm) for v in versions] == [
        ("e1", 1, None),
        ("e2", 2, HASH_ALGORITHM),
    ]
    assert run(lambda: collect(eg.read_version(item, "e1", 10))) == [b"old"]
    download = router.find("GET", f"{CONTENT}/ids/file/gV")[0]
    assert parse_qs(download.url.query.decode())["entry_id"] == ["e1"]

    run(lambda: eg.restore_version(DestRef("gV", "/v.txt"), "e1"))
    assert router.find("POST", f"{CONTENT}/Shared/v.txt")[0].content == b"old"


# ----- events -----------------------------------------------------------------------------


def test_changes_from_cursor() -> None:
    router = Router()
    events = [
        {
            "id": 11,
            "type": "file_system",
            "action": "create",
            "data": {"target_path": "/Shared/n.txt", "target_group_id": "gN", "is_folder": False},
        },
        {
            "id": 12,
            "type": "file_system",
            "action": "delete",
            "data": {"target_path": "/Shared/d.txt", "target_group_id": "gD", "is_folder": False},
        },
        {
            "id": 13,
            "type": "file_system",
            "action": "move",
            "data": {
                "source_path": "/Shared/m.txt",
                "source_group_id": "gM",
                "target_path": "/Private/u/m.txt",
                "target_group_id": "gM",
            },
        },
        {
            "id": 14,
            "type": "file_system",
            "action": "create",
            "data": {"target_path": "/Private/u/p.txt"},
        },
    ]
    router.on("GET", "/pubapi/v1/events", ok({"latest_id": 14, "events": events}))
    router.on("GET", f"{FS}/Shared/n.txt", ok(file_raw("gN", "/Shared/n.txt", num_versions=2)))
    eg = connector(router)
    changes = run(lambda: collect(eg.changes("10")))
    assert [(c.kind, c.source_id, c.cursor) for c in changes] == [
        ("modified", "gN", "11"),
        ("deleted", "gD", "12"),
        ("deleted", "gM", "13"),
    ]
    assert changes[0].item is not None and changes[0].item.path == "/n.txt"
    query = parse_qs(router.find("GET", "/pubapi/v1/events")[0].url.query.decode())
    assert query["id"] == ["10"]
    assert query["folder"] == ["/Shared"]
    assert query["type"] == ["file_system"]


def test_changes_initial_walk_then_events_and_bad_cursors() -> None:
    router = Router()
    router.on("GET", "/pubapi/v1/events/cursor", ok({"latest_event_id": 50, "oldest_event_id": 1}))
    router.on("GET", f"{FS}/Shared", ok({"files": [file_raw("g1", "/Shared/a.txt")]}))
    router.on("GET", "/pubapi/v1/events", httpx.Response(204))
    eg = connector(router)
    changes = run(lambda: collect(eg.changes(None)))
    assert [(c.kind, c.source_id, c.cursor) for c in changes] == [("created", "g1", "50")]
    assert parse_qs(router.find("GET", "/pubapi/v1/events")[0].url.query.decode())["id"] == ["50"]

    with pytest.raises(ConnectorError) as info:
        run(lambda: collect(eg.changes("abc")))
    assert info.value.code == "INVALID_CURSOR"
    expired = Router()
    expired.on("GET", "/pubapi/v1/events", ok({"errorMessage": "out of range"}, 404))
    with pytest.raises(ConnectorError) as info:
        run(lambda: collect(connector(expired).changes("1")))
    assert info.value.code == "INVALID_CURSOR"
