"""Unit tests for the OneDrive for Business connector against httpx.MockTransport (Req 1.2, 2.1).

No network: a small in-test router plays Microsoft Graph and the identity platform.
"""

from __future__ import annotations

import asyncio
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
from ocm.connectors.onedrive import (
    GRAPH_DEFAULT_SCOPE,
    HASH_ALGORITHM,
    ONEDRIVE_LIMITS,
    UPLOAD_FRAGMENT_UNIT,
    OneDriveConnector,
    parse_retry_after,
)

T0 = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
DRIVE = "/v1.0/me/drive"
GRAPH = "https://graph.microsoft.com"
TOKEN_PATH = "/organizations/oauth2/v2.0/token"  # noqa: S105 - URL path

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
            return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
        handler = queue[0] if len(queue) == 1 else queue.pop(0)
        return handler(request)

    def find(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == path]


def ok(body: dict[str, Any], status: int = 200, **headers: str) -> httpx.Response:
    return httpx.Response(status, json=body, headers=headers)


def connector(router: Router, **kwargs: Any) -> OneDriveConnector:
    kwargs.setdefault("tokens", TokenSet("access-1", "refresh-1"))
    return OneDriveConnector(
        client_id="cid",
        client_secret="secret",  # noqa: S106 - test fixture
        transport=httpx.MockTransport(router),
        clock=lambda: T0,
        **kwargs,
    )


def file_item(item_id: str, name: str, size: int = 3, **extra: Any) -> dict[str, Any]:
    return {
        "id": item_id,
        "name": name,
        "size": size,
        "file": {"mimeType": "text/plain", "hashes": {"quickXorHash": f"qx-{item_id}"}},
        "fileSystemInfo": {
            "createdDateTime": "2023-05-01T10:00:00Z",
            "lastModifiedDateTime": "2023-06-01T10:00:00.1234567Z",
        },
        **extra,
    }


def folder_item(item_id: str, name: str, **extra: Any) -> dict[str, Any]:
    return {"id": item_id, "name": name, "size": 99, "folder": {"childCount": 1}, **extra}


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


# ----- limits, TLS, helpers -------------------------------------------------------------


def test_limits_and_capabilities() -> None:
    od = connector(Router())
    limits = od.limits()
    assert limits is ONEDRIVE_LIMITS
    assert limits.max_path_length == 400
    assert set('"*:<>?/\\|') <= limits.invalid_chars
    assert {"CON", "AUX", ".LOCK", "COM1", "LPT9"} <= limits.reserved_names
    assert limits.simple_upload_limit == 4 * 1024 * 1024
    for cap in (
        Capability.HASH,
        Capability.VERSIONS,
        Capability.TIMESTAMPS,
        Capability.CHANGE_FEED,
        Capability.PERMISSIONS,
        Capability.RESUMABLE_UPLOAD,
    ):
        assert od.supports(cap)
    assert not od.supports(Capability.EXPORT)


def test_tls_minimum_is_1_2() -> None:
    od = connector(Router())
    assert od.tls_context.minimum_version == ssl.TLSVersion.TLSv1_2
    assert od.tls_context.verify_mode == ssl.CERT_REQUIRED


def test_rejects_bad_fragment_size_and_tenant() -> None:
    with pytest.raises(ValueError):
        connector(Router(), upload_fragment_size=UPLOAD_FRAGMENT_UNIT + 1)
    with pytest.raises(ConnectorError):
        connector(Router(), tenant="evil/../x")


def test_parse_retry_after() -> None:
    assert parse_retry_after("7") == 7.0
    assert parse_retry_after(None) is None
    assert parse_retry_after("garbage") is None
    now = datetime(2024, 1, 1, tzinfo=UTC)
    assert parse_retry_after("Mon, 01 Jan 2024 00:00:30 GMT", now) == 30.0


def test_drive_selection() -> None:
    router = Router()
    router.on("GET", "/v1.0/users/alice@contoso.com/drive/root", ok({"id": "R"}))
    router.on("GET", "/v1.0/drives/b!x/items/f1/versions", ok({"value": []}))
    od = connector(router, user_id="alice@contoso.com")
    assert run(od._root_item_id) == "R"
    od2 = connector(router, drive_id="b!x")
    item = ItemMeta("f1", "a", "/a", ItemType.FILE)
    assert run(lambda: od2.list_versions(item)) == []


# ----- OAuth ------------------------------------------------------------------------------


def _form(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(request.content.decode()).items()}


def test_authorization_and_admin_consent_urls() -> None:
    od = connector(Router(), tenant="contoso.onmicrosoft.com")
    url = urlsplit(od.authorization_url("https://app/cb", "st", code_challenge="cc"))
    query = parse_qs(url.query)
    assert url.netloc == "login.microsoftonline.com"
    assert url.path == "/contoso.onmicrosoft.com/oauth2/v2.0/authorize"
    assert query["response_type"] == ["code"]
    assert "offline_access" in query["scope"][0].split()
    assert query["code_challenge_method"] == ["S256"]
    consent = urlsplit(od.admin_consent_url("https://app/cb", "st"))
    assert consent.path == "/contoso.onmicrosoft.com/v2.0/adminconsent"
    assert parse_qs(consent.query)["scope"] == [GRAPH_DEFAULT_SCOPE]


def test_authorization_code_flow_and_refresh() -> None:
    router = Router()
    router.on(
        "POST",
        TOKEN_PATH,
        ok({"access_token": "a1", "refresh_token": "r1", "expires_in": 3600, "scope": "x y"}),
        ok({"access_token": "a2", "expires_in": "60"}),
    )
    od = connector(router, tokens=None)
    ctx = AuthContext(
        "t1",
        "c1",
        redirect_uri="https://app/cb",
        authorization_code="code-1",
        params={"code_verifier": "ver"},
    )
    tokens = run(lambda: od.authorize(ctx))
    assert tokens.access_token == "a1"  # noqa: S105
    assert tokens.refresh_token == "r1"  # noqa: S105
    assert tokens.expires_at == T0 + timedelta(hours=1)
    assert tokens.scopes == ("x", "y")
    form = _form(router.requests[0])
    assert form["grant_type"] == "authorization_code"
    assert form["code"] == "code-1"
    assert form["code_verifier"] == "ver"
    assert form["client_secret"] == "secret"  # noqa: S105

    refreshed = run(lambda: od.refresh(tokens))
    assert refreshed.access_token == "a2"  # noqa: S105
    assert refreshed.refresh_token == "r1"  # noqa: S105 - kept when none is returned
    assert od.tokens == refreshed
    assert _form(router.requests[1])["grant_type"] == "refresh_token"


def test_refresh_rejected_raises_auth_refresh_error() -> None:
    router = Router()
    router.on("POST", TOKEN_PATH, ok({"error": "invalid_grant"}, 400))
    od = connector(router)
    with pytest.raises(AuthRefreshError, match="invalid_grant"):
        run(lambda: od.refresh(TokenSet("a", "r")))
    with pytest.raises(AuthRefreshError):
        run(lambda: od.refresh(TokenSet("a")))


def test_admin_consent_uses_client_credentials_for_consenting_tenant() -> None:
    router = Router()
    path = "/11111111-2222-3333-4444-555555555555/oauth2/v2.0/token"
    router.on("POST", path, ok({"access_token": "app", "expires_in": 3599}))
    od = connector(router, tokens=None, user_id="alice@contoso.com")
    params = {"admin_consent": "True", "tenant": "11111111-2222-3333-4444-555555555555"}
    tokens = run(lambda: od.authorize(AuthContext("t", "c", params=params)))
    assert tokens.access_token == "app"  # noqa: S105
    assert tokens.refresh_token is None
    assert GRAPH_DEFAULT_SCOPE in tokens.scopes
    form = _form(router.requests[0])
    assert form["grant_type"] == "client_credentials"
    assert form["scope"] == GRAPH_DEFAULT_SCOPE
    # App tokens are refreshed by requesting a new one.
    run(lambda: od.refresh(tokens))
    assert _form(router.requests[1])["grant_type"] == "client_credentials"

    with pytest.raises(ConnectorError) as denied:
        run(lambda: od.authorize(AuthContext("t", "c", params={"admin_consent": "False"})))
    assert denied.value.code == "AUTH_DENIED"
    with pytest.raises(ConnectorError) as bad:
        params = {"admin_consent": "True", "tenant": "x/y"}
        run(lambda: od.authorize(AuthContext("t", "c", params=params)))
    assert bad.value.code == "INVALID_REQUEST"


# ----- enumerate and read -----------------------------------------------------------------


def test_enumerate_pages_parent_before_children() -> None:
    def root_children(request: httpx.Request) -> httpx.Response:
        if "$skiptoken" in request.url.params:
            owner = {"user": {"email": "bob@x.com"}}
            return ok({"value": [file_item("A", "a.txt", createdBy=owner)]})
        return ok(
            {
                "value": [folder_item("F", "Docs")],
                "@odata.nextLink": f"{GRAPH}{DRIVE}/items/root/children?$skiptoken=2",
            }
        )

    router = Router()
    router.on("GET", f"{DRIVE}/items/root/children", root_children)
    router.on("GET", f"{DRIVE}/items/F/children", ok({"value": [file_item("B", "b.txt")]}))
    od = connector(router)
    items = run(lambda: collect(od.enumerate(Scope())))
    assert [(i.path, i.type, i.parent_id) for i in items] == [
        ("/Docs", ItemType.FOLDER, None),
        ("/a.txt", ItemType.FILE, None),
        ("/Docs/b.txt", ItemType.FILE, "F"),
    ]
    folder, a, _ = items
    assert folder.size == 0 and folder.hash is None
    assert a.hash == "qx-A" and a.hash_algorithm == HASH_ALGORITHM == "quickXorHash"
    assert a.created_at == datetime(2023, 5, 1, 10, tzinfo=UTC)
    assert a.modified_at is not None and a.modified_at.month == 6
    assert a.owner == "bob@x.com"
    assert router.requests[0].headers["Authorization"] == "Bearer access-1"
    assert "skiptoken" in str(router.requests[1].url)

    since = Scope(modified_since=datetime(2024, 1, 1, tzinfo=UTC))
    assert [i.path for i in run(lambda: collect(od.enumerate(since)))] == ["/Docs"]


def test_enumerate_root_ids_uses_parent_reference_path() -> None:
    router = Router()
    router.on("GET", f"{DRIVE}/root", ok({"id": "ROOT"}))
    router.on(
        "GET",
        f"{DRIVE}/items/F",
        ok(folder_item("F", "Sub", parentReference={"id": "P", "path": "/drive/root:/My%20Docs"})),
    )
    router.on("GET", f"{DRIVE}/items/F/children", ok({"value": [file_item("B", "b.txt")]}))
    od = connector(router)
    items = run(lambda: collect(od.enumerate(Scope(root_ids=("F",)))))
    assert [(i.path, i.parent_id) for i in items] == [
        ("/My Docs/Sub", "P"),
        ("/My Docs/Sub/b.txt", "F"),
    ]


def test_enumerate_rejects_foreign_next_link() -> None:
    router = Router()
    router.on(
        "GET",
        f"{DRIVE}/items/root/children",
        ok({"value": [], "@odata.nextLink": "https://evil.example/steal"}),
    )
    od = connector(router)
    with pytest.raises(ConnectorError) as err:
        run(lambda: collect(od.enumerate(Scope())))
    assert err.value.code == "INVALID_RESPONSE"
    assert all(r.url.host == "graph.microsoft.com" for r in router.requests)


def test_read_follows_redirect_without_bearer_token() -> None:
    router = Router()
    download = "https://contoso-my.sharepoint.com/download/abc"
    router.on(
        "GET", f"{DRIVE}/items/A/content", httpx.Response(302, headers={"Location": download})
    )
    router.on("GET", "/download/abc", httpx.Response(200, content=b"0123456789"))
    od = connector(router)
    item = ItemMeta("A", "a", "/a", ItemType.FILE, size=10)
    chunks = run(lambda: collect(od.read(item, 4)))
    assert b"".join(chunks) == b"0123456789"
    assert all(len(c) <= 4 for c in chunks)
    first, second = router.requests
    assert first.headers["Authorization"] == "Bearer access-1"
    assert second.url.host == "contoso-my.sharepoint.com"
    assert "Authorization" not in second.headers


def test_read_requires_positive_chunk_size_and_tokens() -> None:
    od = connector(Router())
    item = ItemMeta("A", "a", "/a", ItemType.FILE)
    with pytest.raises(ValueError):
        run(lambda: collect(od.read(item, 0)))
    od.tokens = None
    with pytest.raises(AuthExpiredError):
        run(lambda: collect(od.read(item, 4)))


# ----- error mapping ------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("response", "error", "code"),
    [
        (httpx.Response(429, headers={"Retry-After": "7"}), RateLimitedError, "RATE_LIMITED"),
        (httpx.Response(503, headers={"Retry-After": "3"}), RateLimitedError, "RATE_LIMITED"),
        (httpx.Response(503), TransientConnectorError, "TRANSIENT"),
        (httpx.Response(500), TransientConnectorError, "TRANSIENT"),
        (httpx.Response(401), AuthExpiredError, "AUTH_EXPIRED"),
        (httpx.Response(404), ItemNotFoundError, "NOT_FOUND"),
        (httpx.Response(403), ConnectorError, "FORBIDDEN"),
        (httpx.Response(507), ConnectorError, "QUOTA_EXCEEDED"),
    ],
)
def test_error_mapping(response: httpx.Response, error: type[ConnectorError], code: str) -> None:
    router = Router()
    router.on("GET", f"{DRIVE}/items/A/versions", response)
    od = connector(router)
    item = ItemMeta("A", "a", "/a", ItemType.FILE)
    with pytest.raises(error) as raised:
        run(lambda: od.list_versions(item))
    assert raised.value.code == code
    if response.status_code == 429:
        assert isinstance(raised.value, RateLimitedError)
        assert raised.value.retry_after == 7.0


def test_network_error_is_transient() -> None:
    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom", request=request)

    od = OneDriveConnector(client_id="c", tokens=TokenSet("t"), transport=httpx.MockTransport(fail))
    with pytest.raises(TransientConnectorError):
        run(lambda: od.delete(DestRef("A", "/a")))


# ----- write ----------------------------------------------------------------------------------


def test_small_write_puts_content_then_sets_timestamps() -> None:
    router = Router()
    child = f"{DRIVE}/items/P:/a.txt:"
    router.on("GET", child, httpx.Response(404, json={"error": {"code": "itemNotFound"}}))
    router.on("PUT", f"{child}/content", ok(file_item("N", "a.txt"), 201))
    router.on("PATCH", f"{DRIVE}/items/N", ok(file_item("N", "a.txt")))
    od = connector(router)
    result = run(
        lambda: od.write(
            DestRef("P", "/Docs"), file_meta("a.txt", 3), stream(b"ab", b"c"), WriteOptions()
        )
    )
    assert result.action == "created"
    assert result.ref == DestRef("N", "/Docs/a.txt")
    assert (result.size, result.hash, result.hash_algorithm) == (3, "qx-N", "quickXorHash")
    put = router.find("PUT", f"{child}/content")[0]
    assert put.content == b"abc"
    assert put.url.params["@microsoft.graph.conflictBehavior"] == "replace"
    patch = json.loads(router.find("PATCH", f"{DRIVE}/items/N")[0].content)
    assert patch["fileSystemInfo"] == {
        "createdDateTime": "2023-12-31T03:04:05Z",
        "lastModifiedDateTime": "2024-01-01T03:04:05Z",
    }


def test_large_write_uses_upload_session_in_320k_fragments() -> None:
    fragment = UPLOAD_FRAGMENT_UNIT
    size = 4 * 1024 * 1024 + 1000  # above the simple-upload limit
    data = bytes(i % 251 for i in range(size))
    router = Router()
    child = f"{DRIVE}/items/root:/big.bin:"
    upload = "https://contoso-my.sharepoint.com/upload/session1"
    received: list[httpx.Request] = []

    def upload_handler(request: httpx.Request) -> httpx.Response:
        received.append(request)
        start = sum(len(r.content) for r in received[:-1])
        if start + len(request.content) == size:
            return ok(file_item("BIG", "big.bin", size=size), 201)
        return ok({"nextExpectedRanges": [f"{start + len(request.content)}-"]}, 202)

    router.on("GET", child, httpx.Response(404))
    router.on("POST", f"{child}/createUploadSession", ok({"uploadUrl": upload}))
    router.on("PUT", "/upload/session1", upload_handler)
    od = connector(router, upload_fragment_size=fragment)
    pieces = [data[i : i + 100_000] for i in range(0, size, 100_000)]
    result = run(
        lambda: od.write(
            DestRef("root", "/"),
            file_meta("big.bin", size),
            stream(*pieces),
            WriteOptions(conflict="keep_both", resumable=True),
        )
    )
    assert result.action == "created"
    assert result.ref.path == "/big.bin"
    assert b"".join(r.content for r in received) == data
    assert all(len(r.content) == fragment for r in received[:-1])
    assert all("Authorization" not in r.headers for r in received)
    assert received[0].headers["Content-Range"] == f"bytes 0-{fragment - 1}/{size}"
    assert received[-1].headers["Content-Range"].endswith(f"-{size - 1}/{size}")
    body = json.loads(router.find("POST", f"{child}/createUploadSession")[0].content)
    assert body["item"]["@microsoft.graph.conflictBehavior"] == "rename"
    assert body["item"]["fileSystemInfo"]["lastModifiedDateTime"] == "2024-01-01T03:04:05Z"


def test_upload_size_mismatch_cancels_session() -> None:
    router = Router()
    child = f"{DRIVE}/items/root:/x.bin:"
    upload = "https://contoso-my.sharepoint.com/upload/s2"
    router.on("GET", child, httpx.Response(404))
    router.on("POST", f"{child}/createUploadSession", ok({"uploadUrl": upload}))
    router.on("DELETE", "/upload/s2", httpx.Response(204))
    od = connector(router)
    with pytest.raises(ConnectorError) as err:
        run(
            lambda: od.write(
                DestRef("root", "/"),
                file_meta("x.bin", 10),
                stream(b"12345"),
                WriteOptions(resumable=True),
            )
        )
    assert err.value.code == "SIZE_MISMATCH"
    assert router.find("DELETE", "/upload/s2")


def test_write_conflict_policies() -> None:
    router = Router()
    child = f"{DRIVE}/items/root:/a.txt:"
    router.on("GET", child, ok(file_item("OLD", "a.txt")))
    router.on("GET", f"{DRIVE}/items/OLD/versions", ok({"value": [{"id": "3.0"}, {"id": "2.0"}]}))
    router.on("PUT", f"{child}/content", ok(file_item("OLD", "a.txt")))
    router.on("PATCH", f"{DRIVE}/items/OLD", ok(file_item("OLD", "a.txt")))
    od = connector(router)
    root = DestRef("root", "/")

    skipped = run(
        lambda: od.write(root, file_meta("a.txt", 3), stream(b"abc"), WriteOptions(conflict="skip"))
    )
    assert skipped.action == "skipped"
    assert not router.find("PUT", f"{child}/content")

    overwritten = run(lambda: od.write(root, file_meta("a.txt", 3), stream(b"abc"), WriteOptions()))
    assert overwritten.action == "overwritten"
    assert overwritten.prior_version_id == "3.0"


def test_folder_write_merges_or_creates() -> None:
    router = Router()
    router.on("GET", f"{DRIVE}/items/root:/Docs:", ok(folder_item("F", "Docs")))
    router.on("GET", f"{DRIVE}/items/root:/New:", httpx.Response(404))
    router.on("POST", f"{DRIVE}/items/root/children", ok(folder_item("F2", "New"), 201))
    od = connector(router)
    root = DestRef("root", "/")
    folder = ItemMeta("s", "Docs", "/Docs", ItemType.FOLDER, created_at=T0)
    merged = run(lambda: od.write(root, folder, stream(), WriteOptions()))
    assert (merged.action, merged.ref.dest_id) == ("skipped", "F")
    new = ItemMeta("s", "New", "/New", ItemType.FOLDER, created_at=T0)
    created = run(lambda: od.write(root, new, stream(), WriteOptions()))
    assert (created.action, created.ref) == ("created", DestRef("F2", "/New"))
    body = json.loads(router.find("POST", f"{DRIVE}/items/root/children")[0].content)
    assert body["folder"] == {}
    assert body["@microsoft.graph.conflictBehavior"] == "fail"
    assert body["fileSystemInfo"]["createdDateTime"] == "2024-01-02T03:04:05Z"


def test_write_validates_name_and_path_length() -> None:
    od = connector(Router())
    with pytest.raises(ConnectorError) as bad:
        run(
            lambda: od.write(
                DestRef("root", "/"), file_meta("a:b", 1), stream(b"x"), WriteOptions()
            )
        )
    assert bad.value.code == "INVALID_NAME"
    with pytest.raises(ConnectorError) as long:
        parent = DestRef("P", "/" + "d" * 398)
        run(lambda: od.write(parent, file_meta("ab", 1), stream(b"x"), WriteOptions()))
    assert long.value.code == "PATH_TOO_LONG"


# ----- permissions -------------------------------------------------------------------------------


def test_read_permissions_maps_users_links_and_inheritance() -> None:
    router = Router()
    router.on(
        "GET",
        f"{DRIVE}/items/A/permissions",
        ok(
            {
                "value": [
                    {"id": "1", "roles": ["owner"], "grantedToV2": {"user": {"email": "o@x.com"}}},
                    {
                        "id": "2",
                        "roles": ["write"],
                        "grantedToV2": {"user": {"email": "g@other.com"}},
                        "inheritedFrom": {"id": "P"},
                    },
                    {"id": "3", "roles": ["read"], "link": {"scope": "anonymous", "type": "view"}},
                    {
                        "id": "4",
                        "roles": ["read"],
                        "link": {"scope": "users", "type": "view"},
                        "grantedToIdentitiesV2": [{"group": {"email": "team@x.com"}}],
                    },
                ]
            }
        ),
    )
    od = connector(router, org_domains=["x.com"])
    perms = run(lambda: od.read_permissions(ItemMeta("A", "a", "/a", ItemType.FILE)))
    assert perms == [
        Permission("o@x.com", "owner", "user"),
        Permission("g@other.com", "write", "user", external=True, inherited=True),
        Permission("anyone", "read", "anyone", external=True),
        Permission("team@x.com", "read", "group"),
    ]


def test_write_permissions_invite_without_notification() -> None:
    router = Router()
    router.on("POST", f"{DRIVE}/items/D/invite", ok({"value": [{"id": "perm-1"}]}))
    router.on("POST", f"{DRIVE}/items/D/createLink", ok({"id": "link-1"}))
    od = connector(router)
    results = run(
        lambda: od.write_permissions(
            DestRef("D", "/a"),
            [
                Permission("u@x.com", "read"),
                Permission("anyone", "read", "anyone"),
                Permission("o@x.com", "owner"),
                Permission("z@x.com", "commenter"),
            ],
            notify=False,
        )
    )
    assert [(r.outcome, r.applied_id, r.notification_sent) for r in results] == [
        ("applied", "perm-1", False),
        ("applied", "link-1", False),
        ("downgraded", "perm-1", False),
        ("failed", None, False),
    ]
    invite = json.loads(router.find("POST", f"{DRIVE}/items/D/invite")[0].content)
    assert invite == {
        "recipients": [{"email": "u@x.com"}],
        "roles": ["read"],
        "requireSignIn": True,
        "sendInvitation": False,
    }
    link = json.loads(router.find("POST", f"{DRIVE}/items/D/createLink")[0].content)
    assert link == {"type": "view", "scope": "anonymous"}


# ----- versions, delete -------------------------------------------------------------------------


def test_versions_list_read_restore() -> None:
    router = Router()
    router.on(
        "GET",
        f"{DRIVE}/items/A/versions",
        ok(
            {
                "value": [
                    {"id": "3.0", "size": 30, "lastModifiedDateTime": "2024-03-01T00:00:00Z"},
                    {"id": "2.0", "size": 20, "lastModifiedDateTime": "2024-02-01T00:00:00Z"},
                    {"id": "1.0", "size": 10, "lastModifiedDateTime": "2024-01-01T00:00:00Z"},
                ]
            }
        ),
    )
    router.on(
        "GET",
        f"{DRIVE}/items/A/versions/1.0/content",
        httpx.Response(302, headers={"Location": "https://dl.example/v1"}),
    )
    router.on("GET", "/v1", httpx.Response(200, content=b"old"))
    router.on("POST", f"{DRIVE}/items/A/versions/1.0/restoreVersion", httpx.Response(204))
    router.on("DELETE", f"{DRIVE}/items/A", httpx.Response(204))
    od = connector(router)
    item = ItemMeta("A", "a", "/a", ItemType.FILE)
    versions = run(lambda: od.list_versions(item))
    assert [(v.version_id, v.size) for v in versions] == [("1.0", 10), ("2.0", 20)]
    assert versions[0].modified_at == datetime(2024, 1, 1, tzinfo=UTC)
    assert b"".join(run(lambda: collect(od.read_version(item, "1.0", 2)))) == b"old"
    run(lambda: od.restore_version(DestRef("A", "/a"), "1.0"))
    assert router.find("POST", f"{DRIVE}/items/A/versions/1.0/restoreVersion")
    run(lambda: od.delete(DestRef("A", "/a")))
    assert router.find("DELETE", f"{DRIVE}/items/A")
    with pytest.raises(ConnectorError):
        run(lambda: od.delete(DestRef("root", "/")))


# ----- delta ----------------------------------------------------------------------------------


def test_delta_changes_and_cursors() -> None:
    router = Router()
    delta = f"{GRAPH}{DRIVE}/root/delta?token=T2"
    router.on(
        "GET",
        f"{DRIVE}/root/delta",
        ok(
            {
                "value": [
                    {"id": "ROOT", "name": "root", "root": {}},
                    folder_item("F", "Docs", parentReference={"id": "ROOT"}),
                ],
                "@odata.nextLink": f"{GRAPH}{DRIVE}/root/delta?token=P2",
            }
        ),
        ok(
            {
                "value": [
                    file_item("B", "b.txt", parentReference={"id": "F"}),
                    {"id": "GONE", "deleted": {"state": "deleted"}},
                ],
                "@odata.deltaLink": delta,
            }
        ),
    )
    od = connector(router)
    changes = run(lambda: collect(od.changes(None)))
    assert [(c.kind, c.source_id) for c in changes] == [
        ("created", "F"),
        ("created", "B"),
        ("deleted", "GONE"),
    ]
    docs, b, gone = changes
    assert docs.item is not None and docs.item.path == "/Docs" and docs.item.parent_id is None
    assert b.item is not None and b.item.path == "/Docs/b.txt" and b.item.parent_id == "F"
    assert docs.cursor.endswith("token=P2")
    assert b.cursor.endswith("#ocm-skip=1")
    assert gone.cursor == delta and gone.item is None

    # Resuming from the mid-page cursor skips the first entry and fetches without the fragment.
    resumed = run(lambda: collect(od.changes(b.cursor)))
    assert [(c.kind, c.source_id) for c in resumed] == [("deleted", "GONE")]
    assert "#" not in str(router.requests[-1].url)


def test_delta_invalid_and_expired_cursor() -> None:
    router = Router()
    router.on("GET", f"{DRIVE}/root/delta", ok({"error": {"code": "resyncRequired"}}, 410))
    od = connector(router)

    async def drain(cursor: str) -> None:
        await collect(od.changes(cursor))

    for cursor in ("https://evil.example/delta", f"{GRAPH}{DRIVE}/root/delta?token=x"):
        with pytest.raises(ConnectorError) as err:
            asyncio.run(drain(cursor))
        assert err.value.code == "INVALID_CURSOR"
