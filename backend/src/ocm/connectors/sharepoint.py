"""SharePoint Online Storage_Connector over Microsoft Graph v1.0 (Req 3.1).

A SharePoint document library is a Graph drive, so this connector reuses the OneDrive
connector's item operations (paging, ``/content`` redirects, simple and session uploads,
quickXorHash, ``/invite`` and ``createLink``, versions, delta, error mapping, TLS 1.2) and
adds what is specific to SharePoint:

* binding to a site and library: ``site`` is a site id (``host,siteGuid,webGuid``), a
  ``hostname:/server-relative-path`` reference, a hostname (the root site), or a site URL;
  ``library`` is a drive id or a library name (display name or URL segment, from
  ``/sites/{site-id}/drives``), else the site's default library (``/sites/{site-id}/drive``).
  Resolution happens on first use, or explicitly with :meth:`SharePointConnector.prepare`;
* list item fields (library columns): enumeration expands ``listItem($expand=fields)`` and
  exposes user columns in ``ItemMeta.extra`` as ``sp_field:<InternalName>``;
  :meth:`SharePointConnector.write_fields` writes them with ``PATCH listItem/fields``
  (used by the MetadataColumnMapper, Req 3.4);
* site users and site groups in permissions, and SharePoint permission level names;
* SharePoint limits: the 400-character decoded path limit counts the site and library
  path, so :meth:`SharePointConnector.limits` subtracts the library's server-relative path.
"""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses
import json
import re
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from datetime import datetime
from typing import Final
from urllib.parse import quote, unquote, urlsplit

import httpx

from .interface import (
    Change,
    ConnectorError,
    DestRef,
    ItemMeta,
    ItemNotFoundError,
    Permission,
    PermissionResult,
    ProviderLimits,
    Scope,
    TokenSet,
    VersionMeta,
    WriteOptions,
    WriteResult,
)
from .onedrive import (
    DEFAULT_UPLOAD_FRAGMENT,
    GRAPH_URL,
    LOGIN_URL,
    ONEDRIVE_LIMITS,
    Json,
    OneDriveConnector,
    _dict,
    _utcnow,
)

SHAREPOINT_SCOPES: Final = (
    "offline_access",
    "Files.ReadWrite.All",
    "Sites.ReadWrite.All",  # list item fields
    "User.Read",
)
SHAREPOINT_MAX_PATH: Final = 400
"""SharePoint Online limit on the decoded path: site, library, folders and file name."""

SHAREPOINT_LIMITS: Final = dataclasses.replace(ONEDRIVE_LIMITS, max_path_length=SHAREPOINT_MAX_PATH)

FIELD_PREFIX: Final = "sp_field:"
"""``ItemMeta.extra`` key prefix for a list item field (library column)."""
LIST_ITEM_ID_KEY: Final = "sp_list_item_id"
SITE_GROUP_PREFIX: Final = "sitegroup:"
"""Principal prefix for a SharePoint site group, which has no email address."""

_EXPAND_FIELDS: Final = {"$expand": "listItem($expand=fields)"}
# Built-in list columns that are read-only, computed, or carried elsewhere in ItemMeta.
SYSTEM_FIELDS: Final = frozenset(
    {
        "id",
        "ContentType",
        "ContentTypeId",
        "Created",
        "Modified",
        "AuthorLookupId",
        "EditorLookupId",
        "AppAuthorLookupId",
        "AppEditorLookupId",
        "CheckoutUserLookupId",
        "ParentVersionStringLookupId",
        "ParentLeafNameLookupId",
        "FileLeafRef",
        "FileRef",
        "FileDirRef",
        "LinkFilename",
        "LinkFilenameNoMenu",
        "DocIcon",
        "FileSizeDisplay",
        "ItemChildCount",
        "FolderChildCount",
        "Edit",
        "Attachments",
        "ComplianceAssetId",
        "SharedWithUsersLookupId",
        "SharedWithDetails",
    }
)
_FIELD_NAME_RE: Final = re.compile(r"^[A-Za-z][A-Za-z0-9_]{0,254}$")
_HOST_RE: Final = re.compile(
    r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,62}[A-Za-z0-9])?)+$"
)
_SITE_ID_RE: Final = re.compile(r"^[A-Za-z0-9.-]+,[0-9A-Fa-f-]{36},[0-9A-Fa-f-]{36}$")
_ROLE_RANK: Final = {"read": 1, "write": 2, "owner": 3}
# SharePoint permission levels (lower case, without an "sp." prefix) to Graph roles.
# "limited access" is navigation-only and is not a grant.
_PERMISSION_LEVELS: Final = {
    "read": "read",
    "view only": "read",
    "restricted view": "read",
    "write": "write",
    "contribute": "write",
    "edit": "write",
    "design": "write",
    "owner": "owner",
    "full control": "owner",
}


def is_user_field(name: str) -> bool:
    """True for a list column that carries user metadata (not a built-in or hidden field)."""
    return (
        bool(name) and not name.startswith(("@", "_", "MediaService")) and name not in SYSTEM_FIELDS
    )


def _encode_field(value: object) -> str:
    return value if isinstance(value, str) else json.dumps(value, sort_keys=True)


def list_item_fields(meta: ItemMeta) -> dict[str, str]:
    """The list item fields stored in ``meta.extra``: internal name -> encoded value.

    Text values are kept as is; other values (numbers, booleans, choices, lookups) are JSON.
    """
    return {
        key[len(FIELD_PREFIX) :]: value
        for key, value in meta.extra.items()
        if key.startswith(FIELD_PREFIX)
    }


def _claims_email(login: object) -> str | None:
    """Email from a claims login such as ``i:0#.f|membership|ann@contoso.com``."""
    if not isinstance(login, str) or not login:
        return None
    tail = login.rsplit("|", 1)[-1]
    return tail if "@" in tail else None


def _parse_site(site: str) -> str:
    """Graph path (``/sites/...``) for a site id, ``hostname:/path``, hostname, or URL."""
    site = site.strip()
    if _SITE_ID_RE.fullmatch(site):
        return f"/sites/{quote(site, safe=',')}"
    if site.lower().startswith("https://"):
        parts = urlsplit(site)
        host, path = parts.hostname or "", unquote(parts.path)
    elif "://" in site:
        raise ConnectorError("site URL must use https", code="INVALID_REQUEST")
    else:
        host, _, path = site.partition(":")
    path = path.rstrip("/")
    segments = path.split("/")[1:]
    if (
        not _HOST_RE.fullmatch(host)
        or (path and not path.startswith("/"))
        or any(seg in ("", ".", "..") or ":" in seg for seg in segments)
    ):
        raise ConnectorError(f"invalid SharePoint site reference {site!r}", code="INVALID_REQUEST")
    base = f"/sites/{host.lower()}"
    return f"{base}:{quote(path, safe='/')}" if path else base


class SharePointConnector(OneDriveConnector):
    """One SharePoint Online document library through Microsoft Graph v1.0."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str | None = None,
        tenant: str = "organizations",
        site: str | None = None,
        library: str | None = None,
        drive_id: str | None = None,
        site_groups: Mapping[str, str] | None = None,
        app_only: bool = False,
        tokens: TokenSet | None = None,
        owner: str | None = None,
        org_domains: Iterable[str] = (),
        scopes: Iterable[str] = SHAREPOINT_SCOPES,
        upload_fragment_size: int = DEFAULT_UPLOAD_FRAGMENT,
        page_size: int = 200,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
        clock: Callable[[], datetime] = _utcnow,
        graph_url: str = GRAPH_URL,
        login_url: str = LOGIN_URL,
    ) -> None:
        """Bind to ``drive_id``, or to ``library`` (or the default library) of ``site``.

        ``site_groups`` maps a source site group name to a destination principal email
        (an Entra or Microsoft 365 group), used when writing site-group permissions.
        """
        if not drive_id and not site:
            raise ValueError("site or drive_id is required")
        self._site_path = _parse_site(site) if site and not drive_id else None
        super().__init__(
            client_id=client_id,
            client_secret=client_secret,
            tenant=tenant,
            drive_id=drive_id or "unresolved",
            app_only=app_only,
            tokens=tokens,
            owner=owner,
            org_domains=org_domains,
            scopes=scopes,
            upload_fragment_size=upload_fragment_size,
            page_size=page_size,
            transport=transport,
            timeout=timeout,
            clock=clock,
            graph_url=graph_url,
            login_url=login_url,
        )
        self.library = library
        self.drive_id: str | None = drive_id
        self.site_id: str | None = (
            site.strip() if site and not drive_id and _SITE_ID_RE.fullmatch(site.strip()) else None
        )
        self.drive_web_url: str | None = None
        self.site_groups = {k.casefold(): v for k, v in (site_groups or {}).items()}
        self._resolved = False
        self._resolve_lock = asyncio.Lock()

    # ----- site and library resolution ------------------------------------------------

    async def prepare(self) -> None:
        """Resolve the site and library now (otherwise done on first use)."""
        if self._resolved:
            return
        async with self._resolve_lock:
            if not self._resolved:
                await self._resolve()
                self._resolved = True

    async def _resolve(self) -> None:
        select = {"$select": "id,name,webUrl,driveType,sharePointIds"}
        if self._site_path is None:  # bound to a drive id
            drive = await self._get_json(self._drive, params=select)
        else:
            site_id = self.site_id
            if site_id is None:  # resolve hostname:/path to the site id
                site = await self._get_json(self._graph + self._site_path, params={"$select": "id"})
                found = site.get("id")
                if not isinstance(found, str) or not found:
                    raise ConnectorError("site response has no id", code="INVALID_RESPONSE")
                site_id = self.site_id = found
            site_base = f"{self._graph}/sites/{quote(site_id, safe=',')}"
            if self.library is None:
                drive = await self._get_json(f"{site_base}/drive", params=select)
            else:
                drive = await self._find_library(site_base, self.library)
        if drive.get("driveType") not in (None, "documentLibrary"):
            raise ConnectorError(
                f"drive is not a document library: {drive.get('driveType')}",
                code="INVALID_REQUEST",
            )
        drive_id = drive.get("id")
        if not isinstance(drive_id, str) or not drive_id:
            raise ConnectorError("drive response has no id", code="INVALID_RESPONSE")
        self.drive_id = drive_id
        self._drive_base = f"/drives/{quote(drive_id, safe='!')}"
        self._drive = self._graph + self._drive_base
        web_url = drive.get("webUrl")
        self.drive_web_url = web_url if isinstance(web_url, str) else None
        if self.site_id is None:
            sp_site = _dict(drive.get("sharePointIds")).get("siteId")
            self.site_id = sp_site if isinstance(sp_site, str) else None

    async def libraries(self) -> list[Json]:
        """Document libraries of the bound site (``GET /sites/{site-id}/drives``)."""
        await self.prepare()
        if self.site_id is None:
            raise ConnectorError("connector is not bound to a site", code="INVALID_REQUEST")
        url = f"{self._graph}/sites/{quote(self.site_id, safe=',')}/drives"
        return [
            raw
            async for raw in self._paged(url, {"$select": "id,name,webUrl,driveType"})
            if raw.get("driveType") in (None, "documentLibrary")
        ]

    async def _find_library(self, site_base: str, library: str) -> Json:
        wanted = library.casefold()
        url = f"{site_base}/drives"
        async for raw in self._paged(url, {"$select": "id,name,webUrl,driveType"}):
            web_url = raw.get("webUrl")
            segment = (
                unquote(urlsplit(web_url).path.rstrip("/").rsplit("/", 1)[-1])
                if isinstance(web_url, str)
                else ""
            )
            if raw.get("id") == library or wanted in (
                str(raw.get("name", "")).casefold(),
                segment.casefold(),
            ):
                return raw
        raise ItemNotFoundError(f"document library not found: {library!r}")

    # ----- limits ---------------------------------------------------------------------

    def limits(self) -> ProviderLimits:
        """SharePoint limits; the path limit excludes the site and library path once known."""
        if not self.drive_web_url:
            return SHAREPOINT_LIMITS
        prefix = unquote(urlsplit(self.drive_web_url).path).strip("/")
        return dataclasses.replace(
            SHAREPOINT_LIMITS, max_path_length=max(SHAREPOINT_MAX_PATH - len(prefix), 1)
        )

    def _check_name(self, parent: DestRef, name: str) -> None:
        super()._check_name(parent, name)
        if name.startswith("~$"):
            raise ConnectorError(f"invalid name {name!r}", code="INVALID_NAME")
        if parent.path in ("", "/") and name.casefold() == "forms":
            raise ConnectorError("'forms' is reserved at the library root", code="INVALID_NAME")

    # ----- item operations (resolve the library first) --------------------------------

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        await self.prepare()
        async for meta in super().enumerate(scope):
            yield meta

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        await self.prepare()
        async for chunk in super().read(item, chunk_size):
            yield chunk

    async def write(
        self,
        parent: DestRef,
        meta: ItemMeta,
        data: AsyncIterator[bytes],
        opts: WriteOptions,
    ) -> WriteResult:
        await self.prepare()
        return await super().write(parent, meta, data, opts)

    async def delete(self, ref: DestRef) -> None:
        await self.prepare()
        await super().delete(ref)

    async def list_versions(self, item: ItemMeta) -> list[VersionMeta]:
        await self.prepare()
        return await super().list_versions(item)

    async def read_version(
        self, item: ItemMeta, version_id: str, chunk_size: int
    ) -> AsyncIterator[bytes]:
        await self.prepare()
        async for chunk in super().read_version(item, version_id, chunk_size):
            yield chunk

    async def restore_version(self, ref: DestRef, version_id: str) -> None:
        await self.prepare()
        await super().restore_version(ref, version_id)

    async def changes(self, cursor: str | None) -> AsyncIterator[Change]:
        await self.prepare()
        async for change in super().changes(cursor):
            yield change

    # ----- list item fields -----------------------------------------------------------

    def _expand_params(self) -> dict[str, str]:
        return dict(_EXPAND_FIELDS)

    def _to_meta(self, raw: Json, path: str, parent_id: str | None) -> ItemMeta:
        meta = super()._to_meta(raw, path, parent_id)
        list_item = _dict(raw.get("listItem"))
        if not list_item:
            return meta
        extra = dict(meta.extra)
        list_item_id = list_item.get("id")
        if isinstance(list_item_id, str | int):
            extra[LIST_ITEM_ID_KEY] = str(list_item_id)
        for name, value in _dict(list_item.get("fields")).items():
            if is_user_field(name) and value is not None:
                extra[FIELD_PREFIX + name] = _encode_field(value)
        return dataclasses.replace(meta, extra=extra)

    async def _resolved_meta(self, raw: Json) -> ItemMeta:
        if "listItem" not in raw and raw.get("id"):  # delta pages cannot expand listItem
            # If the item was removed since the delta page, keep the delta metadata.
            with contextlib.suppress(ItemNotFoundError):
                raw = await self._get_json(
                    self._item_url(str(raw["id"])), params=self._expand_params()
                )
        return await super()._resolved_meta(raw)

    async def read_fields(self, item: ItemMeta) -> dict[str, str]:
        """Current user fields of an item's list item, encoded as in ``ItemMeta.extra``."""
        await self.prepare()
        raw = await self._get_json(f"{self._item_url(item.source_id)}/listItem/fields")
        return {k: _encode_field(v) for k, v in raw.items() if is_user_field(k) and v is not None}

    async def write_fields(self, ref: DestRef, fields: Mapping[str, object]) -> dict[str, str]:
        """Set library column values on a written item (``PATCH listItem/fields``).

        ``fields`` maps column internal names to JSON values in the column's type (for
        example a string, number, boolean, list of choices, or ``<Name>LookupId``).
        Returns the item's user fields after the update.
        """
        for name in fields:
            if not _FIELD_NAME_RE.fullmatch(name) or not is_user_field(name):
                raise ConnectorError(f"field cannot be written: {name!r}", code="INVALID_FIELD")
        if not fields:
            return {}
        await self.prepare()
        raw = await self._json(
            "PATCH", f"{self._item_url(ref.dest_id)}/listItem/fields", json=dict(fields)
        )
        return {k: _encode_field(v) for k, v in raw.items() if is_user_field(k) and v is not None}

    # ----- permissions ----------------------------------------------------------------

    def _grant_role(self, roles: object) -> str | None:
        if not isinstance(roles, list):
            return None
        known: list[str] = []
        for role in roles:
            if isinstance(role, str):
                level = role.strip().lower().removeprefix("sp.")
                if level in _PERMISSION_LEVELS:
                    known.append(_PERMISSION_LEVELS[level])
        return max(known, key=_ROLE_RANK.__getitem__) if known else None

    def _identity_of(self, identity_set: Json) -> tuple[str, str] | None:
        found = super()._identity_of(identity_set)
        if found is not None:
            principal, principal_type = found
            return _claims_email(principal) or principal, principal_type
        site_user = _dict(identity_set.get("siteUser"))
        raw_email = site_user.get("email")
        email = (
            raw_email
            if isinstance(raw_email, str) and raw_email
            else _claims_email(site_user.get("loginName"))
        )
        if email:
            return email, "user"
        group = _dict(identity_set.get("siteGroup"))
        name = group.get("displayName") or group.get("loginName")
        if isinstance(name, str) and name:
            return SITE_GROUP_PREFIX + name, "group"
        return None

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        """Item permissions; site groups appear as ``sitegroup:<name>`` group principals."""
        await self.prepare()
        return await super().read_permissions(item)

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        """Grant permissions as OneDrive does, translating site groups via ``site_groups``.

        Graph cannot grant item access to a SharePoint site group, so a ``sitegroup:``
        principal is granted to its mapped Entra/Microsoft 365 group email, or recorded as
        ``skipped_unmapped`` when there is no mapping.
        """
        await self.prepare()
        results: list[PermissionResult] = []
        for perm in perms:
            target = perm
            if perm.principal.startswith(SITE_GROUP_PREFIX):
                name = perm.principal[len(SITE_GROUP_PREFIX) :]
                mapped = self.site_groups.get(name.casefold())
                if not mapped:
                    results.append(PermissionResult(perm.principal, perm.role, "skipped_unmapped"))
                    continue
                target = dataclasses.replace(perm, principal=mapped, principal_type="group")
            granted = await super().write_permissions(ref, [target], notify)
            results.extend(dataclasses.replace(r, principal=perm.principal) for r in granted)
        return results
