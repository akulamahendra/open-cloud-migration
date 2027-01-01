"""Microsoft Teams Chat connector over Microsoft Graph v1.0 (Req 16.1, 16.4, 16.7).

One instance serves one team (``team_id``).

Source side (Graph export APIs, app-only ``ChannelMessage.Read.All``):

* ``GET /teams/{id}/members`` once, for author email addresses (mapping keys);
* ``GET /teams/{id}/channels`` -> channels (``standard`` -> public, ``private``/``shared``
  -> private);
* ``GET /teams/{id}/channels/getAllMessages`` -> every channel message and reply of the
  team (system event messages and deleted messages are skipped); a reply's thread parent
  is its ``replyToId``;
* ``reference`` attachments -> attachments, read through ``/shares/{encoded-url}/driveItem``.

Message ids are ``<team>/<channel>/<message>``.

Destination side (migration mode, app-only ``Teamwork.Migrate.All``):

* :meth:`TeamsConnector.open_channel` creates a channel with
  ``@microsoft.graph.channelCreationMode: migration`` (and the source creation time), or
  calls ``startMigration`` on a mapped existing channel, which sets
  ``migrationMode=inProgress``;
* :meth:`TeamsConnector.post_message` posts with the original ``createdDateTime`` and
  ``from`` (Req 16.4), as a reply under ``/messages/{parent}/replies`` for thread replies;
* :meth:`TeamsConnector.upload_attachment` uploads to the channel's SharePoint folder
  (``filesFolder``; Req 16.7) and the message references the uploaded file;
* :meth:`TeamsConnector.complete_import` calls ``completeMigration``.

Graph's import API does not take reactions, so reactions are read but not written.
"""

from __future__ import annotations

import base64
import html
import uuid
from collections.abc import AsyncIterator, Callable, Iterable, Sequence
from datetime import datetime
from typing import ClassVar, Final
from urllib.parse import quote

import httpx

from ocm.chat.mapping import ChannelTarget, PostAs
from ocm.chat.model import (
    EXTRA_THREAD_PARENT,
    AttachmentRef,
    ChannelType,
    ChatMessage,
    Reaction,
    attachment_meta,
    channel_meta,
    post_meta,
)

from .graph_auth import GraphOAuth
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

__all__ = ["TeamsConnector", "share_id"]

GRAPH_URL: Final = "https://graph.microsoft.com/v1.0"
APP_SCOPES: Final = ("https://graph.microsoft.com/.default",)
KIB: Final = 1024
MIB: Final = 1024 * KIB
SIMPLE_UPLOAD_LIMIT: Final = 4 * MIB
UPLOAD_FRAGMENT: Final = 32 * 320 * KIB  # 10 MiB, a multiple of 320 KiB
TEAMS_LIMITS: Final = ProviderLimits(
    max_path_length=400,
    max_name_length=50,
    invalid_chars=frozenset("~#%&*{}+/\\:<>?|'\""),
    max_file_size=250 * 1024 * MIB,
)
_ATTACHMENT_NS: Final = uuid.UUID("6f1c8a52-3c1e-4d55-9b0e-0c8f5d0a7e11")


def share_id(url: str) -> str:
    """The ``/shares/{id}`` key of a sharing URL: ``u!`` + unpadded base64url."""
    return "u!" + base64.urlsafe_b64encode(url.encode()).decode().rstrip("=")


def _split(dest_id: str) -> tuple[str, str]:
    team, _, channel = dest_id.partition("/")
    if not team or not channel:
        raise ConnectorError(f"not a Teams channel reference: {dest_id!r}", code="INVALID_REQUEST")
    return team, channel.split("/", 1)[0]


def _text_html(text: str) -> str:
    return html.escape(text).replace("\n", "<br>")


class TeamsConnector(GraphOAuth, Connector):
    """One Microsoft Teams team: export source and migration-mode destination."""

    kind: ClassVar[ConnectorKind] = "chat"
    capabilities: frozenset[Capability] = frozenset({Capability.TIMESTAMPS, Capability.IMPORT_MODE})

    def __init__(
        self,
        *,
        client_id: str,
        team_id: str,
        client_secret: str | None = None,
        tenant: str = "organizations",
        tokens: TokenSet | None = None,
        scopes: Iterable[str] = APP_SCOPES,
        page_size: int = 50,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
        clock: Callable[[], datetime] = utcnow,
        graph_url: str = GRAPH_URL,
        login_url: str = "https://login.microsoftonline.com",
    ) -> None:
        self.client_id = client_id
        self._client_secret = client_secret
        self.tenant = tenant
        self.scopes = tuple(scopes)
        self.app_only = True
        self.team_id = team_id
        self._page = page_size
        self._clock = clock
        self._graph = graph_url.rstrip("/")
        self._login = login_url.rstrip("/")
        self._api = HttpApi(
            error_mapper=graph_error,
            tokens=tokens,
            transport=transport,
            timeout=timeout,
            clock=clock,
        )
        self._content: dict[str, bytes] = {}
        self._users: dict[str, tuple[str, str]] = {}  # identity -> (user id, display name)
        self._folders: dict[str, tuple[str, str]] = {}  # channel ref -> (drive id, folder id)

    @property
    def tokens(self) -> TokenSet | None:
        return self._api.tokens

    async def aclose(self) -> None:
        await self._api.aclose()

    def limits(self) -> ProviderLimits:
        return TEAMS_LIMITS

    def _team_url(self, team: str | None = None) -> str:
        return f"{self._graph}/teams/{quote(team or self.team_id, safe='')}"

    async def _paged(self, url: str, params: dict[str, str] | None) -> AsyncIterator[Json]:
        next_url: str | None = url
        query = params
        while next_url:
            if not next_url.startswith(self._graph):
                raise ConnectorError("nextLink outside Graph", code="PROVIDER_ERROR")
            body = await self._api.json("GET", next_url, params=query)
            for value in body.get("value") or ():
                if isinstance(value, dict):
                    yield value
            link = body.get("@odata.nextLink")
            next_url, query = (str(link), None) if link else (None, None)

    # ----- source -----------------------------------------------------------------------

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        team = self._team_url()
        emails: dict[str, str] = {}
        async for member in self._paged(f"{team}/members", None):
            if member.get("userId") and member.get("email"):
                emails[str(member["userId"])] = str(member["email"]).lower()
        roots = set(scope.root_ids)
        channels: dict[str, ItemMeta] = {}
        async for raw in self._paged(f"{team}/channels", None):
            source_id = f"{self.team_id}/{raw['id']}"
            if roots and source_id not in roots:
                continue
            kind: ChannelType = "public" if raw.get("membershipType") == "standard" else "private"
            meta = channel_meta(
                source_id,
                str(raw.get("displayName") or raw["id"]),
                kind,
                created_at=parse_time(raw.get("createdDateTime")),
            )
            channels[str(raw["id"])] = meta
            yield meta
        params = {"$top": str(self._page)}
        if scope.modified_since is not None:
            params["$filter"] = f"lastModifiedDateTime gt {format_time(scope.modified_since)}"
        replies: list[ItemMeta] = []
        async for raw in self._paged(f"{team}/channels/getAllMessages", params):
            channel_id = str((raw.get("channelIdentity") or {}).get("channelId", ""))
            channel = channels.get(channel_id)
            if channel is None or raw.get("messageType", "message") != "message":
                continue
            if raw.get("deletedDateTime"):
                continue
            items = self._emit(raw, channel, emails)
            # getAllMessages lists replies next to their parents in no fixed order; yield
            # parents first so a consumer sees each thread's parent before its replies.
            if raw.get("replyToId"):
                replies.extend(items)
                continue
            for item in items:
                yield item
        for item in replies:
            yield item

    def _emit(self, raw: Json, channel: ItemMeta, emails: dict[str, str]) -> list[ItemMeta]:
        channel_ref = channel.source_id
        user = (raw.get("from") or {}).get("user") or {}
        author_id = user.get("id")
        reply_to = raw.get("replyToId")
        body = raw.get("body") or {}
        attachments = [
            a for a in raw.get("attachments") or () if a.get("contentType") == "reference"
        ]
        message = ChatMessage(
            source_id=f"{channel_ref}/{raw['id']}",
            channel_id=channel_ref,
            text=str(body.get("content", "")),
            html=str(body.get("contentType", "text")).lower() == "html",
            created_at=parse_time(raw.get("createdDateTime")) or self._clock(),
            author_id=str(author_id) if author_id else None,
            author_name=str(user["displayName"]) if user.get("displayName") else None,
            author_email=emails.get(str(author_id)) if author_id else None,
            parent_id=f"{channel_ref}/{reply_to}" if reply_to else None,
            reactions=tuple(
                Reaction(
                    str(r.get("reactionType", "")),
                    (str(((r.get("user") or {}).get("user") or {}).get("id", "")),),
                )
                for r in raw.get("reactions") or ()
            ),
            attachment_ids=tuple(f"attachment:{a['id']}" for a in attachments),
        )
        post = post_meta(message, channel.path)
        self._content[post.source_id] = message.to_json()
        files = [
            attachment_meta(
                f"{post.source_id}/attachment:{a['id']}",
                str(a.get("name") or a["id"]),
                post,
                extra=[("download_url", str(a.get("contentUrl", "")))],
            )
            for a in attachments
            if a.get("contentUrl")
        ]
        return [post, *files]

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        if item.type is ItemType.FILE:
            url = item.extra.get("download_url", "")
            if not url.startswith("https://"):
                raise ConnectorError("attachment without an https URL", code="INVALID_REQUEST")
            content_url = f"{self._graph}/shares/{share_id(url)}/driveItem/content"
            response = await self._api.request("GET", content_url, ok=frozenset({302}))
            location = response.headers.get("Location")
            if response.status_code == 302 and location:
                async for chunk in self._api.download(location, chunk_size, auth=False):
                    yield chunk
                return
            data = response.content
        elif item.type is ItemType.POST:
            cached = self._content.get(item.source_id)
            data = cached if cached is not None else await self._fetch(item)
        else:
            raise ConnectorError("channels have no Content", code="INVALID_REQUEST")
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        for start in range(0, len(data), chunk_size):
            yield data[start : start + chunk_size]

    async def _fetch(self, item: ItemMeta) -> bytes:
        team, channel, message_id = item.source_id.split("/", 2)
        base = f"{self._team_url(team)}/channels/{quote(channel, safe='')}/messages"
        parent = item.extra.get(EXTRA_THREAD_PARENT)
        if parent:
            parent_id = parent.rsplit("/", 1)[-1]
            url = f"{base}/{quote(parent_id, safe='')}/replies/{quote(message_id, safe='')}"
        else:
            url = f"{base}/{quote(message_id, safe='')}"
        raw = await self._api.json("GET", url)
        meta = channel_meta(f"{team}/{channel}", channel, "public")
        self._emit(raw, meta, {})
        data = self._content.get(item.source_id)
        if data is None:
            raise ItemNotFoundError(f"message {item.source_id} not found")
        return data

    # ----- destination (migration mode) -------------------------------------------------

    async def open_channel(self, target: ChannelTarget, source: ItemMeta) -> DestRef:
        created_at = format_time(source.created_at or self._clock())
        if target.create:
            team = target.team_id or self.team_id
            body: Json = {
                "@microsoft.graph.channelCreationMode": "migration",
                "displayName": (target.name or source.name)[:50],
                "membershipType": target.membership,
                "createdDateTime": created_at,
            }
            raw = await self._api.json("POST", f"{self._team_url(team)}/channels", json=body)
            return DestRef(f"{team}/{raw['id']}", "/" + str(raw.get("displayName", source.name)))
        assert target.dest_id is not None  # noqa: S101 - ChannelTarget guarantees one of both
        team, channel = _split(target.dest_id)
        url = f"{self._team_url(team)}/channels/{quote(channel, safe='')}/startMigration"
        await self._api.request("POST", url, json={"conversationCreationDateTime": created_at})
        return DestRef(f"{team}/{channel}", "/" + (target.name or source.name))

    async def complete_import(self, channel: DestRef) -> None:
        team, channel_id = _split(channel.dest_id)
        url = f"{self._team_url(team)}/channels/{quote(channel_id, safe='')}/completeMigration"
        await self._api.request("POST", url)

    async def _user(self, identity: str) -> tuple[str, str]:
        cached = self._users.get(identity.lower())
        if cached is not None:
            return cached
        raw = await self._api.json(
            "GET",
            f"{self._graph}/users/{quote(identity, safe='@')}",
            params={"$select": "id,displayName"},
        )
        found = (str(raw["id"]), str(raw.get("displayName") or identity))
        self._users[identity.lower()] = found
        return found

    async def post_message(
        self,
        channel: DestRef,
        message: ChatMessage,
        *,
        text: str,
        post_as: PostAs,
        parent: DestRef | None,
        attachments: Sequence[AttachmentRef],
    ) -> DestRef:
        team, channel_id = _split(channel.dest_id)
        user_id, display = await self._user(post_as.identity)
        content = text if message.html and not post_as.is_fallback else _text_html(text)
        if message.html and post_as.is_fallback:
            prefix, _, rest = text.partition("\n\n")
            content = _text_html(prefix) + "<br><br>" + rest
        refs: list[Json] = []
        for attachment in attachments:
            attachment_id = str(uuid.uuid5(_ATTACHMENT_NS, attachment.dest_id))
            content += f'<attachment id="{attachment_id}"></attachment>'
            refs.append(
                {
                    "id": attachment_id,
                    "contentType": "reference",
                    "contentUrl": attachment.url,
                    "name": attachment.name,
                }
            )
        body: Json = {
            "createdDateTime": format_time(message.created_at),
            "from": {
                "user": {"id": user_id, "displayName": display, "userIdentityType": "aadUser"}
            },
            "body": {"contentType": "html", "content": content},
        }
        if refs:
            body["attachments"] = refs
        base = f"{self._team_url(team)}/channels/{quote(channel_id, safe='')}/messages"
        if parent is not None:
            parent_id = parent.dest_id.rsplit("/", 1)[-1]
            url = f"{base}/{quote(parent_id, safe='')}/replies"
        else:
            url = base
        raw = await self._api.json("POST", url, json=body)
        return DestRef(f"{team}/{channel_id}/{raw['id']}", f"{channel.path}/{raw['id']}")

    async def _files_folder(self, channel: DestRef) -> tuple[str, str]:
        cached = self._folders.get(channel.dest_id)
        if cached is not None:
            return cached
        team, channel_id = _split(channel.dest_id)
        raw = await self._api.json(
            "GET", f"{self._team_url(team)}/channels/{quote(channel_id, safe='')}/filesFolder"
        )
        drive = str((raw.get("parentReference") or {}).get("driveId", ""))
        if not drive:
            raise ConnectorError("channel files folder has no drive", code="PROVIDER_ERROR")
        found = (drive, str(raw["id"]))
        self._folders[channel.dest_id] = found
        return found

    async def upload_attachment(
        self, channel: DestRef, meta: ItemMeta, data: AsyncIterator[bytes]
    ) -> AttachmentRef:
        drive, folder = await self._files_folder(channel)
        item_url = (
            f"{self._graph}/drives/{quote(drive, safe='')}/items/{quote(folder, safe='')}"
            f":/{quote(meta.name, safe='')}:"
        )
        head = bytearray()
        exhausted = True
        async for chunk in data:
            head.extend(chunk)
            if len(head) > SIMPLE_UPLOAD_LIMIT:
                exhausted = False
                break
        if exhausted:
            raw = await self._api.json(
                "PUT",
                f"{item_url}/content",
                params={"@microsoft.graph.conflictBehavior": "rename"},
                content=bytes(head),
                headers={"Content-Type": "application/octet-stream"},
            )
        else:
            raw = await self._session_upload(item_url, meta, head, data)
        return AttachmentRef(
            dest_id=str(raw["id"]),
            name=str(raw.get("name") or meta.name),
            url=str(raw.get("webUrl")) if raw.get("webUrl") else None,
            content_type="reference",
        )

    async def _session_upload(
        self, item_url: str, meta: ItemMeta, head: bytearray, data: AsyncIterator[bytes]
    ) -> Json:
        session = await self._api.json(
            "POST",
            f"{item_url}/createUploadSession",
            json={"item": {"@microsoft.graph.conflictBehavior": "rename", "name": meta.name}},
        )
        upload_url = str(session.get("uploadUrl", ""))
        if not upload_url.startswith("https://"):
            raise ConnectorError("upload session without an https URL", code="PROVIDER_ERROR")
        total = meta.size
        if total <= 0:
            async for chunk in data:  # size unknown: buffer the rest (attachments are small)
                head.extend(chunk)
            total = len(head)
            data = _empty()
        offset = 0
        buffer = head
        raw: Json = {}
        source_done = False
        while offset < total:
            while len(buffer) < UPLOAD_FRAGMENT and not source_done:
                try:
                    buffer.extend(await anext(data))
                except StopAsyncIteration:
                    source_done = True
            piece = bytes(buffer[:UPLOAD_FRAGMENT])
            del buffer[:UPLOAD_FRAGMENT]
            if not piece:
                raise ConnectorError("attachment shorter than its size", code="SIZE_MISMATCH")
            end = offset + len(piece) - 1
            raw = await self._api.json(
                "PUT",
                upload_url,
                auth=False,
                content=piece,
                headers={"Content-Range": f"bytes {offset}-{end}/{total}"},
            )
            offset = end + 1
        return raw

    # ----- Connector plumbing -----------------------------------------------------------

    async def write(
        self, parent: DestRef, meta: ItemMeta, data: AsyncIterator[bytes], opts: WriteOptions
    ) -> WriteResult:
        """Channels and attachments through the ChatWriter operations; posts need the
        ChatMigrator (author resolution and thread parents)."""
        if meta.type is ItemType.CHANNEL:
            ref = await self.open_channel(ChannelTarget(team_id=self.team_id, create=True), meta)
            return WriteResult(ref, "created")
        if meta.type is ItemType.FILE:
            attachment = await self.upload_attachment(parent, meta, data)
            return WriteResult(DestRef(attachment.dest_id, attachment.url or ""), "created")
        raise ConnectorError("posts are written by the ChatMigrator", code="INVALID_REQUEST")

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        return []

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        return []

    async def delete(self, ref: DestRef) -> None:
        parts = ref.dest_id.split("/")
        if len(parts) == 2:  # a channel
            url = f"{self._team_url(parts[0])}/channels/{quote(parts[1], safe='')}"
            try:
                await self._api.request("DELETE", url)
            except ItemNotFoundError:
                return
            return
        raise ConnectorError("Teams messages cannot be deleted by an app", code="UNSUPPORTED")


async def _empty() -> AsyncIterator[bytes]:
    return
    yield b""  # pragma: no cover - makes this an async generator
