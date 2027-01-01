"""Unit tests for the SharePoint Online connector against httpx.MockTransport (Req 3.1).

No network: a small in-test router plays Microsoft Graph. Item operations shared with
OneDrive are covered in test_onedrive_connector.py; these tests cover site and library
resolution, list item fields, site-group permissions, and SharePoint limits.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import Any

import httpx
import pytest

from ocm.connectors import (
    ConnectorError,
    DestRef,
    ItemMeta,
    ItemNotFoundError,
    ItemType,
    Permission,
    Scope,
    TokenSet,
    WriteOptions,
)
from ocm.connectors.sharepoint import (
    FIELD_PREFIX,
    LIST_ITEM_ID_KEY,
    SHAREPOINT_LIMITS,
    SITE_GROUP_PREFIX,
    SharePointConnector,
    list_item_fields,
)

HOST = "contoso.sharepoint.com"
SITE_ID = f"{HOST},11111111-1111-1111-1111-111111111111,22222222-2222-2222-2222-222222222222"
SITE = f"/v1.0/sites/{SITE_ID}"
DRIVE_ID = "b!lib"
DRIVE = f"/v1.0/drives/{DRIVE_ID}"
LIB_URL = f"https://{HOST}/sites/Marketing/Shared%20Documents"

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
    """Routes (method, path) to responses and records every request."""

    def __init__(self) -> None:
        self.routes: dict[tuple[str, str], list[Handler]] = {}
        self.requests: list[httpx.Request] = []

    def on(self, method: str, path: str, *responses: httpx.Response | Handler) -> None:
        queue = self.routes.setdefault((method, path), [])
        for r in responses:
            queue.append(_constant(r) if isinstance(r, httpx.Response) else r)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        queue = self.routes.get((request.method, request.url.path))
        if not queue:
            return httpx.Response(404, json={"error": {"code": "itemNotFound"}})
        handler = queue[0] if len(queue) == 1 else queue.pop(0)
        return handler(request)

    def find(self, method: str, path: str) -> list[httpx.Request]:
        return [r for r in self.requests if r.method == method and r.url.path == path]


def ok(body: dict[str, Any], status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=body)


def library(drive_id: str = DRIVE_ID, name: str = "Documents", url: str = LIB_URL) -> Any:
    return {"id": drive_id, "name": name, "webUrl": url, "driveType": "documentLibrary"}


def site_router() -> Router:
    router = Router()
    router.on("GET", f"/v1.0/sites/{HOST}:/sites/Marketing", ok({"id": SITE_ID}))
    router.on(
        "GET",
        f"{SITE}/drives",
        ok(
            {
                "value": [
                    library("b!other", "Archive", f"https://{HOST}/sites/Marketing/Archive"),
                    library(),
                ]
            }
        ),
    )
    return router


def connector(router: Router, **kwargs: Any) -> SharePointConnector:
    kwargs.setdefault("site", f"{HOST}:/sites/Marketing")
    return SharePointConnector(
        client_id="cid",
        tokens=TokenSet("access-1", "refresh-1"),
        transport=httpx.MockTransport(router),
        **kwargs,
    )


def sp_file(item_id: str, name: str, fields: dict[str, Any] | None = None) -> dict[str, Any]:
    raw: dict[str, Any] = {
        "id": item_id,
        "name": name,
        "size": 3,
        "file": {"mimeType": "text/plain", "hashes": {"quickXorHash": f"qx-{item_id}"}},
    }
    if fields is not None:
        raw["listItem"] = {"id": "7", "fields": fields}
    return raw


async def collect[T](it: AsyncIterator[T]) -> list[T]:
    return [x async for x in it]


async def stream(*chunks: bytes) -> AsyncIterator[bytes]:
    for chunk in chunks:
        yield chunk


# ----- site and library resolution ------------------------------------------------------


def test_resolves_site_by_path_and_library_by_url_segment() -> None:
    router = site_router()
    router.on("GET", f"{DRIVE}/items/root/children", ok({"value": []}))
    sp = connector(router, library="Shared Documents")

    items = run(lambda: collect(sp.enumerate(Scope())))

    assert items == []
    assert sp.site_id == SITE_ID
    assert sp.drive_id == DRIVE_ID
    assert router.find("GET", f"{DRIVE}/items/root/children")
    assert all(r.headers["Authorization"] == "Bearer access-1" for r in router.requests)


def test_library_matches_display_name_case_insensitively() -> None:
    router = site_router()
    sp = connector(router, library="documents")
    run(sp.prepare)
    assert sp.drive_id == DRIVE_ID


def test_default_library_when_no_library_given() -> None:
    router = Router()
    router.on("GET", f"/v1.0/sites/{HOST}", ok({"id": SITE_ID}))
    router.on("GET", f"{SITE}/drive", ok(library()))
    sp = connector(router, site=f"https://{HOST}/")
    run(sp.prepare)
    assert sp.drive_id == DRIVE_ID


def test_site_id_and_drive_id_forms() -> None:
    router = Router()
    router.on("GET", f"{SITE}/drive", ok(library()))
    sp = connector(router, site=SITE_ID)
    run(sp.prepare)
    assert sp.drive_id == DRIVE_ID

    router2 = Router()
    router2.on("GET", DRIVE, ok(library() | {"sharePointIds": {"siteId": "sid"}}))
    sp2 = connector(router2, site=None, drive_id=DRIVE_ID)
    run(sp2.prepare)
    assert sp2.site_id == "sid"
    assert sp2.drive_web_url == LIB_URL


def test_missing_library_raises_not_found() -> None:
    sp = connector(site_router(), library="Nope")
    with pytest.raises(ItemNotFoundError):
        run(sp.prepare)


def test_non_library_drive_is_rejected() -> None:
    router = Router()
    router.on("GET", DRIVE, ok(library() | {"driveType": "business"}))
    sp = connector(router, site=None, drive_id=DRIVE_ID)
    with pytest.raises(ConnectorError) as err:
        run(sp.prepare)
    assert err.value.code == "INVALID_REQUEST"


@pytest.mark.parametrize(
    "site",
    [
        "contoso.sharepoint.com:/sites/../admin",
        "contoso.sharepoint.com:sites/x",
        "http://contoso.sharepoint.com/sites/x",
        "not a host",
        "contoso.sharepoint.com:/sites/a:b",
    ],
)
def test_invalid_site_reference(site: str) -> None:
    with pytest.raises(ConnectorError):
        connector(Router(), site=site)


def test_site_or_drive_required() -> None:
    with pytest.raises(ValueError, match="site or drive_id"):
        SharePointConnector(client_id="cid")


def test_libraries_lists_document_libraries() -> None:
    router = Router()
    router.on("GET", f"/v1.0/sites/{HOST}:/sites/Marketing", ok({"id": SITE_ID}))
    router.on("GET", f"{SITE}/drive", ok(library()))
    router.on(
        "GET",
        f"{SITE}/drives",
        ok({"value": [library(), {"id": "b!x", "name": "x", "driveType": "business"}]}),
    )
    sp = connector(router)
    libs = run(sp.libraries)
    assert [lib["id"] for lib in libs] == [DRIVE_ID]


# ----- limits -----------------------------------------------------------------------


def test_limits_subtract_site_and_library_path() -> None:
    sp = connector(site_router(), library="Documents")
    assert sp.limits() == SHAREPOINT_LIMITS
    assert SHAREPOINT_LIMITS.max_path_length == 400
    run(sp.prepare)
    prefix = "sites/Marketing/Shared Documents"
    assert sp.limits().max_path_length == 400 - len(prefix)


def test_write_rejects_sharepoint_names_and_long_paths() -> None:
    router = site_router()
    sp = connector(router, library="Documents")
    run(sp.prepare)
    root = DestRef("root", "/")
    limit = sp.limits().max_path_length

    def meta(name: str) -> ItemMeta:
        return ItemMeta(source_id="s", name=name, path=f"/{name}", type=ItemType.FILE)

    for name, code in (
        ("~$report.docx", "INVALID_NAME"),
        ("Forms", "INVALID_NAME"),
        ("a_vti_b", "INVALID_NAME"),
        ("a" * 200, "PATH_TOO_LONG"),
    ):
        parent = DestRef("deep", "/" + "d" * (limit - 150)) if code == "PATH_TOO_LONG" else root
        with pytest.raises(ConnectorError) as err:
            asyncio.run(sp.write(parent, meta(name), stream(b"x"), WriteOptions()))
        assert err.value.code == code
    assert len(router.requests) == 2  # only the site and library lookups were sent
    assert not router.find("PUT", f"{DRIVE}/items/root:/Forms:/content")


# ----- item operations and list item fields ------------------------------------------


def test_enumerate_exposes_user_fields_with_expand() -> None:
    router = site_router()
    fields = {
        "@odata.etag": '"1"',
        "id": "7",
        "Title": "Q1 plan",
        "Department": "Finance",
        "Budget": 1200.5,
        "Approved": True,
        "Tags": ["a", "b"],
        "OwnerLookupId": "12",
        "AuthorLookupId": "3",
        "Created": "2024-01-01T00:00:00Z",
        "FileLeafRef": "plan.txt",
        "_UIVersionString": "1.0",
        "MediaServiceImageTags": [],
        "Empty": None,
    }
    router.on(
        "GET",
        f"{DRIVE}/items/root/children",
        ok(
            {
                "value": [
                    sp_file("f1", "plan.txt", fields),
                    {
                        "id": "d1",
                        "name": "Sub",
                        "folder": {},
                        "listItem": {"id": "8", "fields": {"Department": "HR"}},
                    },
                ]
            }
        ),
    )
    router.on("GET", f"{DRIVE}/items/d1/children", ok({"value": []}))
    sp = connector(router, library="Documents")

    items = run(lambda: collect(sp.enumerate(Scope())))

    assert [i.path for i in items] == ["/plan.txt", "/Sub"]
    assert list_item_fields(items[0]) == {
        "Title": "Q1 plan",
        "Department": "Finance",
        "Budget": "1200.5",
        "Approved": "true",
        "Tags": '["a", "b"]',
        "OwnerLookupId": "12",
    }
    assert items[0].extra[LIST_ITEM_ID_KEY] == "7"
    assert items[0].hash == "qx-f1"
    assert list_item_fields(items[1]) == {"Department": "HR"}
    for path in (f"{DRIVE}/items/root/children", f"{DRIVE}/items/d1/children"):
        (request,) = router.find("GET", path)
        assert request.url.params["$expand"] == "listItem($expand=fields)"


def test_write_fields_patches_list_item() -> None:
    router = site_router()

    def patch(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        return ok({"@odata.etag": '"2"', "id": "7", **body, "Modified": "2024-01-01"})

    router.on("PATCH", f"{DRIVE}/items/f1/listItem/fields", patch)
    sp = connector(router, library="Documents")

    result = run(lambda: sp.write_fields(DestRef("f1", "/a.txt"), {"Department": "Ops", "N": 2}))

    (request,) = router.find("PATCH", f"{DRIVE}/items/f1/listItem/fields")
    assert json.loads(request.content) == {"Department": "Ops", "N": 2}
    assert result == {"Department": "Ops", "N": "2"}


@pytest.mark.parametrize("name", ["Created", "FileLeafRef", "_Hidden", "bad name", "@odata.x"])
def test_write_fields_rejects_system_and_invalid_names(name: str) -> None:
    router = site_router()
    sp = connector(router, library="Documents")
    with pytest.raises(ConnectorError) as err:
        run(lambda: sp.write_fields(DestRef("f1", "/a"), {name: "x"}))
    assert err.value.code == "INVALID_FIELD"
    assert not router.requests


def test_read_fields() -> None:
    router = site_router()
    router.on(
        "GET",
        f"{DRIVE}/items/f1/listItem/fields",
        ok({"id": "7", "Department": "Ops", "Created": "x", "Score": 3}),
    )
    sp = connector(router, library="Documents")
    meta = ItemMeta(source_id="f1", name="a", path="/a", type=ItemType.FILE)
    assert run(lambda: sp.read_fields(meta)) == {"Department": "Ops", "Score": "3"}


def test_simple_upload_and_read_use_resolved_library() -> None:
    router = site_router()
    router.on("GET", f"{DRIVE}/items/root:/a.txt:", ok({}, 404))
    router.on("PUT", f"{DRIVE}/items/root:/a.txt:/content", ok(sp_file("n1", "a.txt"), 201))
    router.on("GET", f"{DRIVE}/items/n1/content", httpx.Response(200, content=b"abc"))
    sp = connector(router, library="Documents")
    meta = ItemMeta(source_id="s", name="a.txt", path="/a.txt", type=ItemType.FILE, size=3)

    result = run(lambda: sp.write(DestRef("root", "/"), meta, stream(b"abc"), WriteOptions()))
    data = run(lambda: collect(sp.read(ItemMeta("n1", "a.txt", "/a.txt", ItemType.FILE), 2)))

    assert result.action == "created"
    assert result.ref == DestRef("n1", "/a.txt")
    assert result.hash == "qx-n1"
    assert b"".join(data) == b"abc"


def test_delta_change_fetches_list_item_fields() -> None:
    router = site_router()
    router.on(
        "GET",
        f"{DRIVE}/root/delta",
        ok(
            {
                "value": [
                    {"id": "r", "name": "root", "root": {}},
                    sp_file("f1", "a.txt")
                    | {"parentReference": {"id": "r", "path": "/drive/root:"}},
                ],
                "@odata.deltaLink": f"https://graph.microsoft.com{DRIVE}/root/delta?token=t",
            }
        ),
    )
    router.on(
        "GET",
        f"{DRIVE}/items/f1",
        ok(
            sp_file("f1", "a.txt", {"Department": "Ops"})
            | {"parentReference": {"id": "r", "path": "/drive/root:"}}
        ),
    )
    sp = connector(router, library="Documents")

    (change,) = run(lambda: collect(sp.changes(None)))

    assert change.item is not None
    assert change.item.path == "/a.txt"
    assert change.item.extra[FIELD_PREFIX + "Department"] == "Ops"


# ----- permissions --------------------------------------------------------------------


def test_read_permissions_maps_site_groups_users_and_levels() -> None:
    router = site_router()
    router.on(
        "GET",
        f"{DRIVE}/items/f1/permissions",
        ok(
            {
                "value": [
                    {
                        "id": "p1",
                        "roles": ["sp.full control"],
                        "grantedToV2": {
                            "siteGroup": {"displayName": "Marketing Owners", "id": "3"}
                        },
                        "inheritedFrom": {"id": "root"},
                    },
                    {
                        "id": "p2",
                        "roles": ["write"],
                        "grantedToV2": {
                            "siteUser": {"loginName": "i:0#.f|membership|ann@contoso.com"}
                        },
                    },
                    {
                        "id": "p3",
                        "roles": ["read"],
                        "grantedToV2": {"user": {"email": "i:0#.f|membership|bob@ext.com"}},
                    },
                    {
                        "id": "p4",
                        "roles": ["sp.limited access"],
                        "grantedToV2": {"siteGroup": {"displayName": "Visitors"}},
                    },
                ]
            }
        ),
    )
    sp = connector(router, library="Documents", org_domains=["contoso.com"])
    meta = ItemMeta(source_id="f1", name="a", path="/a", type=ItemType.FILE)

    perms = run(lambda: sp.read_permissions(meta))

    assert perms == [
        Permission(f"{SITE_GROUP_PREFIX}Marketing Owners", "owner", "group", inherited=True),
        Permission("ann@contoso.com", "write", "user"),
        Permission("bob@ext.com", "read", "user", external=True),
    ]


def test_write_permissions_translates_site_groups() -> None:
    router = site_router()
    invited: list[Any] = []

    def invite(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        invited.append(body)
        return ok({"value": [{"id": f"g{len(invited)}"}]})

    router.on("POST", f"{DRIVE}/items/f1/invite", invite)
    sp = connector(
        router, library="Documents", site_groups={"marketing members": "mkt@contoso.com"}
    )
    perms = [
        Permission(f"{SITE_GROUP_PREFIX}Marketing Members", "write", "group"),
        Permission(f"{SITE_GROUP_PREFIX}Unknown", "read", "group"),
        Permission("ann@contoso.com", "read"),
    ]

    results = run(lambda: sp.write_permissions(DestRef("f1", "/a"), perms, notify=False))

    assert [(r.principal, r.outcome, r.applied_id) for r in results] == [
        (f"{SITE_GROUP_PREFIX}Marketing Members", "applied", "g1"),
        (f"{SITE_GROUP_PREFIX}Unknown", "skipped_unmapped", None),
        ("ann@contoso.com", "applied", "g2"),
    ]
    assert [b["recipients"] for b in invited] == [
        [{"email": "mkt@contoso.com"}],
        [{"email": "ann@contoso.com"}],
    ]
    assert all(b["sendInvitation"] is False for b in invited)
