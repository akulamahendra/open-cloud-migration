# Fake OAuth tokens are test data, not credentials.
"""Directory listings of the built-in connectors (Capability.DIRECTORY, Req 5.1).

Each provider API is simulated with ``httpx.MockTransport``: a route table of canned pages
keyed by method and path. The tests check the requests (endpoint, paging, headers) and the
DirectoryEntry values parsed from the responses.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from typing import Any

import httpx
import pytest

from ocm.connectors.box import BoxConnector
from ocm.connectors.dropbox import DropboxConnector
from ocm.connectors.egnyte import EgnyteConnector
from ocm.connectors.google_drive import GoogleDriveConnector
from ocm.connectors.interface import (
    Capability,
    CapabilityNotSupportedError,
    Connector,
    DirectoryEntry,
    TokenSet,
)
from ocm.connectors.onedrive import OneDriveConnector
from ocm.connectors.sharefile import ShareFileConnector
from ocm.connectors.sharepoint import SharePointConnector

TOKENS = TokenSet("access-token", "refresh-token")
Json = dict[str, Any]


class Api:
    """Serves queued JSON pages per ``(method, path)`` and records every request."""

    def __init__(self, routes: dict[tuple[str, str], list[Json]]) -> None:
        self.routes = {key: list(pages) for key, pages in routes.items()}
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        pages = self.routes.get((request.method, request.url.path))
        if not pages:
            return httpx.Response(404, json={"error": "not found"})
        return httpx.Response(200, json=pages.pop(0))

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)

    def params(self, index: int) -> dict[str, str]:
        return dict(self.requests[index].url.params)

    def body(self, index: int) -> Json:
        body = json.loads(self.requests[index].content)
        assert isinstance(body, dict)
        return body


def collect(make: Callable[[], AsyncIterator[DirectoryEntry]]) -> list[DirectoryEntry]:
    async def main() -> list[DirectoryEntry]:
        return [e async for e in make()]

    return asyncio.run(main())


def close(connector: Connector) -> None:
    aclose = getattr(connector, "aclose", None)
    if aclose is not None:
        asyncio.run(aclose())


# ----- Microsoft Graph (OneDrive and SharePoint) -----------------------------------------

GRAPH = "https://graph.microsoft.com/v1.0"


def graph_routes() -> dict[tuple[str, str], list[Json]]:
    return {
        ("GET", "/v1.0/users"): [
            {
                "value": [
                    {
                        "id": "u1",
                        "mail": "Ann@Contoso.com",
                        "userPrincipalName": "ann@contoso.onmicrosoft.com",
                        "displayName": "Ann",
                        "accountEnabled": True,
                        "userType": "Member",
                    }
                ],
                "@odata.nextLink": f"{GRAPH}/users?$skiptoken=abc",
            },
            {
                "value": [
                    {
                        "id": "u2",
                        "mail": None,
                        "userPrincipalName": "bob@contoso.com",
                        "accountEnabled": False,
                    },
                    {"mail": "noid@contoso.com"},
                ]
            },
        ],
        ("GET", "/v1.0/groups"): [
            {
                "value": [
                    {"id": "g1", "mail": "team@contoso.com", "displayName": "Team"},
                    {"id": "g2", "mail": None, "displayName": "Security"},
                ]
            }
        ],
    }


@pytest.mark.parametrize("cls", [OneDriveConnector, SharePointConnector])
def test_graph_lists_users_and_groups(cls: type[OneDriveConnector]) -> None:
    api = Api(graph_routes())
    kwargs: dict[str, Any] = {"drive_id": "b!drive"} if cls is SharePointConnector else {}
    conn = cls(client_id="app", tokens=TOKENS, transport=api.transport, **kwargs)
    try:
        assert conn.supports(Capability.DIRECTORY)
        users = collect(conn.list_users)
        groups = collect(conn.list_groups)
    finally:
        close(conn)
    assert users == [
        DirectoryEntry("u1", "user", "Ann@Contoso.com", "Ann", True, {"user_type": "Member"}),
        DirectoryEntry("u2", "user", "bob@contoso.com", None, False),
    ]
    assert groups == [
        DirectoryEntry("g1", "group", "team@contoso.com", "Team"),
        DirectoryEntry("g2", "group", None, "Security"),
    ]
    first = api.params(0)
    assert first["$top"] == "200" and "accountEnabled" in first["$select"]
    assert api.requests[1].url.params["$skiptoken"] == "abc"
    assert all(r.headers["Authorization"] == "Bearer access-token" for r in api.requests)


# ----- Google Workspace Admin SDK --------------------------------------------------------


def test_google_lists_workspace_users_and_groups() -> None:
    api = Api(
        {
            ("GET", "/admin/directory/v1/users"): [
                {
                    "users": [
                        {"id": "1", "primaryEmail": "ann@corp.com", "name": {"fullName": "Ann"}},
                        {"id": "2", "primaryEmail": "old@corp.com", "suspended": True},
                    ],
                    "nextPageToken": "p2",
                },
                {"users": [{"id": "3", "primaryEmail": "arch@corp.com", "archived": True}]},
            ],
            ("GET", "/admin/directory/v1/groups"): [
                {"groups": [{"id": "g", "email": "eng@corp.com", "name": "Engineering"}]}
            ],
        }
    )
    http = httpx.AsyncClient(transport=api.transport)
    conn = GoogleDriveConnector(client_id="app", tokens=TOKENS, http=http)
    try:
        users = collect(conn.list_users)
        groups = collect(conn.list_groups)
    finally:
        asyncio.run(http.aclose())
    assert users == [
        DirectoryEntry("1", "user", "ann@corp.com", "Ann", True),
        DirectoryEntry("2", "user", "old@corp.com", None, False),
        DirectoryEntry("3", "user", "arch@corp.com", None, False),
    ]
    assert groups == [DirectoryEntry("g", "group", "eng@corp.com", "Engineering")]
    assert api.requests[0].url.host == "admin.googleapis.com"
    assert api.params(0)["customer"] == "my_customer"
    assert api.params(1)["pageToken"] == "p2"


# ----- Dropbox team ---------------------------------------------------------------------


def dropbox_member(member_id: str, email: str, status: str) -> Json:
    return {
        "profile": {
            "team_member_id": member_id,
            "email": email,
            "name": {"display_name": email.split("@")[0]},
            "status": {".tag": status},
        }
    }


def test_dropbox_lists_team_members_and_groups_as_the_team() -> None:
    api = Api(
        {
            ("POST", "/2/team/members/list_v2"): [
                {
                    "members": [dropbox_member("dbmid:1", "ann@corp.com", "active")],
                    "cursor": "c1",
                    "has_more": True,
                }
            ],
            ("POST", "/2/team/members/list/continue_v2"): [
                {
                    "members": [dropbox_member("dbmid:2", "bob@corp.com", "suspended")],
                    "cursor": "c2",
                    "has_more": False,
                }
            ],
            ("POST", "/2/team/groups/list"): [
                {"groups": [{"group_id": "g:1", "group_name": "Sales"}], "has_more": False}
            ],
        }
    )
    conn = DropboxConnector(
        client_id="app", tokens=TOKENS, select_admin="dbmid:admin", transport=api.transport
    )
    try:
        assert conn.supports(Capability.DIRECTORY)
        users = collect(conn.list_users)
        groups = collect(conn.list_groups)
    finally:
        close(conn)
    assert users == [
        DirectoryEntry("dbmid:1", "user", "ann@corp.com", "ann", True, {"status": "active"}),
        DirectoryEntry("dbmid:2", "user", "bob@corp.com", "bob", False, {"status": "suspended"}),
    ]
    assert groups == [DirectoryEntry("g:1", "group", None, "Sales")]
    assert api.body(1) == {"cursor": "c1"}
    for request in api.requests:
        assert "Dropbox-API-Select-Admin" not in request.headers
        assert "Dropbox-API-Path-Root" not in request.headers


def test_dropbox_user_token_has_no_directory() -> None:
    conn = DropboxConnector(client_id="app", tokens=TOKENS)
    try:
        assert not conn.supports(Capability.DIRECTORY)
        with pytest.raises(CapabilityNotSupportedError):
            collect(conn.list_users)
    finally:
        close(conn)
    assert Capability.DIRECTORY not in DropboxConnector.capabilities


# ----- Box --------------------------------------------------------------------------------


def test_box_lists_enterprise_users_and_groups_without_as_user() -> None:
    api = Api(
        {
            ("GET", "/2.0/users"): [
                {
                    "total_count": 2,
                    "entries": [
                        {"id": "11", "login": "ann@corp.com", "name": "Ann", "status": "active"}
                    ],
                },
                {
                    "total_count": 2,
                    "entries": [{"id": "12", "login": "bob@corp.com", "status": "inactive"}],
                },
            ],
            ("GET", "/2.0/groups"): [
                {"total_count": 1, "entries": [{"id": "77", "name": "Legal"}]}
            ],
        }
    )
    conn = BoxConnector(client_id="app", tokens=TOKENS, as_user="99", transport=api.transport)
    try:
        users = collect(conn.list_users)
        groups = collect(conn.list_groups)
    finally:
        close(conn)
    assert users == [
        DirectoryEntry("11", "user", "ann@corp.com", "Ann", True, {"status": "active"}),
        DirectoryEntry("12", "user", "bob@corp.com", None, False, {"status": "inactive"}),
    ]
    assert groups == [DirectoryEntry("77", "group", None, "Legal")]
    assert api.params(0)["user_type"] == "managed"
    assert api.params(1)["offset"] == "1"
    assert all("As-User" not in r.headers for r in api.requests)


# ----- Egnyte -----------------------------------------------------------------------------


def test_egnyte_lists_scim_users_and_groups() -> None:
    api = Api(
        {
            ("GET", "/pubapi/v2/users"): [
                {
                    "totalResults": 2,
                    "resources": [
                        {
                            "id": 5,
                            "userName": "ann",
                            "email": "ann@corp.com",
                            "name": {"formatted": "Ann Lee"},
                            "active": True,
                            "userType": "power",
                        }
                    ],
                },
                {
                    "totalResults": 2,
                    "resources": [
                        {"id": 6, "userName": "bob", "email": "bob@corp.com", "active": False}
                    ],
                },
            ],
            ("GET", "/pubapi/v2/groups"): [
                {"totalResults": 1, "resources": [{"id": "g-1", "displayName": "Finance"}]}
            ],
        }
    )
    conn = EgnyteConnector(domain="corp", client_id="app", tokens=TOKENS, transport=api.transport)
    try:
        users = collect(conn.list_users)
        groups = collect(conn.list_groups)
    finally:
        close(conn)
    assert users == [
        DirectoryEntry(
            "5", "user", "ann@corp.com", "Ann Lee", True, {"username": "ann", "user_type": "power"}
        ),
        DirectoryEntry("6", "user", "bob@corp.com", "bob", False, {"username": "bob"}),
    ]
    assert groups == [DirectoryEntry("g-1", "group", None, "Finance")]
    assert (api.params(0)["startIndex"], api.params(1)["startIndex"]) == ("1", "2")


# ----- ShareFile --------------------------------------------------------------------------


def test_sharefile_lists_employees_and_groups() -> None:
    api = Api(
        {
            ("GET", "/sf/v3/Accounts/Employees"): [
                {"value": [{"Id": "a1", "Email": "ann@corp.com", "FullName": "Ann Lee"}]},
                {"value": []},
            ],
            ("GET", "/sf/v3/Groups"): [{"value": [{"Id": "g1", "Name": "Ops"}]}, {"value": []}],
        }
    )
    conn = ShareFileConnector(
        client_id="app", subdomain="corp", tokens=TOKENS, page_size=1, transport=api.transport
    )
    try:
        users = collect(conn.list_users)
        groups = collect(conn.list_groups)
    finally:
        close(conn)
    assert users == [DirectoryEntry("a1", "user", "ann@corp.com", "Ann Lee", True)]
    assert groups == [DirectoryEntry("g1", "group", None, "Ops")]
    assert (api.params(0)["$skip"], api.params(1)["$skip"]) == ("0", "1")
