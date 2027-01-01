"""Google Chat Chat connector: Chat API v1 source and import-mode destination (Req 16.1, 16.5).

Source side:

* ``spaces.list`` -> channels (``SPACE`` -> public, ``GROUP_CHAT`` -> group_dm,
  ``DIRECT_MESSAGE`` -> dm);
* ``spaces.messages.list`` (``orderBy=createTime asc``) -> messages. Google Chat groups
  messages in threads by ``thread.name``; the first message of a thread is the parent of
  the later ones;
* uploaded attachments -> attachments, read through ``media.download``.

The Chat API returns a sender as ``users/<id>`` and a display name. With
``resolve_emails=True`` the connector looks each sender up once in the Admin SDK Directory
API (``users.get``), so User_Mappings keyed by email apply.

Destination side (import mode, Req 16.5):

* :meth:`GoogleChatConnector.open_channel` creates a space with ``importMode: true`` and the
  source creation time. A mapped existing space must itself be an import-mode space (the
  API cannot switch a space into import mode);
* :meth:`GoogleChatConnector.post_message` creates the message with its original
  ``createTime``, as the author: import mode requires user credentials of the author, so a
  ``user_token`` callable (domain-wide delegation, for example) supplies a token for each
  destination identity; without one, only the connector's own ``account`` can post. Replies
  go into the parent's thread (``thread.name``);
* attachments are uploaded with ``media.upload`` and referenced by ``attachmentDataRef``;
* :meth:`GoogleChatConnector.complete_import` calls ``spaces.completeImport``.

Reactions are read but not written. Errors map as in
:func:`ocm.connectors.http_api.google_error`.
"""

from __future__ import annotations

import html
import json
import re
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Sequence
from datetime import datetime
from typing import ClassVar, Final
from urllib.parse import quote, urlencode

import httpx

from ocm.chat.mapping import ChannelTarget, PostAs
from ocm.chat.model import (
    AttachmentRef,
    ChannelType,
    ChatMessage,
    Reaction,
    attachment_meta,
    channel_meta,
    post_meta,
)

from .http_api import HttpApi, Json, format_time, google_error, parse_time, utcnow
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

__all__ = ["GoogleChatConnector", "UserToken"]

CHAT_URL: Final = "https://chat.googleapis.com/v1"
CHAT_UPLOAD_URL: Final = "https://chat.googleapis.com/upload/v1"
DIRECTORY_URL: Final = "https://admin.googleapis.com/admin/directory/v1"
TOKEN_URL: Final = "https://oauth2.googleapis.com/token"  # noqa: S105 - an endpoint
AUTH_URL: Final = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_SCOPES: Final = (
    "https://www.googleapis.com/auth/chat.import",
    "https://www.googleapis.com/auth/chat.spaces",
    "https://www.googleapis.com/auth/chat.messages",
    "https://www.googleapis.com/auth/admin.directory.user.readonly",
)
MAX_ATTACHMENT: Final = 200 * 1024 * 1024
CHAT_LIMITS: Final = ProviderLimits(
    max_path_length=1024, max_name_length=128, max_file_size=MAX_ATTACHMENT
)
_SPACE_TYPES: Final[dict[str, ChannelType]] = {
    "SPACE": "public",
    "GROUP_CHAT": "group_dm",
    "DIRECT_MESSAGE": "dm",
}
_TAG_RE: Final = re.compile(r"<[^>]+>")
_BR_RE: Final = re.compile(r"<br\s*/?>|</p>", re.IGNORECASE)

UserToken = Callable[[str], Awaitable[str]]
"""Returns an access token acting as the given destination user (e.g. via domain-wide
delegation)."""


def _plain(text: str) -> str:
    return html.unescape(_TAG_RE.sub("", _BR_RE.sub("\n", text))).strip()


class GoogleChatConnector(Connector):
    """Google Chat spaces of one Workspace account: source and import-mode destination."""

    kind: ClassVar[ConnectorKind] = "chat"
    capabilities: frozenset[Capability] = frozenset({Capability.TIMESTAMPS, Capability.IMPORT_MODE})

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str | None = None,
        account: str | None = None,
        tokens: TokenSet | None = None,
        user_token: UserToken | None = None,
        resolve_emails: bool = False,
        scopes: Iterable[str] = DEFAULT_SCOPES,
        page_size: int = 100,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
        clock: Callable[[], datetime] = utcnow,
        boundary: Callable[[], str] | None = None,
    ) -> None:
        if not 1 <= page_size <= 1000:
            raise ValueError("page_size must be in [1, 1000]")
        self.client_id = client_id
        self._client_secret = client_secret
        self.account = account.lower() if account else None
        self.scopes = tuple(scopes)
        self._user_token = user_token
        self.resolve_emails = resolve_emails
        self._page = page_size
        self._clock = clock
        self._boundary = boundary or (lambda: f"ocm-{uuid.uuid4().hex}")
        self._api = HttpApi(
            error_mapper=google_error,
            tokens=tokens,
            transport=transport,
            timeout=timeout,
            clock=clock,
        )
        self._content: dict[str, bytes] = {}
        self._emails: dict[str, str | None] = {}

    @property
    def tokens(self) -> TokenSet | None:
        return self._api.tokens

    async def aclose(self) -> None:
        await self._api.aclose()

    def limits(self) -> ProviderLimits:
        return CHAT_LIMITS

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

    def _form(self, form: dict[str, str]) -> dict[str, str]:
        out = {**form, "client_id": self.client_id}
        if self._client_secret:
            out["client_secret"] = self._client_secret
        return out

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        if not ctx.authorization_code or not ctx.redirect_uri:
            raise ConnectorError("authorization code and redirect_uri required", code="AUTH_FAILED")
        form = {
            "grant_type": "authorization_code",
            "code": ctx.authorization_code,
            "redirect_uri": ctx.redirect_uri,
        }
        return await self._api.token_request(TOKEN_URL, self._form(form), refreshing=False)

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        if not tokens.refresh_token:
            raise AuthRefreshError("no refresh token")
        self._api.tokens = tokens
        form = {"grant_type": "refresh_token", "refresh_token": tokens.refresh_token}
        return await self._api.token_request(TOKEN_URL, self._form(form), refreshing=True)

    # ----- source -----------------------------------------------------------------------

    async def _paged(self, url: str, params: dict[str, str], key: str) -> AsyncIterator[Json]:
        token: str | None = None
        while True:
            query = {**params, "pageSize": str(self._page)} | (
                {"pageToken": token} if token else {}
            )
            body = await self._api.json("GET", url, params=query)
            for value in body.get(key) or ():
                if isinstance(value, dict):
                    yield value
            token = body.get("nextPageToken") or None
            if not token:
                return

    async def _email(self, user: str) -> str | None:
        if not self.resolve_emails or not user.startswith("users/"):
            return None
        if user not in self._emails:
            user_key = quote(user.removeprefix("users/"), safe="")
            try:
                raw = await self._api.json(
                    "GET", f"{DIRECTORY_URL}/users/{user_key}", params={"fields": "primaryEmail"}
                )
                email = raw.get("primaryEmail")
                self._emails[user] = str(email).lower() if email else None
            except ItemNotFoundError:
                self._emails[user] = None
        return self._emails[user]

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        roots = set(scope.root_ids)
        spaces: list[ItemMeta] = []
        async for raw in self._paged(f"{CHAT_URL}/spaces", {}, "spaces"):
            name = str(raw["name"])
            if roots and name not in roots:
                continue
            meta = channel_meta(
                name,
                str(raw.get("displayName") or name.rsplit("/", 1)[-1]),
                _SPACE_TYPES.get(str(raw.get("spaceType", "SPACE")), "public"),
                created_at=parse_time(raw.get("createTime")),
            )
            spaces.append(meta)
            yield meta
        for space in spaces:
            params = {"orderBy": "createTime asc"}
            if scope.modified_since is not None:
                params["filter"] = f'createTime > "{format_time(scope.modified_since)}"'
            parents: dict[str, str] = {}
            url = f"{CHAT_URL}/{space.source_id}/messages"
            async for raw in self._paged(url, params, "messages"):
                if raw.get("deleteTime"):
                    continue
                for item in await self._emit(raw, space, parents):
                    yield item

    async def _emit(self, raw: Json, space: ItemMeta, parents: dict[str, str]) -> list[ItemMeta]:
        name = str(raw["name"])
        thread = str((raw.get("thread") or {}).get("name", ""))
        parent = parents.get(thread) if thread else None
        if thread and parent is None:
            parents[thread] = name
        sender = raw.get("sender") or {}
        sender_name = str(sender.get("name", ""))
        uploads = [
            a
            for a in raw.get("attachment") or ()
            if a.get("source", "UPLOADED_CONTENT") == "UPLOADED_CONTENT"
        ]
        message = ChatMessage(
            source_id=name,
            channel_id=space.source_id,
            text=str(raw.get("text", "")),
            created_at=parse_time(raw.get("createTime")) or self._clock(),
            author_id=sender_name or None,
            author_name=str(sender["displayName"]) if sender.get("displayName") else None,
            author_email=await self._email(sender_name),
            parent_id=parent,
            reactions=tuple(
                Reaction(str((r.get("emoji") or {}).get("unicode", "")))
                for r in raw.get("emojiReactionSummaries") or ()
            ),
            attachment_ids=tuple(str(a.get("name", "")) for a in uploads),
        )
        post = post_meta(message, space.path)
        self._content[name] = message.to_json()
        files = [
            attachment_meta(
                str(a.get("name") or f"{name}/attachments/{i}"),
                str(a.get("contentName") or f"attachment-{i}"),
                post,
                mime_type=str(a["contentType"]) if a.get("contentType") else None,
                extra=[
                    ("resource", str((a.get("attachmentDataRef") or {}).get("resourceName", "")))
                ],
            )
            for i, a in enumerate(uploads)
            if (a.get("attachmentDataRef") or {}).get("resourceName")
        ]
        return [post, *files]

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        if item.type is ItemType.FILE:
            resource = item.extra.get("resource", "")
            if not resource:
                raise ItemNotFoundError("attachment without a media resource")
            url = f"{CHAT_URL}/media/{quote(resource, safe='/')}"
            async for chunk in self._api.download(url, chunk_size, params={"alt": "media"}):
                yield chunk
            return
        if item.type is not ItemType.POST:
            raise ConnectorError("spaces have no Content", code="INVALID_REQUEST")
        data = self._content.get(item.source_id)
        if data is None:
            raw = await self._api.json("GET", f"{CHAT_URL}/{quote(item.source_id, safe='/')}")
            space = channel_meta(str(item.parent_id), str(item.parent_id), "public")
            parents: dict[str, str] = {}
            parent = item.extra.get("thread_parent")
            thread = str((raw.get("thread") or {}).get("name", ""))
            if parent and thread:
                parents[thread] = parent
            await self._emit(raw, space, parents)
            data = self._content[item.source_id]
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        for start in range(0, len(data), chunk_size):
            yield data[start : start + chunk_size]

    # ----- destination (import mode) ----------------------------------------------------

    async def open_channel(self, target: ChannelTarget, source: ItemMeta) -> DestRef:
        if not target.create:
            assert target.dest_id is not None  # noqa: S101 - ChannelTarget guarantees it
            return DestRef(target.dest_id, "/" + (target.name or source.name))
        body: Json = {
            "displayName": (target.name or source.name)[:128],
            "spaceType": "SPACE",
            "importMode": True,
            "createTime": format_time(source.created_at or self._clock()),
        }
        raw = await self._api.json("POST", f"{CHAT_URL}/spaces", json=body)
        return DestRef(str(raw["name"]), "/" + str(raw.get("displayName") or source.name))

    async def complete_import(self, channel: DestRef) -> None:
        await self._api.request(
            "POST", f"{CHAT_URL}/{quote(channel.dest_id, safe='/')}:completeImport"
        )

    async def _token_for(self, identity: str) -> str | None:
        """Token acting as ``identity``; None means the connector's own token."""
        if self._user_token is not None:
            return await self._user_token(identity)
        if self.account is not None and identity.lower() == self.account:
            return None
        raise ConnectorError(
            f"posting as {identity!r} needs user impersonation (user_token)",
            code="IMPERSONATION_REQUIRED",
        )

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
        token = await self._token_for(post_as.identity)
        body: Json = {
            "text": _plain(text) if message.html else text,
            "createTime": format_time(message.created_at),
        }
        params: dict[str, str] = {}
        if parent is not None and parent.path.startswith("spaces/"):
            body["thread"] = {"name": parent.path}
            params["messageReplyOption"] = "REPLY_MESSAGE_FALLBACK_TO_NEW_THREAD"
        if attachments:
            body["attachment"] = [
                {
                    "contentName": a.name,
                    "contentType": a.content_type or "application/octet-stream",
                    "attachmentDataRef": {
                        "resourceName": a.dest_id,
                        "attachmentUploadToken": a.upload_token,
                    },
                }
                for a in attachments
            ]
        raw = await self._api.json(
            "POST",
            f"{CHAT_URL}/{quote(channel.dest_id, safe='/')}/messages",
            params=params or None,
            json=body,
            token=token,
        )
        thread = str((raw.get("thread") or {}).get("name", ""))
        return DestRef(str(raw["name"]), thread)

    async def upload_attachment(
        self, channel: DestRef, meta: ItemMeta, data: AsyncIterator[bytes]
    ) -> AttachmentRef:
        parts: list[bytes] = []
        size = 0
        async for chunk in data:
            size += len(chunk)
            if size > MAX_ATTACHMENT:
                raise ConnectorError("attachment exceeds 200 MB", code="FILE_TOO_LARGE")
            parts.append(chunk)
        media = b"".join(parts)
        boundary = self._boundary()
        mime = meta.mime_type or "application/octet-stream"
        content = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode()
            + json.dumps({"filename": meta.name}).encode()
            + f"\r\n--{boundary}\r\nContent-Type: {mime}\r\n\r\n".encode()
            + media
            + f"\r\n--{boundary}--".encode()
        )
        raw = await self._api.json(
            "POST",
            f"{CHAT_UPLOAD_URL}/{quote(channel.dest_id, safe='/')}/attachments:upload",
            params={"uploadType": "multipart"},
            content=content,
            headers={"Content-Type": f'multipart/related; boundary="{boundary}"'},
        )
        ref = raw.get("attachmentDataRef") or {}
        return AttachmentRef(
            dest_id=str(ref.get("resourceName", "")),
            name=meta.name,
            content_type=mime,
            upload_token=str(ref["attachmentUploadToken"])
            if ref.get("attachmentUploadToken")
            else None,
        )

    # ----- Connector plumbing -----------------------------------------------------------

    async def write(
        self, parent: DestRef, meta: ItemMeta, data: AsyncIterator[bytes], opts: WriteOptions
    ) -> WriteResult:
        if meta.type is ItemType.CHANNEL:
            ref = await self.open_channel(ChannelTarget(create=True), meta)
            return WriteResult(ref, "created")
        raise ConnectorError("messages are written by the ChatMigrator", code="INVALID_REQUEST")

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        return []

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        return []

    async def delete(self, ref: DestRef) -> None:
        try:
            await self._api.request("DELETE", f"{CHAT_URL}/{quote(ref.dest_id, safe='/')}")
        except ItemNotFoundError:
            return
