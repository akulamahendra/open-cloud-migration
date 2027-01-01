"""Microsoft 365 Exchange Online Mail_Connector over Microsoft Graph v1.0 (Req 15.1-15.2).

One mailbox (``user_id``; ``/me`` for delegated tokens without one).

Source side: mail folders (``mailFolders`` and ``childFolders``, breadth-first) as
``ItemType.FOLDER`` items, their messages as ``ItemType.MESSAGE`` items whose Content is the
MIME message (``GET /messages/{id}/$value``), and calendar events and contacts as
``ItemType.FILE`` items with provider-neutral JSON Content (:mod:`ocm.mail.model`).

Destination side, ``write``:

* a folder resolves the well-known folders (``/Inbox``, ``/Sent Items``, ``/Drafts``,
  ``/Junk Email``, ``/Deleted Items``, ``/Archive``) by their well-known names, finds an
  existing child folder by display name, or creates it;
* a message is imported as MIME (``POST /mailFolders/{id}/messages`` with the base64 MIME
  body and ``Content-Type: text/plain``), then patched with ``isRead``, ``categories`` and
  the MAPI extended properties that carry the original received time
  (``PR_MESSAGE_DELIVERY_TIME``, ``SystemTime 0x0E06``), sent time
  (``PR_CLIENT_SUBMIT_TIME``, ``SystemTime 0x0039``) and read flag (``PR_MESSAGE_FLAGS``,
  ``Integer 0x0E07``);
* an event is created with ``POST /events`` using the source iCalUID as ``transactionId``
  (Graph's idempotency key), a contact with ``POST /contacts``.

Authentication: authorization code with refresh tokens, or app-only client credentials
(``Mail.ReadWrite``, ``Calendars.ReadWrite``, ``Contacts.ReadWrite`` application
permissions). Errors map as in :func:`ocm.connectors.onedrive.error_for_response`.
"""

from __future__ import annotations

import base64
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable
from datetime import datetime
from typing import ClassVar, Final
from urllib.parse import quote

import httpx

from ocm.mail.model import (
    EXTRA_CATEGORIES,
    EXTRA_KIND,
    EXTRA_READ,
    EXTRA_RECEIVED_AT,
    EXTRA_SENT_AT,
    CalendarEvent,
    Contact,
    MessageInfo,
    decode_list,
    leaf_meta,
    message_extra,
)

from .graph_auth import LOGIN_URL, GraphOAuth
from .http_api import HttpApi, Json, format_time, graph_error, parse_time, utcnow
from .interface import (
    Capability,
    Connector,
    ConnectorError,
    ConnectorKind,
    DestRef,
    ItemMeta,
    ItemNotFoundError,
    ItemType,
    Permission,
    PermissionResult,
    ProviderLimits,
    Scope,
    TokenSet,
    WriteOptions,
    WriteResult,
)

GRAPH_URL: Final = "https://graph.microsoft.com/v1.0"
DELEGATED_SCOPES: Final = (
    "offline_access",
    "Mail.ReadWrite",
    "Calendars.ReadWrite",
    "Contacts.ReadWrite",
)
PR_MESSAGE_DELIVERY_TIME: Final = "SystemTime 0x0E06"
PR_CLIENT_SUBMIT_TIME: Final = "SystemTime 0x0039"
PR_MESSAGE_FLAGS: Final = "Integer 0x0E07"
MSGFLAG_READ: Final = 0x1
MAX_MESSAGE_SIZE: Final = 150 * 1024 * 1024
MESSAGE_SELECT: Final = (
    "id,internetMessageId,from,toRecipients,ccRecipients,sentDateTime,receivedDateTime,"
    "isRead,categories,createdDateTime,lastModifiedDateTime"
)
WELL_KNOWN_FOLDERS: Final = {
    "/inbox": "inbox",
    "/sent items": "sentitems",
    "/drafts": "drafts",
    "/junk email": "junkemail",
    "/deleted items": "deleteditems",
    "/archive": "archive",
}
EXCHANGE_LIMITS: Final = ProviderLimits(
    max_path_length=1024, max_name_length=255, max_file_size=MAX_MESSAGE_SIZE
)


def _address(recipient: object) -> str | None:
    if not isinstance(recipient, dict):
        return None
    email = (recipient.get("emailAddress") or {}).get("address")
    return str(email).lower() if email else None


def _addresses(values: object) -> tuple[str, ...]:
    if not isinstance(values, list):
        return ()
    return tuple(a for a in (_address(v) for v in values) if a)


def _odata(value: str) -> str:
    return value.replace("'", "''")


async def _collect(data: AsyncIterator[bytes]) -> bytes:
    parts: list[bytes] = []
    size = 0
    async for chunk in data:
        size += len(chunk)
        if size > MAX_MESSAGE_SIZE:
            raise ConnectorError("message exceeds the provider limit", code="FILE_TOO_LARGE")
        parts.append(chunk)
    return b"".join(parts)


def _graph_time(raw: object) -> tuple[str, str]:
    if not isinstance(raw, dict):
        return "", "UTC"
    return str(raw.get("dateTime", "")), str(raw.get("timeZone") or "UTC")


class ExchangeConnector(GraphOAuth, Connector):
    """One Exchange Online mailbox with its default calendar and contacts."""

    kind: ClassVar[ConnectorKind] = "mail"
    capabilities: frozenset[Capability] = frozenset({Capability.TIMESTAMPS})

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str | None = None,
        tenant: str = "organizations",
        user_id: str | None = None,
        app_only: bool = False,
        tokens: TokenSet | None = None,
        scopes: Iterable[str] = DELEGATED_SCOPES,
        include_calendar: bool = True,
        include_contacts: bool = True,
        page_size: int = 100,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
        clock: Callable[[], datetime] = utcnow,
        graph_url: str = GRAPH_URL,
        login_url: str = LOGIN_URL,
    ) -> None:
        if not 1 <= page_size <= 999:
            raise ValueError("page_size must be in [1, 999]")
        self.client_id = client_id
        self._client_secret = client_secret
        self.tenant = tenant
        self.app_only = app_only
        self.scopes = tuple(scopes)
        self.include_calendar = include_calendar
        self.include_contacts = include_contacts
        self._page = page_size
        self._login = login_url.rstrip("/")
        self._graph = graph_url.rstrip("/")
        self._base = (
            f"{self._graph}/users/{quote(user_id, safe='@')}" if user_id else f"{self._graph}/me"
        )
        self.user_id = user_id
        self._api = HttpApi(
            error_mapper=graph_error,
            tokens=tokens,
            transport=transport,
            timeout=timeout,
            clock=clock,
        )

    @property
    def tokens(self) -> TokenSet | None:
        return self._api.tokens

    async def aclose(self) -> None:
        await self._api.aclose()

    def limits(self) -> ProviderLimits:
        return EXCHANGE_LIMITS

    # ----- enumerate --------------------------------------------------------------------

    async def _paged(self, url: str, params: dict[str, str]) -> AsyncIterator[Json]:
        next_url: str | None = url
        query: dict[str, str] | None = params
        while next_url:
            if not next_url.startswith(self._graph):
                raise ConnectorError("nextLink outside Graph", code="PROVIDER_ERROR")
            body = await self._api.json("GET", next_url, params=query)
            for value in body.get("value") or ():
                if isinstance(value, dict):
                    yield value
            link = body.get("@odata.nextLink")
            next_url, query = (str(link), None) if link else (None, None)

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        queue: deque[tuple[str, str]] = deque()
        top = {"$top": str(self._page)}
        if scope.root_ids:
            for root in scope.root_ids:
                raw = await self._api.json(
                    "GET", f"{self._base}/mailFolders/{quote(root, safe='')}"
                )
                meta = self._folder_meta(raw, "/")
                yield meta
                queue.append((meta.source_id, meta.path))
        else:
            async for raw in self._paged(f"{self._base}/mailFolders", top):
                meta = self._folder_meta(raw, "/")
                yield meta
                queue.append((meta.source_id, meta.path))
        while queue:
            folder_id, path = queue.popleft()
            folder_url = f"{self._base}/mailFolders/{quote(folder_id, safe='')}"
            params = {**top, "$select": MESSAGE_SELECT}
            if scope.modified_since is not None:
                params["$filter"] = f"lastModifiedDateTime ge {format_time(scope.modified_since)}"
            async for raw in self._paged(f"{folder_url}/messages", params):
                yield self._message_meta(raw, path)
            async for raw in self._paged(f"{folder_url}/childFolders", top):
                meta = self._folder_meta(raw, path)
                yield meta
                queue.append((meta.source_id, meta.path))
        if self.include_calendar and not scope.root_ids:
            async for raw in self._paged(
                f"{self._base}/events",
                {**top, "$select": "id,iCalUId,createdDateTime,lastModifiedDateTime"},
            ):
                event_id = str(raw["id"])
                yield leaf_meta(
                    "event",
                    f"event:{event_id}",
                    f"{event_id}.json",
                    str(raw.get("iCalUId") or event_id),
                    created_at=parse_time(raw.get("createdDateTime")),
                    modified_at=parse_time(raw.get("lastModifiedDateTime")),
                    owner=self.user_id,
                )
        if self.include_contacts and not scope.root_ids:
            async for raw in self._paged(
                f"{self._base}/contacts",
                {**top, "$select": "id,createdDateTime,lastModifiedDateTime"},
            ):
                contact_id = str(raw["id"])
                yield leaf_meta(
                    "contact",
                    f"contact:{contact_id}",
                    f"{contact_id}.json",
                    contact_id,
                    created_at=parse_time(raw.get("createdDateTime")),
                    modified_at=parse_time(raw.get("lastModifiedDateTime")),
                    owner=self.user_id,
                )

    @staticmethod
    def _folder_meta(raw: Json, parent_path: str) -> ItemMeta:
        name = str(raw.get("displayName") or raw["id"])
        return ItemMeta(
            source_id=str(raw["id"]),
            name=name,
            path=parent_path.rstrip("/") + "/" + name,
            type=ItemType.FOLDER,
            parent_id=str(raw["parentFolderId"]) if raw.get("parentFolderId") else None,
            extra={EXTRA_KIND: "folder"},
        )

    def _message_meta(self, raw: Json, folder: str) -> ItemMeta:
        message_id = str(raw["id"])
        received = parse_time(raw.get("receivedDateTime"))
        info = MessageInfo(
            message_id=raw.get("internetMessageId") or None,
            sender=_address(raw.get("from")),
            recipients=_addresses(raw.get("toRecipients")),
            cc=_addresses(raw.get("ccRecipients")),
            sent_at=parse_time(raw.get("sentDateTime")),
            received_at=received,
            read=bool(raw.get("isRead", True)),
            folder=folder,
            categories=tuple(str(c) for c in raw.get("categories") or ()),
        )
        return ItemMeta(
            source_id=message_id,
            name=f"{message_id}.eml",
            path=f"{folder.rstrip('/')}/{message_id}.eml",
            type=ItemType.MESSAGE,
            mime_type="message/rfc822",
            created_at=received,
            modified_at=parse_time(raw.get("lastModifiedDateTime")) or received,
            owner=self.user_id,
            extra=message_extra(info),
        )

    # ----- read -------------------------------------------------------------------------

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        kind = item.extra.get(EXTRA_KIND)
        if kind in ("event", "contact"):
            data = await self._document(item, kind)
            for start in range(0, len(data), chunk_size):
                yield data[start : start + chunk_size]
            return
        if item.type is not ItemType.MESSAGE:
            raise ConnectorError("folders have no Content", code="INVALID_REQUEST")
        url = f"{self._base}/messages/{quote(item.source_id, safe='')}/$value"
        async for chunk in self._api.download(url, chunk_size):
            yield chunk

    async def _document(self, item: ItemMeta, kind: str) -> bytes:
        if kind == "event":
            event_id = quote(item.source_id.removeprefix("event:"), safe="")
            raw = await self._api.json("GET", f"{self._base}/events/{event_id}")
            start, tz = _graph_time(raw.get("start"))
            end, _ = _graph_time(raw.get("end"))
            organizer = _address(raw.get("organizer"))
            return CalendarEvent(
                uid=str(raw.get("iCalUId") or raw.get("id", "")),
                summary=str(raw.get("subject", "")),
                start=start,
                end=end,
                time_zone=tz,
                all_day=bool(raw.get("isAllDay", False)),
                location=str((raw.get("location") or {}).get("displayName", "")),
                description=str((raw.get("body") or {}).get("content", "")),
                organizer=organizer,
                attendees=_addresses(raw.get("attendees")),
            ).to_json()
        contact_id = quote(item.source_id.removeprefix("contact:"), safe="")
        raw = await self._api.json("GET", f"{self._base}/contacts/{contact_id}")
        return Contact(
            uid=str(raw.get("id", "")),
            display_name=str(raw.get("displayName", "")),
            given_name=str(raw.get("givenName", "") or ""),
            family_name=str(raw.get("surname", "") or ""),
            emails=tuple(
                str(e["address"]) for e in raw.get("emailAddresses") or () if e.get("address")
            ),
            phones=tuple(
                str(p)
                for p in (raw.get("businessPhones") or [])
                + ([raw["mobilePhone"]] if raw.get("mobilePhone") else [])
            ),
            organization=str(raw.get("companyName", "") or ""),
            title=str(raw.get("jobTitle", "") or ""),
        ).to_json()

    # ----- write ------------------------------------------------------------------------

    async def write(
        self,
        parent: DestRef,
        meta: ItemMeta,
        data: AsyncIterator[bytes],
        opts: WriteOptions,
    ) -> WriteResult:
        if meta.type is ItemType.FOLDER:
            async for _ in data:
                pass
            return await self._write_folder(parent, meta.name)
        body = await _collect(data)
        kind = meta.extra.get(EXTRA_KIND)
        if kind == "event":
            return await self._write_event(body)
        if kind == "contact":
            return await self._write_contact(body)
        if meta.type is not ItemType.MESSAGE:
            raise ConnectorError("unsupported item type for Exchange", code="INVALID_REQUEST")
        return await self._write_message(parent, meta, body, opts)

    async def _write_folder(self, parent: DestRef, name: str) -> WriteResult:
        path = parent.path.rstrip("/") + "/" + name.strip()
        well_known = WELL_KNOWN_FOLDERS.get(path.casefold()) if not parent.dest_id else None
        if well_known is not None:
            raw = await self._api.json("GET", f"{self._base}/mailFolders/{well_known}")
            return WriteResult(DestRef(str(raw["id"]), path), "skipped")
        if parent.dest_id:
            url = f"{self._base}/mailFolders/{quote(parent.dest_id, safe='')}/childFolders"
        else:
            url = f"{self._base}/mailFolders"
        found = await self._api.json(
            "GET", url, params={"$filter": f"displayName eq '{_odata(name.strip())}'"}
        )
        for raw in found.get("value") or ():
            return WriteResult(DestRef(str(raw["id"]), path), "skipped")
        raw = await self._api.json("POST", url, json={"displayName": name.strip()})
        return WriteResult(DestRef(str(raw["id"]), path), "created")

    async def _write_message(
        self, parent: DestRef, meta: ItemMeta, body: bytes, opts: WriteOptions
    ) -> WriteResult:
        if not parent.dest_id:
            raise ConnectorError("messages need a destination folder", code="INVALID_REQUEST")
        folder = quote(parent.dest_id, safe="")
        created = await self._api.json(
            "POST",
            f"{self._base}/mailFolders/{folder}/messages",
            content=base64.b64encode(body),
            headers={"Content-Type": "text/plain"},
        )
        message_id = str(created["id"])
        read = meta.extra.get(EXTRA_READ, "true") != "false"
        props: list[Json] = [{"id": PR_MESSAGE_FLAGS, "value": str(MSGFLAG_READ if read else 0)}]
        if opts.preserve_timestamps:
            for prop, key in (
                (PR_MESSAGE_DELIVERY_TIME, EXTRA_RECEIVED_AT),
                (PR_CLIENT_SUBMIT_TIME, EXTRA_SENT_AT),
            ):
                value = meta.extra.get(key)
                if value:
                    props.append({"id": prop, "value": format_time(datetime.fromisoformat(value))})
        patch: Json = {"isRead": read, "singleValueExtendedProperties": props}
        categories = list(decode_list(meta.extra.get(EXTRA_CATEGORIES)))
        if categories:
            patch["categories"] = categories
        await self._api.json(
            "PATCH", f"{self._base}/messages/{quote(message_id, safe='')}", json=patch
        )
        path = parent.path.rstrip("/") + f"/{message_id}.eml"
        return WriteResult(DestRef(message_id, path), "created", size=len(body))

    async def _write_event(self, body: bytes) -> WriteResult:
        event = CalendarEvent.from_json(body)
        start, end = event.start, event.end
        if event.all_day:
            start, end = f"{start[:10]}T00:00:00", f"{end[:10]}T00:00:00"
        payload: Json = {
            "subject": event.summary,
            "body": {"contentType": "text", "content": event.description},
            "start": {"dateTime": start, "timeZone": event.time_zone},
            "end": {"dateTime": end, "timeZone": event.time_zone},
            "location": {"displayName": event.location},
            "isAllDay": event.all_day,
            "attendees": [
                {"emailAddress": {"address": a}, "type": "required"} for a in event.attendees
            ],
            "transactionId": event.uid[:255],
        }
        raw = await self._api.json("POST", f"{self._base}/events", json=payload)
        event_id = str(raw["id"])
        return WriteResult(DestRef(f"event:{event_id}", f"/Calendar/{event_id}"), "created")

    async def _write_contact(self, body: bytes) -> WriteResult:
        contact = Contact.from_json(body)
        payload: Json = {
            "givenName": contact.given_name,
            "surname": contact.family_name,
            "displayName": contact.display_name
            or " ".join(p for p in (contact.given_name, contact.family_name) if p),
            "emailAddresses": [
                {"address": e, "name": contact.display_name} for e in contact.emails
            ],
            "businessPhones": list(contact.phones),
            "companyName": contact.organization,
            "jobTitle": contact.title,
        }
        raw = await self._api.json("POST", f"{self._base}/contacts", json=payload)
        contact_id = str(raw["id"])
        return WriteResult(DestRef(f"contact:{contact_id}", f"/Contacts/{contact_id}"), "created")

    # ----- permissions and delete -------------------------------------------------------

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        return []

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        return []

    async def delete(self, ref: DestRef) -> None:
        dest = ref.dest_id
        if dest.startswith("event:"):
            url = f"{self._base}/events/{quote(dest.removeprefix('event:'), safe='')}"
        elif dest.startswith("contact:"):
            url = f"{self._base}/contacts/{quote(dest.removeprefix('contact:'), safe='')}"
        elif ref.path.endswith(".eml"):
            url = f"{self._base}/messages/{quote(dest, safe='')}"
        else:
            url = f"{self._base}/mailFolders/{quote(dest, safe='')}"
        try:
            await self._api.request("DELETE", url)
        except ItemNotFoundError:
            return
