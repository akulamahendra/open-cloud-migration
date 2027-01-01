"""Google Workspace and Microsoft Graph readers and admin actions for the SaaS_Manager.

Discovery (Req 17.1) and license assignments with sign-in activity (Req 17.2):

* Microsoft Graph v1.0: ``servicePrincipals`` (apps; ``preferredSingleSignOnMode`` of
  ``saml``, ``oidc`` or ``password`` marks an SSO app), ``oauth2PermissionGrants`` (OAuth
  grants per client service principal, with scopes and consenting users),
  ``subscribedSkus`` (SKU part numbers), and ``users`` with ``assignedLicenses`` and
  ``signInActivity`` (the latest of interactive, non-interactive and successful sign-in).
* Google Workspace: Directory API ``users`` (``lastLoginTime``) and per-user ``tokens``
  (OAuth grants), the Reports API ``saml`` activity (apps users signed in to through
  Google SSO), and the License Manager API per product (``Google-Apps`` by default).

Offboarding actions (Req 17.4): Graph ``assignLicense`` with ``removeLicenses`` and
``PATCH /users/{id}`` with ``accountEnabled=false``; Google License Manager ``DELETE`` per
assignment and Directory ``PUT /users/{key}`` with ``suspended=true``.

Readers use a bearer access token with the admin scopes; obtaining and refreshing it is the
caller's job (see :mod:`ocm.saas.tasks`). Every request goes through an injectable httpx
transport, so the integration tests replay recorded cassettes.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Final, Protocol
from urllib.parse import quote

import httpx

from ocm.db.saas import SaaSAppSource, SaaSProvider

__all__ = [
    "GOOGLE_ADMIN_URL",
    "GOOGLE_LICENSING_URL",
    "GRAPH_URL",
    "DiscoveredApp",
    "GoogleSaaSReader",
    "GraphSaaSReader",
    "LicenseAssignment",
    "LicenseRef",
    "SaaSAdmin",
    "SaaSApiError",
    "SaaSInventory",
    "parse_time",
]

GRAPH_URL: Final = "https://graph.microsoft.com/v1.0"
GOOGLE_ADMIN_URL: Final = "https://admin.googleapis.com"
GOOGLE_LICENSING_URL: Final = "https://licensing.googleapis.com/apps/licensing/v1"
SSO_MODES: Final = frozenset({"saml", "oidc", "password"})
_GOOGLE_NEVER: Final = datetime(1970, 1, 1, tzinfo=UTC)
TIMEOUT: Final = httpx.Timeout(30.0)

Json = dict[str, Any]


class SaaSApiError(Exception):
    """A provider call failed; carries the HTTP status (no response body, no token)."""

    def __init__(self, status: int, method: str, url: str) -> None:
        super().__init__(f"{method} {url} returned {status}")
        self.status = status


@dataclass(frozen=True, slots=True)
class DiscoveredApp:
    app_id: str
    name: str
    source: SaaSAppSource
    users: int = 0
    scopes: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class LicenseAssignment:
    user: str
    sku: str
    sku_name: str | None
    last_sign_in: datetime | None
    product_id: str | None = None


@dataclass(frozen=True, slots=True)
class LicenseRef:
    sku: str
    product_id: str | None = None


@dataclass(slots=True)
class SaaSInventory:
    provider: SaaSProvider
    apps: list[DiscoveredApp] = field(default_factory=list)
    licenses: list[LicenseAssignment] = field(default_factory=list)


class SaaSAdmin(Protocol):
    provider: SaaSProvider

    async def read(self) -> SaaSInventory: ...

    async def remove_licenses(self, user: str, licenses: Sequence[LicenseRef]) -> None: ...

    async def suspend(self, user: str) -> None: ...

    async def aclose(self) -> None: ...


def parse_time(value: object) -> datetime | None:
    """ISO 8601 (``Z`` or offset) to an aware datetime; ``None`` for missing or invalid."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _latest(*values: datetime | None) -> datetime | None:
    present = [v for v in values if v is not None]
    return max(present) if present else None


def _segment(value: str) -> str:
    return quote(value, safe="@")


class _Http:
    def __init__(self, token: str, transport: httpx.AsyncBaseTransport | None) -> None:
        self._client = httpx.AsyncClient(
            transport=transport,
            timeout=TIMEOUT,
            headers={"Authorization": f"Bearer {token}"},
            follow_redirects=False,
        )

    async def request(
        self, method: str, url: str, *, params: dict[str, str] | None = None, json: Any = None
    ) -> Json:
        response = await self._client.request(method, url, params=params, json=json)
        if response.status_code >= 300:
            raise SaaSApiError(response.status_code, method, url)
        if not response.content:
            return {}
        body = response.json()
        return body if isinstance(body, dict) else {}

    async def aclose(self) -> None:
        await self._client.aclose()


# ----- Microsoft Graph ------------------------------------------------------------------


class GraphSaaSReader:
    provider = SaaSProvider.MICROSOFT

    def __init__(
        self,
        access_token: str,
        *,
        base_url: str = GRAPH_URL,
        page_size: int = 999,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._http = _Http(access_token, transport)
        self._base = base_url.rstrip("/")
        self._top = str(page_size)

    async def _paged(self, path: str, params: dict[str, str]) -> AsyncIterator[Json]:
        url: str | None = f"{self._base}{path}"
        query: dict[str, str] | None = params
        while url is not None:
            page = await self._http.request("GET", url, params=query)
            for row in page.get("value") or []:
                if isinstance(row, dict):
                    yield row
            next_link = page.get("@odata.nextLink")
            url, query = (next_link, None) if isinstance(next_link, str) else (None, None)

    async def read(self) -> SaaSInventory:
        principals: dict[str, Json] = {}
        apps: list[DiscoveredApp] = []
        async for sp in self._paged(
            "/servicePrincipals",
            {"$select": "id,appId,displayName,preferredSingleSignOnMode", "$top": self._top},
        ):
            principals[str(sp.get("id"))] = sp
            if str(sp.get("preferredSingleSignOnMode") or "").lower() in SSO_MODES:
                apps.append(
                    DiscoveredApp(
                        str(sp.get("appId") or sp.get("id")),
                        str(sp.get("displayName") or sp.get("appId")),
                        SaaSAppSource.SSO,
                    )
                )
        users: list[Json] = [
            u
            async for u in self._paged(
                "/users",
                {
                    "$select": "id,userPrincipalName,assignedLicenses,signInActivity",
                    "$top": self._top,
                },
            )
        ]
        grants: dict[str, tuple[set[str], set[str], bool]] = {}
        async for grant in self._paged("/oauth2PermissionGrants", {"$top": self._top}):
            client = str(grant.get("clientId", ""))
            scopes, principals_seen, everyone = grants.get(client, (set(), set(), False))
            scopes.update(str(grant.get("scope") or "").split())
            if grant.get("consentType") == "AllPrincipals":
                everyone = True
            elif grant.get("principalId"):
                principals_seen.add(str(grant["principalId"]))
            grants[client] = (scopes, principals_seen, everyone)
        for client, (scopes, principals_seen, everyone) in sorted(grants.items()):
            sp = principals.get(client, {})
            apps.append(
                DiscoveredApp(
                    str(sp.get("appId") or client),
                    str(sp.get("displayName") or sp.get("appId") or client),
                    SaaSAppSource.OAUTH_GRANT,
                    users=len(users) if everyone else len(principals_seen),
                    scopes=tuple(sorted(scopes)),
                )
            )
        skus = await self._http.request("GET", f"{self._base}/subscribedSkus")
        sku_names = {
            str(s.get("skuId")): str(s.get("skuPartNumber"))
            for s in skus.get("value") or []
            if isinstance(s, dict)
        }
        licenses: list[LicenseAssignment] = []
        for user in users:
            upn = str(user.get("userPrincipalName") or user.get("id") or "").lower()
            activity = user.get("signInActivity") or {}
            last = _latest(
                parse_time(activity.get("lastSignInDateTime")),
                parse_time(activity.get("lastNonInteractiveSignInDateTime")),
                parse_time(activity.get("lastSuccessfulSignInDateTime")),
            )
            for assigned in user.get("assignedLicenses") or []:
                sku = str(assigned.get("skuId"))
                licenses.append(LicenseAssignment(upn, sku, sku_names.get(sku), last))
        return SaaSInventory(self.provider, apps, licenses)

    async def remove_licenses(self, user: str, licenses: Sequence[LicenseRef]) -> None:
        if not licenses:
            return
        await self._http.request(
            "POST",
            f"{self._base}/users/{_segment(user)}/assignLicense",
            json={"addLicenses": [], "removeLicenses": [lic.sku for lic in licenses]},
        )

    async def suspend(self, user: str) -> None:
        await self._http.request(
            "PATCH", f"{self._base}/users/{_segment(user)}", json={"accountEnabled": False}
        )

    async def aclose(self) -> None:
        await self._http.aclose()


# ----- Google Workspace -----------------------------------------------------------------


class GoogleSaaSReader:
    provider = SaaSProvider.GOOGLE

    def __init__(
        self,
        access_token: str,
        *,
        customer_id: str,
        customer: str = "my_customer",
        products: Sequence[str] = ("Google-Apps",),
        admin_url: str = GOOGLE_ADMIN_URL,
        licensing_url: str = GOOGLE_LICENSING_URL,
        page_size: int = 500,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._http = _Http(access_token, transport)
        self._customer = customer
        self._customer_id = customer_id  # License Manager takes the primary domain or id
        self._products = tuple(products)
        self._admin = admin_url.rstrip("/")
        self._licensing = licensing_url.rstrip("/")
        self._size = str(page_size)

    async def _paged(self, url: str, params: dict[str, str], key: str) -> AsyncIterator[Json]:
        token: str | None = None
        while True:
            query = dict(params) if token is None else {**params, "pageToken": token}
            page = await self._http.request("GET", url, params=query)
            for row in page.get(key) or []:
                if isinstance(row, dict):
                    yield row
            nxt = page.get("nextPageToken")
            if not isinstance(nxt, str) or not nxt:
                return
            token = nxt

    async def read(self) -> SaaSInventory:
        directory = f"{self._admin}/admin/directory/v1"
        last_login: dict[str, datetime | None] = {}
        async for user in self._paged(
            f"{directory}/users",
            {"customer": self._customer, "maxResults": self._size, "projection": "basic"},
            "users",
        ):
            email = str(user.get("primaryEmail", "")).lower()
            login = parse_time(user.get("lastLoginTime"))
            last_login[email] = None if login is None or login <= _GOOGLE_NEVER else login
        grants: dict[str, tuple[str, set[str], set[str]]] = {}
        for email in last_login:
            tokens = await self._http.request("GET", f"{directory}/users/{_segment(email)}/tokens")
            for item in tokens.get("items") or []:
                client = str(item.get("clientId", ""))
                name, scopes, holders = grants.get(
                    client, (str(item.get("displayText") or client), set(), set())
                )
                scopes.update(str(s) for s in item.get("scopes") or [])
                holders.add(email)
                grants[client] = (name, scopes, holders)
        apps = [
            DiscoveredApp(
                client, name, SaaSAppSource.OAUTH_GRANT, len(holders), tuple(sorted(scopes))
            )
            for client, (name, scopes, holders) in sorted(grants.items())
        ]
        sso: dict[str, set[str]] = {}
        async for activity in self._paged(
            f"{self._admin}/admin/reports/v1/activity/users/all/applications/saml",
            {"maxResults": "1000"},
            "items",
        ):
            actor = str((activity.get("actor") or {}).get("email", "")).lower()
            for event in activity.get("events") or []:
                for param in event.get("parameters") or []:
                    if param.get("name") == "application_name" and param.get("value"):
                        sso.setdefault(str(param["value"]), set()).add(actor)
        apps += [
            DiscoveredApp(name, name, SaaSAppSource.SSO, len(actors))
            for name, actors in sorted(sso.items())
        ]
        licenses: list[LicenseAssignment] = []
        for product in self._products:
            async for row in self._paged(
                f"{self._licensing}/product/{_segment(product)}/users",
                {"customerId": self._customer_id, "maxResults": "1000"},
                "items",
            ):
                email = str(row.get("userId", "")).lower()
                licenses.append(
                    LicenseAssignment(
                        email,
                        str(row.get("skuId")),
                        str(row["skuName"]) if row.get("skuName") else None,
                        last_login.get(email),
                        str(row.get("productId") or product),
                    )
                )
        return SaaSInventory(self.provider, apps, licenses)

    async def remove_licenses(self, user: str, licenses: Sequence[LicenseRef]) -> None:
        for lic in licenses:
            product = lic.product_id or self._products[0]
            await self._http.request(
                "DELETE",
                f"{self._licensing}/product/{_segment(product)}/sku/{_segment(lic.sku)}"
                f"/user/{_segment(user)}",
            )

    async def suspend(self, user: str) -> None:
        await self._http.request(
            "PUT",
            f"{self._admin}/admin/directory/v1/users/{_segment(user)}",
            json={"suspended": True},
        )

    async def aclose(self) -> None:
        await self._http.aclose()
