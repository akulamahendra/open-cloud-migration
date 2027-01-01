"""Slack source Chat_Connectors: the Conversations API and workspace export files (Req 16.1).

:class:`SlackConnector` reads a workspace through the Web API with a bot or user token:

* ``users.list`` once per enumeration, for author names and email addresses (mapping keys);
* ``conversations.list`` (public and private channels, group DMs and DMs) -> channels;
* ``conversations.history`` per channel, and ``conversations.replies`` for each thread
  parent, -> messages; a reply's ``thread_parent`` is ``<channel>/<thread_ts>``;
* each message's ``files`` -> attachments, downloaded from ``url_private_download`` on
  ``files.slack.com`` with the bearer token.

Message ids are ``<channel>/<ts>``. Content (the :class:`~ocm.chat.model.ChatMessage` JSON)
comes from the enumeration cache, or from ``conversations.replies`` with ``latest`` and
``oldest`` set to the message's ``ts`` when the cache does not hold it.

Slack reports most errors as HTTP 200 with ``{"ok": false, "error": ...}``: ``invalid_auth``,
``not_authed``, ``token_expired`` and ``token_revoked`` -> :class:`AuthExpiredError`;
``ratelimited`` and HTTP 429 (with ``Retry-After``) -> :class:`RateLimitedError`;
``channel_not_found`` and ``thread_not_found`` -> :class:`ItemNotFoundError`; others ->
:class:`ConnectorError` with code ``SLACK_<ERROR>``.

:class:`SlackExportConnector` reads a standard workspace export ZIP (``users.json``,
``channels.json``, ``groups.json``, ``dms.json``, ``mpims.json`` and one folder of
``YYYY-MM-DD.json`` files per conversation). Export files hold download URLs with a
temporary token; with ``download_files=True`` attachments are fetched from them.

Both are sources only.
"""

from __future__ import annotations

import json
import re
import zipfile
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path, PurePosixPath
from typing import Any, ClassVar, Final
from urllib.parse import urlencode, urlsplit

import httpx

from ocm.chat.model import (
    ChannelType,
    ChatMessage,
    Reaction,
    attachment_meta,
    channel_meta,
    post_meta,
)

from .http_api import HttpApi, Json, token_set, utcnow
from .interface import (
    AuthContext,
    AuthExpiredError,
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
    RateLimitedError,
    Scope,
    TokenSet,
    TransientConnectorError,
    WriteOptions,
    WriteResult,
)
from .onedrive import parse_retry_after

__all__ = ["SlackConnector", "SlackExportConnector", "slack_error", "slack_message"]

API_URL: Final = "https://slack.com/api"
AUTH_URL: Final = "https://slack.com/oauth/v2/authorize"
FILES_HOST: Final = "files.slack.com"
DEFAULT_SCOPES: Final = (
    "channels:history",
    "channels:read",
    "groups:history",
    "groups:read",
    "im:history",
    "im:read",
    "mpim:history",
    "mpim:read",
    "users:read",
    "users:read.email",
    "files:read",
)
CONVERSATION_TYPES: Final = "public_channel,private_channel,mpim,im"
SLACK_LIMITS: Final = ProviderLimits(max_path_length=1024, max_name_length=80)
_AUTH_ERRORS: Final = frozenset(
    {"invalid_auth", "not_authed", "token_expired", "token_revoked", "account_inactive"}
)
_NOT_FOUND: Final = frozenset({"channel_not_found", "thread_not_found", "message_not_found"})
# Message subtypes that are not conversation content (joins, topic changes, ...).
_SKIPPED_SUBTYPES: Final = frozenset(
    {
        "channel_join",
        "channel_leave",
        "channel_topic",
        "channel_purpose",
        "channel_name",
        "channel_archive",
        "channel_unarchive",
        "group_join",
        "group_leave",
        "tombstone",
    }
)
_MENTION_RE: Final = re.compile(r"<@([A-Z0-9]+)(?:\|[^>]*)?>")


def slack_error(response: httpx.Response) -> ConnectorError:
    """Map an HTTP-level Slack failure (429, 5xx, ...) to a :class:`ConnectorError`."""
    status = response.status_code
    if status == 429:
        return RateLimitedError(
            "Slack HTTP 429", retry_after=parse_retry_after(response.headers.get("Retry-After"))
        )
    if status == 401:
        return AuthExpiredError("Slack HTTP 401")
    if status == 404:
        return ItemNotFoundError("Slack HTTP 404")
    if status >= 500:
        return TransientConnectorError(f"Slack HTTP {status}")
    return ConnectorError(f"Slack HTTP {status}", code=f"HTTP_{status}")


def _api_error(error: str, retry_after: float | None = None) -> ConnectorError:
    if error in _AUTH_ERRORS:
        return AuthExpiredError(f"Slack {error}")
    if error == "ratelimited":
        return RateLimitedError("Slack ratelimited", retry_after=retry_after)
    if error in _NOT_FOUND:
        return ItemNotFoundError(f"Slack {error}")
    code = "SLACK_" + re.sub(r"[^A-Z0-9_]", "_", error.upper())[:40]
    return ConnectorError(f"Slack {error}", code=code)


def ts_time(ts: object) -> datetime:
    try:
        seconds = Decimal(str(ts))
    except InvalidOperation:
        return datetime.fromtimestamp(0, UTC)
    return datetime.fromtimestamp(float(seconds), UTC)


def _user_display(user: Json) -> tuple[str | None, str | None]:
    profile = user.get("profile") or {}
    name = (
        profile.get("real_name")
        or profile.get("display_name")
        or user.get("real_name")
        or user.get("name")
    )
    email = profile.get("email")
    return (str(name) if name else None, str(email).lower() if email else None)


def slack_message(raw: Json, channel_id: str, users: Mapping[str, Json]) -> ChatMessage | None:
    """The neutral message for one Slack message object, or None for a system message."""
    if raw.get("subtype") in _SKIPPED_SUBTYPES or "ts" not in raw:
        return None
    ts = str(raw["ts"])
    thread_ts = raw.get("thread_ts")
    author_id = raw.get("user") or raw.get("bot_id")
    author = users.get(str(author_id), {}) if author_id else {}
    name, email = _user_display(author) if author else (None, None)
    if name is None and raw.get("username"):
        name = str(raw["username"])

    def mention(match: re.Match[str]) -> str:
        who = users.get(match.group(1))
        return "@" + ((_user_display(who)[0] if who else None) or match.group(1))

    text = _MENTION_RE.sub(mention, str(raw.get("text", "")))
    reactions = tuple(
        Reaction(str(r.get("name", "")), tuple(str(u) for u in r.get("users") or ()))
        for r in raw.get("reactions") or ()
        if isinstance(r, dict)
    )
    files = tuple(
        f"file:{f['id']}" for f in raw.get("files") or () if isinstance(f, dict) and f.get("id")
    )
    return ChatMessage(
        source_id=f"{channel_id}/{ts}",
        channel_id=channel_id,
        text=text,
        created_at=ts_time(ts),
        author_id=str(author_id) if author_id else None,
        author_name=name,
        author_email=email,
        parent_id=f"{channel_id}/{thread_ts}" if thread_ts and thread_ts != ts else None,
        reactions=reactions,
        attachment_ids=files,
    )


def _channel_type(raw: Json) -> ChannelType:
    if raw.get("is_im"):
        return "dm"
    if raw.get("is_mpim"):
        return "group_dm"
    if raw.get("is_private") or raw.get("is_group"):
        return "private"
    return "public"


def _channel_name(raw: Json, users: Mapping[str, Json]) -> str:
    if raw.get("is_im"):
        other = users.get(str(raw.get("user", "")), {})
        return "dm-" + (_user_display(other)[0] or str(raw.get("user") or raw["id"]))
    return str(raw.get("name") or raw["id"])


def _file_items(raw: Json, post: ItemMeta) -> list[ItemMeta]:
    out: list[ItemMeta] = []
    for f in raw.get("files") or ():
        if not isinstance(f, dict) or not f.get("id") or f.get("mode") == "tombstone":
            continue
        url = f.get("url_private_download") or f.get("url_private")
        if not url:
            continue
        out.append(
            attachment_meta(
                f"file:{f['id']}",
                str(f.get("name") or f["id"]),
                post,
                size=int(f.get("size") or 0),
                mime_type=str(f["mimetype"]) if f.get("mimetype") else None,
                extra=[("download_url", str(url))],
            )
        )
    return out


class _SlackSource(Connector):
    kind: ClassVar[ConnectorKind] = "chat"
    capabilities: frozenset[Capability] = frozenset({Capability.TIMESTAMPS})

    def __init__(self) -> None:
        self._content: dict[str, bytes] = {}

    def limits(self) -> ProviderLimits:
        return SLACK_LIMITS

    def _emit(self, raw: Json, channel: ItemMeta, users: Mapping[str, Json]) -> list[ItemMeta]:
        message = slack_message(raw, channel.source_id, users)
        if message is None:
            return []
        post = post_meta(message, channel.path)
        self._content[post.source_id] = message.to_json()
        return [post, *_file_items(raw, post)]

    async def write(
        self, parent: DestRef, meta: ItemMeta, data: AsyncIterator[bytes], opts: WriteOptions
    ) -> WriteResult:
        raise ConnectorError("the Slack connector is a source only", code="READ_ONLY")

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        return []

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        return []

    async def delete(self, ref: DestRef) -> None:
        raise ConnectorError("the Slack connector is a source only", code="READ_ONLY")

    @staticmethod
    def _chunks(data: bytes, chunk_size: int) -> Iterable[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        for start in range(0, len(data), chunk_size):
            yield data[start : start + chunk_size]


class SlackConnector(_SlackSource):
    """A Slack workspace through the Web API (source only)."""

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str | None = None,
        tokens: TokenSet | None = None,
        scopes: Iterable[str] = DEFAULT_SCOPES,
        page_size: int = 200,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
        clock: Callable[[], datetime] = utcnow,
    ) -> None:
        super().__init__()
        if not 1 <= page_size <= 1000:
            raise ValueError("page_size must be in [1, 1000]")
        self.client_id = client_id
        self._client_secret = client_secret
        self.scopes = tuple(scopes)
        self._page = page_size
        self._clock = clock
        self._api = HttpApi(
            error_mapper=slack_error,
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

    # ----- OAuth ------------------------------------------------------------------------

    def authorization_url(self, redirect_uri: str, state: str) -> str:
        params = {
            "client_id": self.client_id,
            "scope": ",".join(self.scopes),
            "redirect_uri": redirect_uri,
            "state": state,
        }
        return f"{AUTH_URL}?{urlencode(params)}"

    async def _token(self, form: dict[str, str], *, refreshing: bool) -> TokenSet:
        form = {"client_id": self.client_id, **form}
        if self._client_secret:
            form["client_secret"] = self._client_secret
        response = await self._api.request(
            "POST", f"{API_URL}/oauth.v2.access", auth=False, data=form
        )
        body = response.json()
        if not isinstance(body, dict) or not body.get("ok"):
            error = str(body.get("error", "unknown")) if isinstance(body, dict) else "unknown"
            if refreshing:
                raise AuthRefreshError(f"token refresh rejected: {error}")
            raise ConnectorError(f"authorization rejected: {error}", code="AUTH_FAILED")
        tokens = token_set(body, self._clock())
        if tokens.refresh_token is None and self._api.tokens is not None:
            tokens = TokenSet(
                tokens.access_token,
                self._api.tokens.refresh_token,
                tokens.expires_at,
                tokens.scopes,
            )
        self._api.tokens = tokens
        return tokens

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        if not ctx.authorization_code:
            raise ConnectorError("no authorization code", code="AUTH_FAILED")
        form = {"code": ctx.authorization_code}
        if ctx.redirect_uri:
            form["redirect_uri"] = ctx.redirect_uri
        return await self._token(form, refreshing=False)

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        if not tokens.refresh_token:
            raise AuthRefreshError("no refresh token (token rotation is off)")
        self._api.tokens = tokens
        return await self._token(
            {"grant_type": "refresh_token", "refresh_token": tokens.refresh_token},
            refreshing=True,
        )

    # ----- Web API ----------------------------------------------------------------------

    async def _call(self, method: str, params: Mapping[str, str]) -> Json:
        response = await self._api.request("GET", f"{API_URL}/{method}", params=params)
        try:
            body = response.json()
        except ValueError:
            raise ConnectorError("Slack response is not JSON", code="PROVIDER_ERROR") from None
        if not isinstance(body, dict):
            raise ConnectorError("Slack response is not an object", code="PROVIDER_ERROR")
        if not body.get("ok"):
            retry = parse_retry_after(response.headers.get("Retry-After"))
            raise _api_error(str(body.get("error", "unknown")), retry)
        return body

    async def _paged(self, method: str, params: Mapping[str, str], key: str) -> AsyncIterator[Json]:
        cursor: str | None = None
        while True:
            query = {**params, "limit": str(self._page)} | ({"cursor": cursor} if cursor else {})
            body = await self._call(method, query)
            for value in body.get(key) or ():
                if isinstance(value, dict):
                    yield value
            cursor = (body.get("response_metadata") or {}).get("next_cursor") or None
            if not cursor:
                return

    async def _users(self) -> dict[str, Json]:
        return {str(u["id"]): u async for u in self._paged("users.list", {}, "members")}

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        users = await self._users()
        roots = set(scope.root_ids)
        params = {"types": CONVERSATION_TYPES, "exclude_archived": "false"}
        channels: list[ItemMeta] = []
        async for raw in self._paged("conversations.list", params, "channels"):
            if roots and str(raw["id"]) not in roots:
                continue
            created = raw.get("created")
            meta = channel_meta(
                str(raw["id"]),
                _channel_name(raw, users),
                _channel_type(raw),
                created_at=datetime.fromtimestamp(int(created), UTC) if created else None,
            )
            channels.append(meta)
            yield meta
        oldest = {"oldest": str(scope.modified_since.timestamp())} if scope.modified_since else {}
        for channel in channels:
            history = {"channel": channel.source_id, **oldest}
            async for raw in self._paged("conversations.history", history, "messages"):
                for meta in self._emit(raw, channel, users):
                    yield meta
                ts = str(raw.get("ts", ""))
                if int(raw.get("reply_count") or 0) > 0 and raw.get("thread_ts") == ts:
                    replies = {"channel": channel.source_id, "ts": ts, **oldest}
                    async for reply in self._paged("conversations.replies", replies, "messages"):
                        if str(reply.get("ts")) == ts:
                            continue  # the parent, already yielded
                        for meta in self._emit(reply, channel, users):
                            yield meta

    # ----- read -------------------------------------------------------------------------

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        if item.type is ItemType.FILE:
            url = item.extra.get("download_url", "")
            if urlsplit(url).scheme != "https" or urlsplit(url).hostname != FILES_HOST:
                raise ConnectorError(
                    "attachment URL is not on files.slack.com", code="INVALID_REQUEST"
                )
            async for chunk in self._api.download(url, chunk_size):
                yield chunk
            return
        if item.type is not ItemType.POST:
            raise ConnectorError("channels have no Content", code="INVALID_REQUEST")
        data = self._content.get(item.source_id)
        if data is None:
            data = await self._fetch(item)
        for chunk in self._chunks(data, chunk_size):
            yield chunk

    async def _fetch(self, item: ItemMeta) -> bytes:
        channel_id, _, ts = item.source_id.partition("/")
        parent = item.extra.get("thread_parent", "")
        thread_ts = parent.partition("/")[2] or ts
        body = await self._call(
            "conversations.replies",
            {
                "channel": channel_id,
                "ts": thread_ts,
                "latest": ts,
                "oldest": ts,
                "inclusive": "true",
                "limit": "1",
            },
        )
        users = await self._users()
        for raw in body.get("messages") or ():
            if isinstance(raw, dict) and str(raw.get("ts")) == ts:
                message = slack_message(raw, channel_id, users)
                if message is not None:
                    return message.to_json()
        raise ItemNotFoundError(f"message {item.source_id} not found")


class SlackExportConnector(_SlackSource):
    """A Slack workspace export ZIP on local disk (source only)."""

    def __init__(
        self,
        archive: Path | str,
        *,
        download_files: bool = False,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
    ) -> None:
        super().__init__()
        self.archive = Path(archive)
        self.download_files = download_files
        self._api = HttpApi(error_mapper=slack_error, transport=transport, timeout=timeout)

    async def aclose(self) -> None:
        await self._api.aclose()

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        if not zipfile.is_zipfile(self.archive):
            raise ConnectorError("not a Slack export ZIP", code="INVALID_REQUEST")
        return TokenSet(access_token="slack-export")  # noqa: S106 - marker, no credential

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        return tokens

    @staticmethod
    def _json(zf: zipfile.ZipFile, name: str) -> Any:
        try:
            with zf.open(name) as fh:
                return json.load(fh)
        except KeyError:
            return []

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        roots = set(scope.root_ids)
        with zipfile.ZipFile(self.archive) as zf:
            users = {str(u["id"]): u for u in self._json(zf, "users.json") if "id" in u}
            names = set(zf.namelist())
            conversations: list[tuple[Json, ChannelType]] = []
            for file, kind in (
                ("channels.json", "public"),
                ("groups.json", "private"),
                ("mpims.json", "group_dm"),
                ("dms.json", "dm"),
            ):
                for raw in self._json(zf, file):
                    conversations.append((raw, kind))  # type: ignore[arg-type]
            for raw, kind in conversations:
                channel_id = str(raw["id"])
                if roots and channel_id not in roots:
                    continue
                folder = str(raw.get("name") or channel_id)
                if kind == "dm":
                    members = [str(m) for m in raw.get("members") or ()]
                    label = "-".join(_user_display(users.get(m, {}))[0] or m for m in members)
                    display = f"dm-{label}" if label else f"dm-{channel_id}"
                else:
                    display = folder
                created = raw.get("created")
                channel = channel_meta(
                    channel_id,
                    display,
                    kind,
                    created_at=datetime.fromtimestamp(int(created), UTC) if created else None,
                )
                yield channel
                prefix = f"{folder if kind != 'dm' else channel_id}/"
                days = sorted(n for n in names if n.startswith(prefix) and n.endswith(".json"))
                for day in days:
                    if PurePosixPath(day).parent.name != prefix.rstrip("/"):
                        continue
                    for message in self._json(zf, day):
                        if not isinstance(message, dict):
                            continue
                        when = ts_time(message.get("ts", 0))
                        if scope.modified_since is not None and when < scope.modified_since:
                            continue
                        for meta in self._emit(message, channel, users):
                            if meta.type is ItemType.FILE and not self.download_files:
                                continue
                            yield meta

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        if item.type is ItemType.FILE:
            url = item.extra.get("download_url", "")
            if urlsplit(url).scheme != "https" or urlsplit(url).hostname != FILES_HOST:
                raise ConnectorError(
                    "attachment URL is not on files.slack.com", code="INVALID_REQUEST"
                )
            async for chunk in self._api.download(url, chunk_size, auth=False):
                yield chunk
            return
        data = self._content.get(item.source_id)
        if data is None:
            async for _ in self.enumerate(Scope(root_ids=(str(item.parent_id),))):
                pass
            data = self._content.get(item.source_id)
        if data is None:
            raise ItemNotFoundError(f"message {item.source_id} not in the export")
        for chunk in self._chunks(data, chunk_size):
            yield chunk
