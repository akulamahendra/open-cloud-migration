"""Unit tests for the Dropbox connector against httpx.MockTransport (Req 3.1).

No network: a small in-test router plays the Dropbox API v2 RPC, content and token hosts.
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
from ocm.connectors.dropbox import (
    DROPBOX_LIMITS,
    HASH_ALGORITHM,
    HASH_BLOCK_SIZE,
    SIMPLE_UPLOAD_LIMIT,
    UPLOAD_CHUNK_UNIT,
    DropboxConnector,
    DropboxContentHasher,
    api_arg,
    combine_block_hashes,
    content_hash,
)

T0 = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
MIB = 1024 * 1024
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
    """Routes (host, path) to queued responses and records every request."""

    def __init__(self) -> None:
        self.routes: dict[str, list[Handler]] = {}
        self.requests: list[httpx.Request] = []

    def on(self, path: str, *handlers: Handler | httpx.Response) -> None:
        queue = self.routes.setdefault(path, [])
        for h in handlers:
            queue.append(_constant(h) if isinstance(h, httpx.Response) else h)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        queue = self.routes.get(request.url.path)
        if not queue:
            return not_found()
        handler = queue[0] if len(queue) == 1 else queue.pop(0)
        return handler(request)

    def find(self, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.path == path]


def ok(body: Any, status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers)


def not_found() -> httpx.Response:
    return ok({"error_summary": "path/not_found/..", "error": {".tag": "path"}}, 409)


def body_of(request: httpx.Request) -> Any:
    return json.loads(request.content)


def arg_of(request: httpx.Request) -> Any:
    return json.loads(request.headers["Dropbox-API-Arg"])


def connector(router: Router, **kwargs: Any) -> DropboxConnector:
    kwargs.setdefault("tokens", TokenSet("access-1", "refresh-1"))
    kwargs.setdefault("client_id", "app-key")
    return DropboxConnector(transport=httpx.MockTransport(router), clock=lambda: T0, **kwargs)


def file_entry(item_id: str, path: str, size: int = 3, **extra: Any) -> dict[str, Any]:
    return {
        ".tag": "file",
        "id": item_id,
        "name": path.rsplit("/", 1)[1],
        "path_display": path,
        "path_lower": path.lower(),
        "size": size,
        "rev": "a1c10ce0dd78",
        "content_hash": f"hash-{item_id}",
        "client_modified": "2023-06-01T10:00:00Z",
        "server_modified": "2023-06-02T10:00:00Z",
        **extra,
    }


def folder_entry(item_id: str, path: str, **extra: Any) -> dict[str, Any]:
    return {
        ".tag": "folder",
        "id": item_id,
        "name": path.rsplit("/", 1)[1],
        "path_display": path,
        "path_lower": path.lower(),
        **extra,
    }


def reference_hash(data: bytes) -> str:
    """Dropbox content_hash written independently of the connector."""
    blocks = [data[i : i + HASH_BLOCK_SIZE] for i in range(0, len(data), HASH_BLOCK_SIZE)]
    return hashlib.sha256(b"".join(hashlib.sha256(b).digest() for b in blocks)).hexdigest()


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
        modified_at=T0 - timedelta(days=1, microseconds=-500),
    )


def stored_file(path: str, data: bytes, item_id: str = "id:new") -> dict[str, Any]:
    return file_entry(item_id, path, len(data), content_hash=reference_hash(data))


# ----- content hash ---------------------------------------------------------------------


def test_content_hash_documented_example() -> None:
    # docs.dropboxapi.com technical-reference/content-hash: milky-way-nasa.jpg, 9,711,423
    # bytes in three blocks. (The connector was also checked against the image itself.)
    blocks = [
        "2a846fa617c3361fc117e1c5c1e1838c336b6a5cef982c1a2d9bdf68f2f1992a",
        "c68469027410ea393eba6551b9fa1e26db775f00eae70a0c3c129a0011a39cf9",
        "7376192de020925ce6c5ef5a8a0405e931b0a9a8c75517aacd9ca24a8a56818b",
    ]
    assert (
        combine_block_hashes(bytes.fromhex(b) for b in blocks)
        == "485291fa0ee50c016982abbfa943957bcd231aae0492ccbaa22c58e3997b35e0"
    )
    with pytest.raises(ValueError):
        combine_block_hashes([b"short"])


def test_content_hash_empty_and_block_boundaries() -> None:
    assert content_hash(b"") == hashlib.sha256(b"").hexdigest()  # no blocks
    one = b"x" * HASH_BLOCK_SIZE
    assert content_hash(one) == combine_block_hashes([hashlib.sha256(one).digest()])
    for size in (1, HASH_BLOCK_SIZE - 1, HASH_BLOCK_SIZE, HASH_BLOCK_SIZE + 1, 2 * HASH_BLOCK_SIZE):
        data = bytes(range(256)) * (size // 256) + b"z" * (size % 256)
        assert content_hash(data) == reference_hash(data)


def test_content_hasher_is_independent_of_chunking() -> None:
    data = bytes(i % 251 for i in range(2 * HASH_BLOCK_SIZE + 12345))
    for step in (1000003, HASH_BLOCK_SIZE, 7 * MIB):
        hasher = DropboxContentHasher()
        for i in range(0, len(data), step):
            hasher.update(data[i : i + step])
        assert hasher.size == len(data)
        assert hasher.hexdigest() == reference_hash(data)


# ----- limits, TLS, config ----------------------------------------------------------------


def test_limits_and_capabilities() -> None:
    dbx = connector(Router())
    limits = dbx.limits()
    assert limits is DROPBOX_LIMITS
    assert limits.max_path_length == 259
    assert limits.max_name_length == 255
    assert {"/", "\\"} <= limits.invalid_chars
    assert "DESKTOP.INI" in limits.reserved_names
    assert limits.simple_upload_limit == SIMPLE_UPLOAD_LIMIT == 150 * MIB
    for cap in (
        Capability.HASH,
        Capability.VERSIONS,
        Capability.TIMESTAMPS,
        Capability.CHANGE_FEED,
        Capability.PERMISSIONS,
        Capability.RESUMABLE_UPLOAD,
    ):
        assert dbx.supports(cap)
    assert not dbx.supports(Capability.EXPORT)


def test_tls_minimum_is_1_2() -> None:
    dbx = connector(Router())
    assert dbx.tls_context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert dbx.tls_context.verify_mode == ssl.CERT_REQUIRED


def test_rejects_bad_configuration() -> None:
    with pytest.raises(ValueError):
        connector(Router(), upload_chunk_size=UPLOAD_CHUNK_UNIT + 1)
    with pytest.raises(ValueError):
        connector(Router(), upload_chunk_size=152 * MIB)
    with pytest.raises(ValueError):
        connector(Router(), select_user="dbmid:a", select_admin="dbmid:b")
    with pytest.raises(ValueError):
        connector(Router(), namespace_id="12/../3")
    with pytest.raises(ValueError):
        connector(Router(), api_url="http://api.dropboxapi.com/2")


def test_api_arg_escapes_non_ascii() -> None:
    value = api_arg({"path": "/caf\u00e9/\x7f.txt"})
    assert value.isascii()
    assert "\\u00e9" in value and "\\u007f" in value
    assert json.loads(value) == {"path": "/caf\u00e9/\x7f.txt"}


# ----- OAuth ------------------------------------------------------------------------------


def test_authorization_url_requests_offline_access_with_pkce() -> None:
    dbx = connector(Router())
    url = dbx.authorization_url("st", redirect_uri="https://ocm.local/cb", code_challenge="ch")
    parts = urlsplit(url)
    assert (
        f"{parts.scheme}://{parts.netloc}{parts.path}" == "https://www.dropbox.com/oauth2/authorize"
    )
    query = parse_qs(parts.query)
    assert query["token_access_type"] == ["offline"]
    assert query["code_challenge"] == ["ch"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["response_type"] == ["code"]
    assert "files.content.write" in query["scope"][0].split()


def test_authorize_exchanges_code_with_verifier() -> None:
    router = Router()
    router.on(
        TOKEN_PATH,
        ok(
            {
                "access_token": "at",
                "refresh_token": "rt",
                "expires_in": 14400,
                "scope": "files.content.read files.content.write",
                "account_id": "dbid:acc",
            }
        ),
    )
    dbx = connector(router, tokens=None)
    ctx = AuthContext(
        "t1", "c1", "https://ocm.local/cb", "the-code", params={"code_verifier": "ver"}
    )
    tokens = run(lambda: dbx.authorize(ctx))
    assert tokens.access_token == "at"  # noqa: S105 - test fixture
    assert tokens.refresh_token == "rt"  # noqa: S105 - test fixture
    assert tokens.expires_at == T0 + timedelta(seconds=14400)
    assert tokens.scopes == ("files.content.read", "files.content.write")
    assert dbx.account_id == "dbid:acc"
    form = parse_qs(router.find(TOKEN_PATH)[0].content.decode())
    assert form["grant_type"] == ["authorization_code"]
    assert form["code_verifier"] == ["ver"]
    assert form["client_id"] == ["app-key"]
    assert "client_secret" not in form  # public PKCE client


def test_authorize_without_verifier_or_secret_is_rejected() -> None:
    dbx = connector(Router(), tokens=None)
    with pytest.raises(ConnectorError) as exc:
        run(lambda: dbx.authorize(AuthContext("t", "c", authorization_code="code")))
    assert exc.value.code == "INVALID_REQUEST"


def test_refresh_keeps_refresh_token_and_reports_rejection() -> None:
    router = Router()
    router.on(
        TOKEN_PATH,
        ok({"access_token": "at-2", "expires_in": 14400}),
        ok({"error": "invalid_grant", "error_description": "revoked"}, 400),
    )
    dbx = connector(router, client_secret="sec")  # noqa: S106 - test fixture
    new = run(lambda: dbx.refresh(TokenSet("old", "rt-1")))
    assert (new.access_token, new.refresh_token) == ("at-2", "rt-1")
    assert dbx.tokens == new
    form = parse_qs(router.find(TOKEN_PATH)[0].content.decode())
    assert form["grant_type"] == ["refresh_token"]
    assert form["client_secret"] == ["sec"]
    with pytest.raises(AuthRefreshError):
        run(lambda: dbx.refresh(TokenSet("old", "rt-1")))
    with pytest.raises(AuthRefreshError):
        run(lambda: dbx.refresh(TokenSet("old")))


# ----- team spaces ------------------------------------------------------------------------


def test_team_space_sends_path_root_and_select_user() -> None:
    router = Router()
    router.on(
        "/2/users/get_current_account",
        ok({"root_info": {".tag": "team", "root_namespace_id": "3235641"}}),
    )
    router.on("/2/files/list_folder", ok({"entries": [], "cursor": "c", "has_more": False}))
    router.on("/2/files/download", httpx.Response(200, content=b"abc"))
    dbx = connector(router, team_space=True, select_user="dbmid:member")
    run(lambda: collect(dbx.enumerate(Scope())))
    item = ItemMeta("id:f", "a", "/a", ItemType.FILE)
    assert run(lambda: collect(dbx.read(item, 10))) == [b"abc"]

    account = router.find("/2/users/get_current_account")
    assert len(account) == 1  # discovered once
    assert "Dropbox-API-Path-Root" not in account[0].headers
    assert account[0].headers["Dropbox-API-Select-User"] == "dbmid:member"
    for path in ("/2/files/list_folder", "/2/files/download"):
        request = router.find(path)[0]
        assert json.loads(request.headers["Dropbox-API-Path-Root"]) == {
            ".tag": "root",
            "root": "3235641",
        }
        assert request.headers["Dropbox-API-Select-User"] == "dbmid:member"
        assert request.headers["Authorization"] == "Bearer access-1"
    assert router.find("/2/files/download")[0].url.host == "content.dropboxapi.com"
    assert router.find("/2/files/list_folder")[0].url.host == "api.dropboxapi.com"


def test_namespace_and_admin_headers() -> None:
    router = Router()
    router.on("/2/files/delete_v2", ok({"metadata": {}}))
    dbx = connector(router, namespace_id="777", select_admin="dbmid:admin")
    run(lambda: dbx.delete(DestRef("id:x", "/x")))
    request = router.requests[0]
    assert json.loads(request.headers["Dropbox-API-Path-Root"]) == {
        ".tag": "namespace_id",
        "namespace_id": "777",
    }
    assert request.headers["Dropbox-API-Select-Admin"] == "dbmid:admin"
    assert "Dropbox-API-Select-User" not in request.headers


def test_individual_account_sends_no_team_headers() -> None:
    router = Router()
    router.on("/2/files/delete_v2", ok({"metadata": {}}))
    run(lambda: connector(router).delete(DestRef("id:x", "/x")))
    headers = router.requests[0].headers
    assert "Dropbox-API-Path-Root" not in headers
    assert "Dropbox-API-Select-User" not in headers


# ----- enumerate and read -----------------------------------------------------------------


def test_enumerate_pages_and_walks_parents_first() -> None:
    router = Router()

    def list_folder(request: httpx.Request) -> httpx.Response:
        body = body_of(request)
        assert body["recursive"] is False
        if body["path"] == "":
            return ok(
                {"entries": [folder_entry("id:D", "/Docs")], "cursor": "p1", "has_more": True}
            )
        assert body["path"] == "id:D"
        return ok(
            {
                "entries": [
                    file_entry("id:b", "/Docs/b.txt", 7),
                    {".tag": "deleted", "name": "gone", "path_lower": "/docs/gone"},
                ],
                "cursor": "q",
                "has_more": False,
            }
        )

    router.on("/2/files/list_folder", list_folder)
    router.on(
        "/2/files/list_folder/continue",
        ok({"entries": [file_entry("id:a", "/a.txt")], "cursor": "p2", "has_more": False}),
    )
    metas = run(lambda: collect(connector(router).enumerate(Scope())))
    assert [m.path for m in metas] == ["/Docs", "/a.txt", "/Docs/b.txt"]
    assert body_of(router.find("/2/files/list_folder/continue")[0]) == {"cursor": "p1"}
    docs, a, b = metas
    assert docs.type is ItemType.FOLDER and docs.parent_id is None and docs.size == 0
    assert a.parent_id is None
    assert b.parent_id == "id:D"
    assert (b.size, b.hash, b.hash_algorithm) == (7, "hash-id:b", HASH_ALGORITHM)
    assert b.modified_at == datetime(2023, 6, 1, 10, tzinfo=UTC)  # client_modified
    assert b.extra["rev"] == "a1c10ce0dd78"


def test_enumerate_root_ids_and_modified_since() -> None:
    router = Router()
    router.on(
        "/2/files/get_metadata",
        ok(folder_entry("id:D", "/Docs", sharing_info={"shared_folder_id": "84528192421"})),
    )
    old = file_entry("id:old", "/Docs/old.txt", client_modified="2020-01-01T00:00:00Z")
    new = file_entry("id:new", "/Docs/new.txt", client_modified="2024-01-01T00:00:00Z")
    router.on("/2/files/list_folder", ok({"entries": [old, new], "cursor": "c", "has_more": False}))
    scope = Scope(root_ids=("id:D",), modified_since=datetime(2023, 1, 1, tzinfo=UTC))
    metas = run(lambda: collect(connector(router).enumerate(scope)))
    assert [m.path for m in metas] == ["/Docs", "/Docs/new.txt"]
    assert metas[0].extra["shared_folder_id"] == "84528192421"


def test_read_downloads_with_api_arg_in_chunks() -> None:
    router = Router()
    router.on("/2/files/download", httpx.Response(200, content=b"0123456789"))
    item = ItemMeta("id:f", "a", "/a", ItemType.FILE)
    chunks = run(lambda: collect(connector(router).read(item, 4)))
    assert chunks == [b"0123", b"4567", b"89"]
    request = router.find("/2/files/download")[0]
    assert request.method == "POST"
    assert arg_of(request) == {"path": "id:f"}
    assert request.content == b""


# ----- write ------------------------------------------------------------------------------


def upload_handler(item_id: str = "id:new") -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        return ok(stored_file(arg_of(request)["path"], request.content, item_id))

    return handler


def test_simple_upload_sets_mode_and_client_modified() -> None:
    router = Router()
    router.on("/2/files/upload", upload_handler())
    dbx = connector(router)
    result = run(
        lambda: dbx.write(
            DestRef("", "/"), file_meta("a.txt", 5), stream(b"he", b"llo"), WriteOptions()
        )
    )
    request = router.find("/2/files/upload")[0]
    assert request.content == b"hello"
    assert request.headers["Content-Type"] == "application/octet-stream"
    assert request.headers["Content-Length"] == "5"
    assert arg_of(request) == {
        "path": "/a.txt",
        "mode": "overwrite",
        "autorename": False,
        "mute": True,
        "strict_conflict": False,
        "client_modified": "2024-01-01T03:04:05Z",
    }
    assert result.action == "created"
    assert result.ref == DestRef("id:new", "/a.txt")
    assert (result.size, result.hash) == (5, content_hash(b"hello"))
    assert result.hash_algorithm == HASH_ALGORITHM


def test_upload_into_folder_resolves_parent_path() -> None:
    router = Router()

    def get_metadata(request: httpx.Request) -> httpx.Response:
        if body_of(request)["path"] == "id:D":
            return ok(folder_entry("id:D", "/Team/Docs"))
        return not_found()

    router.on("/2/files/get_metadata", get_metadata)
    router.on("/2/files/upload", upload_handler())
    dbx = connector(router)
    opts = WriteOptions(preserve_timestamps=False, conflict="keep_both")
    result = run(
        lambda: dbx.write(DestRef("id:D", "/Docs"), file_meta("b.txt", 2), stream(b"hi"), opts)
    )
    arg = arg_of(router.find("/2/files/upload")[0])
    assert arg["path"] == "/team/docs/b.txt"
    assert (arg["mode"], arg["autorename"]) == ("add", True)
    assert "client_modified" not in arg
    assert result.ref.path == "/Docs/b.txt"


def test_overwrite_reports_prior_revision_and_skip_keeps_existing() -> None:
    router = Router()
    router.on("/2/files/get_metadata", ok(file_entry("id:old", "/a.txt", rev="0123456789a")))
    router.on("/2/files/upload", upload_handler("id:old"))
    dbx = connector(router)
    meta = file_meta("a.txt", 3)
    result = run(lambda: dbx.write(DestRef("", "/"), meta, stream(b"new"), WriteOptions()))
    assert result.action == "overwritten"
    assert result.prior_version_id == "0123456789a"
    skipped = run(
        lambda: dbx.write(DestRef("", "/"), meta, stream(b"new"), WriteOptions(conflict="skip"))
    )
    assert skipped.action == "skipped"
    assert skipped.ref.dest_id == "id:old"
    assert len(router.find("/2/files/upload")) == 1


def test_file_over_existing_folder_is_a_conflict() -> None:
    router = Router()
    router.on("/2/files/get_metadata", ok(folder_entry("id:D", "/a.txt")))
    with pytest.raises(ConnectorError) as exc:
        run(
            lambda: connector(router).write(
                DestRef("", "/"), file_meta("a.txt", 1), stream(b"x"), WriteOptions()
            )
        )
    assert exc.value.code == "CONFLICT"


def test_session_upload_uses_4mib_multiples() -> None:
    router = Router()
    received = bytearray()
    commits: list[Any] = []

    def start(request: httpx.Request) -> httpx.Response:
        assert arg_of(request) == {"close": False}
        received.extend(request.content)
        return ok({"session_id": "sess-1"})

    def append(request: httpx.Request) -> httpx.Response:
        arg = arg_of(request)
        assert arg["cursor"] == {"session_id": "sess-1", "offset": len(received)}
        received.extend(request.content)
        return httpx.Response(200, content=b"null")

    def finish(request: httpx.Request) -> httpx.Response:
        arg = arg_of(request)
        assert arg["cursor"] == {"session_id": "sess-1", "offset": len(received)}
        received.extend(request.content)
        commits.append(arg["commit"])
        return ok(stored_file(arg["commit"]["path"], bytes(received)))

    router.on("/2/files/upload_session/start", start)
    router.on("/2/files/upload_session/append_v2", append)
    router.on("/2/files/upload_session/finish", finish)
    data = bytes(i % 253 for i in range(9 * MIB + 5))
    dbx = connector(router, upload_chunk_size=UPLOAD_CHUNK_UNIT)
    chunks = [data[i : i + 3 * MIB] for i in range(0, len(data), 3 * MIB)]
    result = run(
        lambda: dbx.write(
            DestRef("", "/"),
            file_meta("big.bin", len(data)),
            stream(*chunks),
            WriteOptions(resumable=True),
        )
    )
    sizes = [
        len(r.content) for r in router.requests if r.url.path.startswith("/2/files/upload_session/")
    ]
    assert sizes == [4 * MIB, 4 * MIB, MIB + 5]
    assert all(s % UPLOAD_CHUNK_UNIT == 0 for s in sizes[:-1])
    assert bytes(received) == data
    assert commits[0]["path"] == "/big.bin"
    assert commits[0]["client_modified"] == "2024-01-01T03:04:05Z"
    assert result.hash == reference_hash(data)
    assert result.size == len(data)
    assert not router.find("/2/files/upload")


def test_unknown_size_small_stream_uses_simple_upload() -> None:
    router = Router()
    router.on("/2/files/upload", upload_handler())
    meta = file_meta("a.txt", 0)
    result = run(
        lambda: connector(router).write(DestRef("", "/"), meta, stream(b"abc"), WriteOptions())
    )
    assert router.find("/2/files/upload")[0].content == b"abc"
    assert result.size == 3


def test_size_mismatch_aborts_upload() -> None:
    router = Router()
    router.on("/2/files/upload", upload_handler())
    dbx = connector(router)
    for chunks in ((b"abcd",), (b"ab", b"cdef")):
        data = stream(*chunks)
        with pytest.raises(ConnectorError) as exc:
            asyncio.run(dbx.write(DestRef("", "/"), file_meta("a.txt", 3), data, WriteOptions()))
        assert exc.value.code == "SIZE_MISMATCH"


def test_stored_hash_mismatch_is_an_integrity_error() -> None:
    router = Router()
    router.on("/2/files/upload", ok(file_entry("id:n", "/a.txt", 3, content_hash="0" * 64)))
    with pytest.raises(ConnectorError) as exc:
        run(
            lambda: connector(router).write(
                DestRef("", "/"), file_meta("a.txt", 3), stream(b"abc"), WriteOptions()
            )
        )
    assert exc.value.code == "INTEGRITY_MISMATCH"


def test_folder_create_and_merge() -> None:
    router = Router()
    router.on(
        "/2/files/create_folder_v2",
        ok({"metadata": {"id": "id:F", "name": "F", "path_lower": "/f", "path_display": "/F"}}),
    )
    dbx = connector(router)
    folder = ItemMeta("s", "F", "/F", ItemType.FOLDER)
    created = run(lambda: dbx.write(DestRef("", "/"), folder, stream(), WriteOptions()))
    assert created.action == "created"
    assert created.ref == DestRef("id:F", "/F")
    assert body_of(router.find("/2/files/create_folder_v2")[0]) == {
        "path": "/F",
        "autorename": False,
    }
    router.on("/2/files/get_metadata", ok(folder_entry("id:F", "/F")))
    merged = run(lambda: dbx.write(DestRef("", "/"), folder, stream(), WriteOptions()))
    assert merged.action == "skipped"


def test_invalid_names_are_rejected() -> None:
    dbx = connector(Router())
    for name in ("a/b", "trailing ", "desktop.ini", "x" * 256, ".."):
        with pytest.raises(ConnectorError) as exc:
            asyncio.run(
                dbx.write(DestRef("", "/"), file_meta(name, 1), stream(b"x"), WriteOptions())
            )
        assert exc.value.code == "INVALID_NAME"


# ----- permissions ------------------------------------------------------------------------


def test_read_file_permissions_pages_and_marks_external() -> None:
    router = Router()
    router.on(
        "/2/sharing/list_file_members",
        ok(
            {
                "users": [
                    {
                        "access_type": {".tag": "owner"},
                        "user": {"email": "alice@corp.com", "same_team": True},
                        "is_inherited": False,
                    },
                    {
                        "access_type": {".tag": "editor"},
                        "user": {"email": "eve@other.com", "same_team": False},
                        "is_inherited": True,
                    },
                ],
                "groups": [{"access_type": {".tag": "viewer"}, "group": {"group_name": "Sales"}}],
                "invitees": [],
                "cursor": "m1",
            }
        ),
    )
    router.on(
        "/2/sharing/list_file_members/continue",
        ok(
            {
                "users": [],
                "groups": [],
                "invitees": [
                    {
                        "access_type": {".tag": "viewer"},
                        "invitee": {".tag": "email", "email": "bob@corp.com"},
                    },
                    {"access_type": {".tag": "no_access"}, "invitee": {"email": "x@corp.com"}},
                ],
            }
        ),
    )
    dbx = connector(router, team_space=True, root_namespace_id="1")
    perms = run(lambda: dbx.read_permissions(ItemMeta("id:f", "a", "/a", ItemType.FILE)))
    assert perms == [
        Permission("alice@corp.com", "owner", "user"),
        Permission("eve@other.com", "editor", "user", external=True, inherited=True),
        Permission("Sales", "viewer", "group"),
        Permission("bob@corp.com", "viewer", "user"),
    ]
    assert body_of(router.find("/2/sharing/list_file_members")[0])["include_inherited"] is True


def test_read_folder_permissions_uses_shared_folder_id() -> None:
    router = Router()
    router.on(
        "/2/sharing/list_folder_members",
        ok({"users": [{"access_type": {".tag": "editor"}, "user": {"email": "a@x.io"}}]}),
    )
    dbx = connector(router)
    plain = ItemMeta("id:p", "P", "/P", ItemType.FOLDER)
    assert run(lambda: dbx.read_permissions(plain)) == []
    child = ItemMeta("id:c", "C", "/S/C", ItemType.FOLDER, extra={"parent_shared_folder_id": "99"})
    perms = run(lambda: dbx.read_permissions(child))
    assert perms == [Permission("a@x.io", "editor", "user", inherited=True)]
    assert body_of(router.find("/2/sharing/list_folder_members")[0])["shared_folder_id"] == "99"


def test_write_file_permissions_quiet_when_not_notifying() -> None:
    router = Router()
    router.on("/2/files/get_metadata", ok(file_entry("id:f", "/a.txt")))
    router.on(
        "/2/sharing/add_file_member",
        ok([{"member": {".tag": "email"}, "result": {".tag": "success"}}]),
        ok([{"member": {".tag": "email"}, "result": {".tag": "member_error"}}]),
    )
    dbx = connector(router)
    perms = [
        Permission("a@x.io", "owner"),
        Permission("b@x.io", "viewer"),
        Permission("Team", "editor", "group"),
        Permission("c@x.io", "commenter"),
    ]
    results = run(lambda: dbx.write_permissions(DestRef("id:f", "/a.txt"), perms, notify=False))
    assert [(r.principal, r.role, r.outcome) for r in results] == [
        ("a@x.io", "editor", "downgraded"),
        ("b@x.io", "viewer", "failed"),
        ("Team", "editor", "skipped_unmapped"),
        ("c@x.io", "commenter", "failed"),
    ]
    assert results[0].notification_sent is False
    body = body_of(router.find("/2/sharing/add_file_member")[0])
    assert body["quiet"] is True
    assert body["file"] == "id:f"
    assert body["members"] == [{".tag": "email", "email": "a@x.io"}]
    assert body["access_level"] == "editor"


def test_write_folder_permissions_shares_folder_first() -> None:
    router = Router()
    router.on("/2/files/get_metadata", ok(folder_entry("id:F", "/F")))
    router.on("/2/sharing/share_folder", ok({".tag": "async_job_id", "async_job_id": "job"}))
    router.on(
        "/2/sharing/check_share_job_status",
        ok({".tag": "in_progress"}),
        ok({".tag": "complete", "shared_folder_id": "555"}),
    )
    router.on("/2/sharing/add_folder_member", httpx.Response(200, content=b"null"))
    sleeps: list[float] = []

    async def sleep(seconds: float) -> None:
        sleeps.append(seconds)

    dbx = connector(router, sleep=sleep)
    perms = [Permission("a@x.io", "editor"), Permission("b@x.io", "viewer")]
    results = run(lambda: dbx.write_permissions(DestRef("id:F", "/F"), perms, notify=True))
    assert [r.outcome for r in results] == ["applied", "applied"]
    assert all(r.notification_sent for r in results)
    assert len(router.find("/2/sharing/share_folder")) == 1
    assert len(sleeps) == 2
    calls = [body_of(r) for r in router.find("/2/sharing/add_folder_member")]
    assert calls[0] == {
        "shared_folder_id": "555",
        "members": [{"member": {".tag": "email", "email": "a@x.io"}, "access_level": "editor"}],
        "quiet": False,
    }
    assert calls[1]["members"][0]["access_level"] == "viewer"


def test_write_anyone_permission_creates_public_link() -> None:
    router = Router()
    router.on("/2/files/get_metadata", ok(file_entry("id:f", "/a.txt")))
    router.on(
        "/2/sharing/create_shared_link_with_settings",
        ok({".tag": "file", "url": "https://www.dropbox.com/s/abc/a.txt"}),
    )
    perm = Permission("anyone", "viewer", "anyone")
    results = run(
        lambda: connector(router).write_permissions(DestRef("id:f", "/a.txt"), [perm], True)
    )
    assert results[0].outcome == "applied"
    assert results[0].applied_id == "https://www.dropbox.com/s/abc/a.txt"
    body = body_of(router.find("/2/sharing/create_shared_link_with_settings")[0])
    assert body["settings"] == {"audience": "public", "access": "viewer"}


# ----- delete and versions ----------------------------------------------------------------


def test_delete_uses_delete_v2_and_guards_root() -> None:
    router = Router()
    router.on("/2/files/delete_v2", ok({"metadata": {".tag": "file"}}))
    dbx = connector(router)
    run(lambda: dbx.delete(DestRef("id:x", "/x")))
    assert body_of(router.find("/2/files/delete_v2")[0]) == {"path": "id:x"}
    with pytest.raises(ConnectorError):
        run(lambda: dbx.delete(DestRef("", "/")))


def test_versions_list_read_and_restore() -> None:
    router = Router()
    router.on(
        "/2/files/list_revisions",
        ok(
            {
                "is_deleted": False,
                "entries": [
                    file_entry("id:f", "/a.txt", 9, rev="ccccccccc"),
                    file_entry("id:f", "/a.txt", 8, rev="bbbbbbbbb"),
                    file_entry("id:f", "/a.txt", 7, rev="aaaaaaaaa"),
                ],
            }
        ),
    )
    router.on("/2/files/download", httpx.Response(200, content=b"old"))
    router.on("/2/files/get_metadata", ok(file_entry("id:f", "/Docs/a.txt")))
    router.on("/2/files/restore", ok(file_entry("id:f", "/Docs/a.txt")))
    dbx = connector(router)
    item = ItemMeta("id:f", "a.txt", "/a.txt", ItemType.FILE)
    versions = run(lambda: dbx.list_versions(item))
    assert [(v.version_id, v.size) for v in versions] == [("aaaaaaaaa", 7), ("bbbbbbbbb", 8)]
    assert versions[0].hash_algorithm == HASH_ALGORITHM
    assert body_of(router.find("/2/files/list_revisions")[0])["mode"] == "id"

    assert run(lambda: collect(dbx.read_version(item, "aaaaaaaaa", 10))) == [b"old"]
    assert arg_of(router.find("/2/files/download")[0]) == {"path": "rev:aaaaaaaaa"}

    run(lambda: dbx.restore_version(DestRef("id:f", "/a.txt"), "aaaaaaaaa"))
    assert body_of(router.find("/2/files/restore")[0]) == {
        "path": "/docs/a.txt",
        "rev": "aaaaaaaaa",
    }
    with pytest.raises(ConnectorError):
        run(lambda: dbx.restore_version(DestRef("id:f", "/a.txt"), "../x"))


# ----- change feed ------------------------------------------------------------------------


def test_changes_initial_listing_then_continue() -> None:
    router = Router()

    def list_folder(request: httpx.Request) -> httpx.Response:
        assert body_of(request)["recursive"] is True
        return ok(
            {
                "entries": [folder_entry("id:D", "/Docs"), file_entry("id:a", "/Docs/a.txt")],
                "cursor": "c1",
                "has_more": False,
            }
        )

    router.on("/2/files/list_folder", list_folder)
    router.on(
        "/2/files/list_folder/continue",
        ok(
            {
                "entries": [
                    {".tag": "deleted", "name": "a.txt", "path_lower": "/docs/a.txt"},
                    file_entry("id:b", "/Docs/b.txt"),
                ],
                "cursor": "c2",
                "has_more": False,
            }
        ),
    )
    dbx = connector(router)
    first = run(lambda: collect(dbx.changes(None)))
    assert [(c.kind, c.source_id, c.cursor) for c in first] == [
        ("created", "id:D", "#ocm-skip=1"),
        ("created", "id:a", "c1"),
    ]
    assert first[1].item is not None and first[1].item.parent_id == "id:D"

    later = run(lambda: collect(dbx.changes("c1")))
    assert [(c.kind, c.source_id, c.cursor) for c in later] == [
        ("deleted", "id:a", "c1#ocm-skip=1"),
        ("modified", "id:b", "c2"),
    ]
    assert body_of(router.find("/2/files/list_folder/continue")[0]) == {"cursor": "c1"}

    resumed = run(lambda: collect(dbx.changes("c1#ocm-skip=1")))
    assert [c.source_id for c in resumed] == ["id:b"]


def test_latest_cursor_and_expired_cursor() -> None:
    router = Router()
    router.on("/2/files/list_folder/get_latest_cursor", ok({"cursor": "now"}))
    router.on(
        "/2/files/list_folder/continue",
        ok({"error_summary": "reset/...", "error": {".tag": "reset"}}, 409),
    )
    dbx = connector(router)
    assert run(dbx.latest_cursor) == "now"
    body = body_of(router.find("/2/files/list_folder/get_latest_cursor")[0])
    assert (body["path"], body["recursive"], body["include_deleted"]) == ("", True, True)
    with pytest.raises(ConnectorError) as exc:
        run(lambda: collect(dbx.changes("now")))
    assert exc.value.code == "INVALID_CURSOR"
    with pytest.raises(ConnectorError) as exc:
        run(lambda: collect(dbx.changes("now#ocm-skip=x")))
    assert exc.value.code == "INVALID_CURSOR"


# ----- error mapping ----------------------------------------------------------------------


def _delete_error(response: httpx.Response) -> ConnectorError:
    router = Router()
    router.on("/2/files/delete_v2", response)
    with pytest.raises(ConnectorError) as exc:
        run(lambda: connector(router).delete(DestRef("id:x", "/x")))
    return exc.value


def test_rate_limits_use_header_or_json_retry_after() -> None:
    err = _delete_error(
        httpx.Response(429, text="too_many_requests", headers={"Retry-After": "12"})
    )
    assert isinstance(err, RateLimitedError) and err.retry_after == 12.0
    err = _delete_error(
        ok(
            {
                "error_summary": "too_many_requests/..",
                "error": {"reason": {".tag": "too_many_requests"}, "retry_after": 300},
            },
            429,
        )
    )
    assert isinstance(err, RateLimitedError) and err.retry_after == 300.0
    err = _delete_error(
        ok({"error_summary": "too_many_write_operations/..", "error": {"retry_after": 1}}, 409)
    )
    assert isinstance(err, RateLimitedError) and err.retry_after == 1.0
    err = _delete_error(httpx.Response(503, text="busy", headers={"Retry-After": "5"}))
    assert isinstance(err, RateLimitedError)


def test_server_errors_are_transient() -> None:
    for status in (500, 502, 503):
        err = _delete_error(httpx.Response(status, text="oops"))
        assert isinstance(err, TransientConnectorError) and err.retryable


def test_auth_and_not_found_mapping() -> None:
    err = _delete_error(
        ok(
            {"error_summary": "expired_access_token/", "error": {".tag": "expired_access_token"}},
            401,
        )
    )
    assert isinstance(err, AuthExpiredError)
    err = _delete_error(ok({"error_summary": "missing_scope/..", "error": {}}, 401))
    assert not isinstance(err, AuthExpiredError) and err.code == "MISSING_SCOPE"
    err = _delete_error(
        ok({"error_summary": "path_lookup/not_found/..", "error": {".tag": "path_lookup"}}, 409)
    )
    assert isinstance(err, ItemNotFoundError)
    err = _delete_error(httpx.Response(400, text="Error in call to API function"))
    assert err.code == "INVALID_REQUEST"


def test_network_error_is_transient() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused", request=request)

    router = Router()
    router.on("/2/files/delete_v2", boom)
    with pytest.raises(TransientConnectorError):
        run(lambda: connector(router).delete(DestRef("id:x", "/x")))


def test_missing_tokens_raise_auth_expired() -> None:
    with pytest.raises(AuthExpiredError):
        run(lambda: connector(Router(), tokens=None).delete(DestRef("id:x", "/x")))
