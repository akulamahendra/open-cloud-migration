"""Gmail / Google Workspace Mail_Connector: Gmail API, Calendar API, People API (Req 15.1-15.2).

Source side, one mailbox (``user_id``, default ``me``):

* user labels -> ``ItemType.FOLDER`` items (``extra["labels"]`` holds the label name);
* messages -> ``ItemType.MESSAGE`` items whose Content is the raw RFC 822 message
  (``messages.get?format=raw``), with Message-ID, sender, recipients, the ``Date`` header,
  the received time (``internalDate``), read state (no ``UNREAD`` label) and label names in
  ``extra`` (see :mod:`ocm.mail.model`);
* calendar events of the primary calendar and the user's contacts (People API
  ``connections``) -> ``ItemType.FILE`` items with provider-neutral JSON Content.

Destination side, ``write``:

* a folder creates (or finds) the label named by the folder path, ``A/B`` for ``/A/B``;
  the well-known folders (``/Inbox``, ``/Sent Items``, ...) map to Gmail system labels and
  ``/Archive`` to "no label";
* a message is imported with ``messages.import`` (``internalDateSource=dateHeader``, so
  Gmail shows the original date; ``neverMarkSpam=true``) carrying the parent label, the
  categories as extra labels and ``UNREAD`` when the source message was unread. Messages up
  to 5 MiB use a multipart upload, larger ones a resumable upload session;
* an event is written with ``events.import`` (keeps its iCalUID), a contact with
  ``people.createContact``.

Errors map as in :func:`ocm.connectors.http_api.google_error`.
"""

from __future__ import annotations

import base64
import json
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import ClassVar, Final
from urllib.parse import quote, urlencode

import httpx

from ocm.mail.labels import ARCHIVE_FOLDER, SYSTEM_FOLDERS
from ocm.mail.model import (
    EXTRA_CATEGORIES,
    EXTRA_KIND,
    EXTRA_LABELS,
    EXTRA_READ,
    CalendarEvent,
    Contact,
    MessageInfo,
    addresses,
    decode_list,
    encode_list,
    header_time,
    leaf_meta,
    message_extra,
)

from .http_api import HttpApi, Json, google_error, parse_time, utcnow
from .interface import (
    AuthContext,
    AuthRefreshError,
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

GMAIL_URL: Final = "https://gmail.googleapis.com/gmail/v1"
GMAIL_UPLOAD_URL: Final = "https://gmail.googleapis.com/upload/gmail/v1"
CALENDAR_URL: Final = "https://www.googleapis.com/calendar/v3"
PEOPLE_URL: Final = "https://people.googleapis.com/v1"
TOKEN_URL: Final = "https://oauth2.googleapis.com/token"  # noqa: S105 - an endpoint
AUTH_URL: Final = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_SCOPES: Final = (
    "https://www.googleapis.com/auth/gmail.modify",
    "https://www.googleapis.com/auth/calendar",
    "https://www.googleapis.com/auth/contacts",
)
PERSON_FIELDS: Final = "names,emailAddresses,phoneNumbers,organizations"
MULTIPART_LIMIT: Final = 5 * 1024 * 1024
MAX_MESSAGE_SIZE: Final = 150 * 1024 * 1024
GMAIL_LIMITS: Final = ProviderLimits(
    max_path_length=1024,
    max_name_length=225,
    max_file_size=MAX_MESSAGE_SIZE,
    simple_upload_limit=MULTIPART_LIMIT,
)
_FOLDER_TO_SYSTEM: Final = {v.casefold(): k for k, v in SYSTEM_FOLDERS.items()}
_ITEM_PREFIX: Final = {"event": "event:", "contact": "contact:"}


def _headers(payload: Json) -> dict[str, str]:
    out: dict[str, str] = {}
    for header in payload.get("headers") or ():
        if isinstance(header, dict) and isinstance(header.get("name"), str):
            out.setdefault(header["name"].lower(), str(header.get("value", "")))
    return out


def _ms_time(value: object) -> datetime | None:
    if isinstance(value, str | int) and str(value).isdigit():
        return datetime.fromtimestamp(int(value) / 1000, UTC)
    return None


def _event_time(raw: Json) -> tuple[str, str, bool]:
    if raw.get("date"):
        return str(raw["date"]), "UTC", True
    return str(raw.get("dateTime", "")), str(raw.get("timeZone") or "UTC"), False


async def _collect(data: AsyncIterator[bytes], limit: int) -> bytes:
    parts: list[bytes] = []
    size = 0
    async for chunk in data:
        size += len(chunk)
        if size > limit:
            raise ConnectorError("message exceeds the provider limit", code="FILE_TOO_LARGE")
        parts.append(chunk)
    return b"".join(parts)


class GmailConnector(Connector):
    """One Gmail mailbox with its primary calendar and contacts."""

    kind: ClassVar[ConnectorKind] = "mail"
    capabilities: frozenset[Capability] = frozenset({Capability.TIMESTAMPS})

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str | None = None,
        user_id: str = "me",
        tokens: TokenSet | None = None,
        scopes: Iterable[str] = DEFAULT_SCOPES,
        include_calendar: bool = True,
        include_contacts: bool = True,
        page_size: int = 100,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
        clock: Callable[[], datetime] = utcnow,
        boundary: Callable[[], str] | None = None,
    ) -> None:
        if not 1 <= page_size <= 500:
            raise ValueError("page_size must be in [1, 500]")
        self.client_id = client_id
        self._client_secret = client_secret
        self.user_id = user_id
        self.scopes = tuple(scopes)
        self.include_calendar = include_calendar
        self.include_contacts = include_contacts
        self._page = page_size
        self._api = HttpApi(
            error_mapper=google_error,
            tokens=tokens,
            transport=transport,
            timeout=timeout,
            clock=clock,
        )
        self._boundary = boundary or (lambda: f"ocm-{uuid.uuid4().hex}")
        user = quote(user_id, safe="@")
        self._gmail = f"{GMAIL_URL}/users/{user}"
        self._upload = f"{GMAIL_UPLOAD_URL}/users/{user}"
        self._labels: dict[str, str] | None = None  # casefolded name -> id

    @property
    def tokens(self) -> TokenSet | None:
        return self._api.tokens

    async def aclose(self) -> None:
        await self._api.aclose()

    def limits(self) -> ProviderLimits:
        return GMAIL_LIMITS

    # ----- OAuth ------------------------------------------------------------------------

    def authorization_url(self, redirect_uri: str, state: str) -> str:
        params = {
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "response_type": "code",
            "scope": " ".join(self.scopes),
            "access_type": "offline",
            "prompt": "consent",
            "state": state,
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    def _client_form(self) -> dict[str, str]:
        form = {"client_id": self.client_id}
        if self._client_secret:
            form["client_secret"] = self._client_secret
        return form

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        if not ctx.authorization_code or not ctx.redirect_uri:
            raise ConnectorError("authorization code and redirect_uri required", code="AUTH_FAILED")
        form = {
            "grant_type": "authorization_code",
            "code": ctx.authorization_code,
            "redirect_uri": ctx.redirect_uri,
            **self._client_form(),
        }
        return await self._api.token_request(TOKEN_URL, form, refreshing=False)

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        if not tokens.refresh_token:
            raise AuthRefreshError("no refresh token")
        self._api.tokens = tokens
        form = {
            "grant_type": "refresh_token",
            "refresh_token": tokens.refresh_token,
            **self._client_form(),
        }
        return await self._api.token_request(TOKEN_URL, form, refreshing=True)

    # ----- enumerate --------------------------------------------------------------------

    async def _label_map(self) -> dict[str, Json]:
        body = await self._api.json("GET", f"{self._gmail}/labels")
        labels = {str(lbl["id"]): lbl for lbl in body.get("labels") or () if "id" in lbl}
        self._labels = {str(lbl.get("name", "")).casefold(): i for i, lbl in labels.items()}
        return labels

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        labels = await self._label_map()
        names = {i: str(lbl.get("name", i)) for i, lbl in labels.items()}
        for label_id, label in labels.items():
            if label.get("type") != "user":
                continue
            name = names[label_id]
            yield ItemMeta(
                source_id=f"label:{label_id}",
                name=name.rsplit("/", 1)[-1],
                path="/" + name.strip("/"),
                type=ItemType.FOLDER,
                extra={EXTRA_KIND: "folder", EXTRA_LABELS: encode_list([name])},
            )
        params: dict[str, str] = {"maxResults": str(self._page)}
        if scope.modified_since is not None:
            params["q"] = f"after:{int(scope.modified_since.timestamp())}"
        roots: list[str | None] = [r.removeprefix("label:") for r in scope.root_ids] or [None]
        seen: set[str] = set()
        for root in roots:
            query = dict(params)
            if root is not None:
                query["labelIds"] = root
            async for message_id in self._message_ids(query):
                if message_id in seen:
                    continue
                seen.add(message_id)
                raw = await self._api.json(
                    "GET", f"{self._gmail}/messages/{message_id}", params={"format": "metadata"}
                )
                yield self._message_meta(raw, names)
        if self.include_calendar:
            async for meta in self._events(scope):
                yield meta
        if self.include_contacts:
            async for meta in self._contacts():
                yield meta

    async def _message_ids(self, params: dict[str, str]) -> AsyncIterator[str]:
        token: str | None = None
        while True:
            query = dict(params) | ({"pageToken": token} if token else {})
            body = await self._api.json("GET", f"{self._gmail}/messages", params=query)
            for entry in body.get("messages") or ():
                if isinstance(entry, dict) and entry.get("id"):
                    yield str(entry["id"])
            token = body.get("nextPageToken")
            if not token:
                return

    def _message_meta(self, raw: Json, names: Mapping[str, str]) -> ItemMeta:
        message_id = str(raw["id"])
        headers = _headers(raw.get("payload") or {})
        label_ids = [str(x) for x in raw.get("labelIds") or ()]
        received = _ms_time(raw.get("internalDate"))
        senders = addresses([headers.get("from")])
        info = MessageInfo(
            message_id=headers.get("message-id") or None,
            sender=senders[0] if senders else None,
            recipients=addresses([headers.get("to")]),
            cc=addresses([headers.get("cc")]),
            sent_at=header_time(headers.get("date")),
            received_at=received,
            read="UNREAD" not in label_ids,
            labels=tuple(names.get(i, i) for i in label_ids if i != "UNREAD"),
        )
        return ItemMeta(
            source_id=message_id,
            name=f"{message_id}.eml",
            path=f"/Messages/{message_id}.eml",
            type=ItemType.MESSAGE,
            size=int(raw.get("sizeEstimate") or 0),
            mime_type="message/rfc822",
            created_at=received,
            modified_at=received,
            owner=self.user_id,
            extra=message_extra(info),
        )

    async def _events(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        url = f"{CALENDAR_URL}/calendars/primary/events"
        token: str | None = None
        while True:
            params = {"maxResults": str(self._page)}
            if scope.modified_since is not None:
                params["updatedMin"] = scope.modified_since.astimezone(UTC).isoformat()
            if token:
                params["pageToken"] = token
            body = await self._api.json("GET", url, params=params)
            for raw in body.get("items") or ():
                if raw.get("status") == "cancelled":
                    continue
                event_id = str(raw["id"])
                yield leaf_meta(
                    "event",
                    f"event:{event_id}",
                    f"{event_id}.json",
                    str(raw.get("iCalUID") or event_id),
                    created_at=parse_time(raw.get("created")),
                    modified_at=parse_time(raw.get("updated")),
                    owner=self.user_id,
                )
            token = body.get("nextPageToken")
            if not token:
                return

    async def _contacts(self) -> AsyncIterator[ItemMeta]:
        url = f"{PEOPLE_URL}/people/me/connections"
        token: str | None = None
        while True:
            params = {"personFields": PERSON_FIELDS, "pageSize": str(self._page)}
            if token:
                params["pageToken"] = token
            body = await self._api.json("GET", url, params=params)
            for raw in body.get("connections") or ():
                resource = str(raw["resourceName"])
                yield leaf_meta(
                    "contact",
                    f"contact:{resource}",
                    resource.rsplit("/", 1)[-1] + ".json",
                    resource,
                    owner=self.user_id,
                )
            token = body.get("nextPageToken")
            if not token:
                return

    # ----- read -------------------------------------------------------------------------

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        data = await self._content(item)
        for start in range(0, len(data), chunk_size):
            yield data[start : start + chunk_size]

    async def _content(self, item: ItemMeta) -> bytes:
        kind = item.extra.get(EXTRA_KIND)
        if kind == "event":
            event_id = item.source_id.removeprefix(_ITEM_PREFIX["event"])
            raw = await self._api.json(
                "GET", f"{CALENDAR_URL}/calendars/primary/events/{quote(event_id, safe='')}"
            )
            return self._to_event(raw).to_json()
        if kind == "contact":
            resource = item.source_id.removeprefix(_ITEM_PREFIX["contact"])
            raw = await self._api.json(
                "GET", f"{PEOPLE_URL}/{resource}", params={"personFields": PERSON_FIELDS}
            )
            return self._to_contact(raw).to_json()
        if item.type is not ItemType.MESSAGE:
            raise ConnectorError("folders have no Content", code="INVALID_REQUEST")
        body = await self._api.json(
            "GET",
            f"{self._gmail}/messages/{quote(item.source_id, safe='')}",
            params={"format": "raw"},
        )
        encoded = body.get("raw")
        if not isinstance(encoded, str):
            raise ConnectorError("message has no raw content", code="PROVIDER_ERROR")
        return base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4))

    @staticmethod
    def _to_event(raw: Json) -> CalendarEvent:
        start, tz, all_day = _event_time(raw.get("start") or {})
        end, _, _ = _event_time(raw.get("end") or {})
        organizer = (raw.get("organizer") or {}).get("email")
        return CalendarEvent(
            uid=str(raw.get("iCalUID") or raw.get("id", "")),
            summary=str(raw.get("summary", "")),
            start=start,
            end=end,
            time_zone=tz,
            all_day=all_day,
            location=str(raw.get("location", "")),
            description=str(raw.get("description", "")),
            organizer=str(organizer) if organizer else None,
            attendees=tuple(str(a["email"]) for a in raw.get("attendees") or () if a.get("email")),
        )

    @staticmethod
    def _to_contact(raw: Json) -> Contact:
        names = (raw.get("names") or [{}])[0]
        org = (raw.get("organizations") or [{}])[0]
        return Contact(
            uid=str(raw.get("resourceName", "")),
            display_name=str(names.get("displayName", "")),
            given_name=str(names.get("givenName", "")),
            family_name=str(names.get("familyName", "")),
            emails=tuple(
                str(e["value"]) for e in raw.get("emailAddresses") or () if e.get("value")
            ),
            phones=tuple(str(p["value"]) for p in raw.get("phoneNumbers") or () if p.get("value")),
            organization=str(org.get("name", "")),
            title=str(org.get("title", "")),
        )

    # ----- write ------------------------------------------------------------------------

    async def write(
        self,
        parent: DestRef,
        meta: ItemMeta,
        data: AsyncIterator[bytes],
        opts: WriteOptions,
    ) -> WriteResult:
        kind = meta.extra.get(EXTRA_KIND)
        if meta.type is ItemType.FOLDER:
            async for _ in data:
                pass
            return await self._write_label(parent, meta.name)
        body = await _collect(data, MAX_MESSAGE_SIZE)
        if kind == "event":
            return await self._write_event(body)
        if kind == "contact":
            return await self._write_contact(body)
        if meta.type is not ItemType.MESSAGE:
            raise ConnectorError("unsupported item type for Gmail", code="INVALID_REQUEST")
        return await self._write_message(parent, meta, body)

    async def _ensure_labels(self) -> dict[str, str]:
        if self._labels is None:
            await self._label_map()
        assert self._labels is not None  # noqa: S101 - set by _label_map
        return self._labels

    async def _label_id(self, name: str) -> tuple[str, bool]:
        """(label id, created) for a user label name, creating it when missing."""
        labels = await self._ensure_labels()
        existing = labels.get(name.casefold())
        if existing is not None:
            return existing, False
        created = await self._api.json(
            "POST",
            f"{self._gmail}/labels",
            json={
                "name": name,
                "labelListVisibility": "labelShow",
                "messageListVisibility": "show",
            },
        )
        label_id = str(created["id"])
        labels[name.casefold()] = label_id
        return label_id, True

    async def _write_label(self, parent: DestRef, name: str) -> WriteResult:
        full = "/".join(p for p in (*parent.path.split("/"), *name.split("/")) if p.strip())
        path = "/" + full
        system = _FOLDER_TO_SYSTEM.get(path.casefold())
        if system is not None:
            return WriteResult(DestRef(system, path), "skipped")
        if path.casefold() == ARCHIVE_FOLDER.casefold():
            return WriteResult(DestRef("", path), "skipped")
        label_id, created = await self._label_id(full)
        return WriteResult(DestRef(label_id, path), "created" if created else "skipped")

    async def _write_message(self, parent: DestRef, meta: ItemMeta, body: bytes) -> WriteResult:
        label_ids: list[str] = [parent.dest_id] if parent.dest_id else []
        for category in decode_list(meta.extra.get(EXTRA_CATEGORIES)):
            label_id, _ = await self._label_id(category)
            if label_id not in label_ids:
                label_ids.append(label_id)
        if meta.extra.get(EXTRA_READ) == "false":
            label_ids.append("UNREAD")
        params = {"internalDateSource": "dateHeader", "neverMarkSpam": "true"}
        metadata = {"labelIds": label_ids}
        url = f"{self._upload}/messages/import"
        if len(body) <= MULTIPART_LIMIT:
            boundary = self._boundary()
            content = (
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode()
                + json.dumps(metadata).encode()
                + f"\r\n--{boundary}\r\nContent-Type: message/rfc822\r\n\r\n".encode()
                + body
                + f"\r\n--{boundary}--".encode()
            )
            raw = await self._api.json(
                "POST",
                url,
                params={"uploadType": "multipart", **params},
                content=content,
                headers={"Content-Type": f'multipart/related; boundary="{boundary}"'},
            )
        else:
            start = await self._api.request(
                "POST",
                url,
                params={"uploadType": "resumable", **params},
                json=metadata,
                headers={
                    "X-Upload-Content-Type": "message/rfc822",
                    "X-Upload-Content-Length": str(len(body)),
                },
            )
            location = start.headers.get("Location")
            if not location or not location.startswith(GMAIL_UPLOAD_URL):
                raise ConnectorError("upload session without a Gmail URL", code="PROVIDER_ERROR")
            raw = await self._api.json(
                "PUT", location, content=body, headers={"Content-Type": "message/rfc822"}
            )
        message_id = str(raw["id"])
        path = parent.path.rstrip("/") + f"/{message_id}.eml"
        return WriteResult(DestRef(message_id, path), "created", size=len(body))

    async def _write_event(self, body: bytes) -> WriteResult:
        event = CalendarEvent.from_json(body)
        if event.all_day:
            start: Json = {"date": event.start}
            end: Json = {"date": event.end}
        else:
            start = {"dateTime": event.start, "timeZone": event.time_zone}
            end = {"dateTime": event.end, "timeZone": event.time_zone}
        payload: Json = {
            "iCalUID": event.uid,
            "summary": event.summary,
            "start": start,
            "end": end,
            "location": event.location,
            "description": event.description,
            "attendees": [{"email": a} for a in event.attendees],
        }
        if event.organizer:
            payload["organizer"] = {"email": event.organizer}
        raw = await self._api.json(
            "POST", f"{CALENDAR_URL}/calendars/primary/events/import", json=payload
        )
        event_id = str(raw["id"])
        return WriteResult(DestRef(f"event:{event_id}", f"/Calendar/{event_id}"), "created")

    async def _write_contact(self, body: bytes) -> WriteResult:
        contact = Contact.from_json(body)
        payload: Json = {
            "names": [{"givenName": contact.given_name, "familyName": contact.family_name}],
            "emailAddresses": [{"value": e} for e in contact.emails],
            "phoneNumbers": [{"value": p} for p in contact.phones],
        }
        if contact.organization or contact.title:
            payload["organizations"] = [{"name": contact.organization, "title": contact.title}]
        raw = await self._api.json("POST", f"{PEOPLE_URL}/people:createContact", json=payload)
        resource = str(raw["resourceName"])
        return WriteResult(DestRef(f"contact:{resource}", f"/Contacts/{resource}"), "created")

    # ----- permissions and delete -------------------------------------------------------

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        return []

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        return []

    async def delete(self, ref: DestRef) -> None:
        dest = ref.dest_id
        try:
            if dest.startswith("event:"):
                event_id = quote(dest.removeprefix("event:"), safe="")
                await self._api.request(
                    "DELETE", f"{CALENDAR_URL}/calendars/primary/events/{event_id}"
                )
            elif dest.startswith("contact:"):
                resource = dest.removeprefix("contact:")
                await self._api.request("DELETE", f"{PEOPLE_URL}/{resource}:deleteContact")
            elif dest and dest not in SYSTEM_FOLDERS:
                kind = "labels" if dest.startswith("Label_") else "messages"
                await self._api.request("DELETE", f"{self._gmail}/{kind}/{quote(dest, safe='')}")
        except ItemNotFoundError:
            return
