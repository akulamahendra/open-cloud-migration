"""Dropbox Storage_Connector over Dropbox API v2, with team spaces (Req 3.1).

Authentication is OAuth 2.0 authorization code with PKCE and offline access
(``token_access_type=offline``), so the token endpoint returns a refresh token. A client
secret is optional: public clients rely on PKCE alone.

Team spaces: with ``team_space=True`` every API call sends ``Dropbox-API-Path-Root``
``{".tag": "root", "root": <root_namespace_id>}`` (discovered with
``users/get_current_account`` when not given), so paths start at the team space root and
team folders are visible. ``namespace_id`` instead roots paths at one namespace, such as a
team folder (``{".tag": "namespace_id", ...}``). Team-scoped apps act for a member with
``select_user`` (``Dropbox-API-Select-User``) or for an admin with ``select_admin``.

Content moves through ``content.dropboxapi.com`` with the call arguments in the
``Dropbox-API-Arg`` header. Files of 150 MiB or less use ``files/upload``; larger files, and
resumable writes, use ``upload_session/start``, ``append_v2`` and ``finish`` with pieces that
are a multiple of 4 MiB. Every write computes Dropbox's ``content_hash`` (SHA-256 over
4 MiB blocks, see :class:`DropboxContentHasher`) and checks it against the stored file.

Error mapping: 429 (and ``too_many_write_operations``) -> :class:`RateLimitedError` with
the ``Retry-After`` header or the ``retry_after`` JSON field; 503 with ``Retry-After`` ->
:class:`RateLimitedError`; other 5xx and network errors -> :class:`TransientConnectorError`;
401 (``expired_access_token``, ``invalid_access_token``) -> :class:`AuthExpiredError`;
409 ``.../not_found`` -> :class:`ItemNotFoundError`; other errors -> :class:`ConnectorError`
with a stable code. All connections require TLS 1.2 or later.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import ssl
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar, Final
from urllib.parse import urlencode, urlsplit

import httpx

from .directory_util import text_or_none
from .interface import (
    AuthContext,
    AuthExpiredError,
    AuthRefreshError,
    Capability,
    Change,
    Connector,
    ConnectorError,
    ConnectorKind,
    DestRef,
    DirectoryEntry,
    ItemMeta,
    ItemNotFoundError,
    ItemType,
    Permission,
    PermissionOutcome,
    PermissionResult,
    ProviderLimits,
    RateLimitedError,
    Scope,
    TokenSet,
    TransientConnectorError,
    VersionMeta,
    WriteAction,
    WriteOptions,
    WriteResult,
)

API_URL: Final = "https://api.dropboxapi.com/2"
CONTENT_URL: Final = "https://content.dropboxapi.com/2"
TOKEN_URL: Final = "https://api.dropboxapi.com/oauth2/token"  # noqa: S105 - endpoint URL
AUTHORIZE_URL: Final = "https://www.dropbox.com/oauth2/authorize"
DEFAULT_SCOPES: Final = (
    "account_info.read",
    "files.metadata.read",
    "files.content.read",
    "files.content.write",
    "sharing.read",
    "sharing.write",
)
HASH_ALGORITHM: Final = "dropbox_content_hash"

KIB: Final = 1024
MIB: Final = 1024 * KIB
GB: Final = 1000**3
HASH_BLOCK_SIZE: Final = 4 * MIB
"""``content_hash`` hashes the file in 4 MiB blocks."""
UPLOAD_CHUNK_UNIT: Final = 4 * MIB
"""Upload session pieces (except the last) are a multiple of 4 MiB."""
SIMPLE_UPLOAD_LIMIT: Final = 150 * MIB
"""``files/upload`` accepts up to 150 MiB, as does each upload-session request."""
MAX_UPLOAD_CHUNK: Final = 148 * MIB  # largest multiple of 4 MiB within 150 MiB
DEFAULT_UPLOAD_CHUNK: Final = 2 * UPLOAD_CHUNK_UNIT  # 8 MiB

DROPBOX_LIMITS: Final = ProviderLimits(
    max_path_length=259,  # paths must be fewer than 260 characters
    max_name_length=255,
    # "/" and "\" are always disallowed; the rest break sync on Windows clients.
    invalid_chars=frozenset('/\\<>:"|?*'),
    # Dropbox refuses these names (``disallowed_name``).
    reserved_names=frozenset(
        {"DESKTOP.INI", "THUMBS.DB", "EHTHUMBS.DB", ".DS_STORE", ".DROPBOX", ".DROPBOX.ATTR"}
    ),
    max_file_size=350 * GB,  # API upload limit
    simple_upload_limit=SIMPLE_UPLOAD_LIMIT,
)

_ROLES: Final = frozenset({"owner", "editor", "viewer", "viewer_no_comment"})
_GRANTABLE_ROLES: Final = frozenset({"editor", "viewer", "viewer_no_comment"})
_ROOT_IDS: Final = frozenset({"", "/", "root"})
_NAMESPACE_RE: Final = re.compile(r"^[0-9]{1,20}$")
_REV_RE: Final = re.compile(r"^[0-9a-f]{9,}$")
_SKIP_MARK: Final = "#ocm-skip="
_FILE_MEMBERS_LIMIT: Final = 300
_FOLDER_MEMBERS_LIMIT: Final = 1000
_REVISIONS_LIMIT: Final = 100
_SHARE_POLLS: Final = 30
# error_summary tags (a segment anywhere in the summary) -> stable codes
_TAG_CODES: Final = (
    ("reset", "INVALID_CURSOR"),
    ("conflict", "CONFLICT"),
    ("insufficient_space", "QUOTA_EXCEEDED"),
    ("malformed_path", "INVALID_NAME"),
    ("disallowed_name", "INVALID_NAME"),
    ("incorrect_offset", "INCORRECT_OFFSET"),
    ("unsupported_file", "NOT_DOWNLOADABLE"),
    ("no_write_permission", "FORBIDDEN"),
    ("insufficient_permissions", "FORBIDDEN"),
    ("too_large", "FILE_TOO_LARGE"),
)
_STATUS_CODES: Final = {400: "INVALID_REQUEST", 403: "FORBIDDEN", 409: "API_ERROR"}
_RATE_TAGS: Final = frozenset({"too_many_requests", "too_many_write_operations"})

type Json = dict[str, Any]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def tls_context() -> ssl.SSLContext:
    """Default certificate-verifying context that refuses anything older than TLS 1.2."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


# ----- content hash ----------------------------------------------------------------------


class DropboxContentHasher:
    """Incremental Dropbox ``content_hash``.

    The file is split into 4 MiB blocks (the last may be shorter), each block is hashed with
    SHA-256, the binary digests are concatenated, and the concatenation is hashed with
    SHA-256 again. An empty file has no blocks, so its hash is SHA-256 of the empty string.
    """

    __slots__ = ("_block", "_block_len", "_overall", "size")

    def __init__(self) -> None:
        self._overall = hashlib.sha256()
        self._block = hashlib.sha256()
        self._block_len = 0
        self.size = 0

    def update(self, data: bytes) -> None:
        view = memoryview(data)
        self.size += len(view)
        while view:
            if self._block_len == HASH_BLOCK_SIZE:
                self._overall.update(self._block.digest())
                self._block = hashlib.sha256()
                self._block_len = 0
            take = min(HASH_BLOCK_SIZE - self._block_len, len(view))
            self._block.update(view[:take])
            self._block_len += take
            view = view[take:]

    def hexdigest(self) -> str:
        overall = self._overall.copy()
        if self._block_len:
            overall.update(self._block.digest())
        return overall.hexdigest()


def content_hash(data: bytes) -> str:
    """Dropbox ``content_hash`` of ``data``."""
    hasher = DropboxContentHasher()
    hasher.update(data)
    return hasher.hexdigest()


def combine_block_hashes(block_digests: Iterable[bytes]) -> str:
    """Final ``content_hash`` from the per-block SHA-256 digests, in order."""
    overall = hashlib.sha256()
    for digest in block_digests:
        if len(digest) != hashlib.sha256().digest_size:
            raise ValueError("block digests must be 32-byte SHA-256 values")
        overall.update(digest)
    return overall.hexdigest()


# ----- errors ----------------------------------------------------------------------------


def parse_retry_after(value: str | None, now: datetime | None = None) -> float | None:
    """Seconds from a ``Retry-After`` header (delta-seconds or HTTP-date), or None."""
    if value is None or not value.strip():
        return None
    value = value.strip()
    try:
        seconds = float(value)
    except ValueError:
        try:
            when = parsedate_to_datetime(value)
        except (TypeError, ValueError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - (now or _utcnow())).total_seconds()
    return max(seconds, 0.0) if seconds == seconds else None  # reject NaN


def _body(response: httpx.Response) -> Json:
    try:
        return _dict(response.json())
    except ValueError:
        return {}


def _error_summary(body: Json) -> str | None:
    summary = body.get("error_summary")
    if isinstance(summary, str):
        return summary
    error = body.get("error")  # token endpoint: {"error": "invalid_grant", ...}
    if isinstance(error, str):
        return error
    tag = _dict(error).get(".tag")
    return tag if isinstance(tag, str) else None


def _summary_tags(summary: str | None) -> list[str]:
    """``"path/not_found/..."`` -> ``["path", "not_found"]``."""
    if not summary:
        return []
    return [part for part in summary.split("/") if part.strip(".")]


def _retry_after(response: httpx.Response, body: Json) -> float | None:
    seconds = parse_retry_after(response.headers.get("Retry-After"))
    if seconds is not None:
        return seconds
    for source in (_dict(body.get("error")), body):
        value = source.get("retry_after")
        if isinstance(value, int | float) and not isinstance(value, bool) and value >= 0:
            return float(value)
    return None


def error_for_response(response: httpx.Response) -> ConnectorError:
    """Map a failed Dropbox API or token-endpoint response to a :class:`ConnectorError`."""
    status = response.status_code
    body = _body(response)
    summary = _error_summary(body)
    tags = _summary_tags(summary)
    message = f"Dropbox HTTP {status}" + (f" {summary}" if summary else "")
    retry_after = _retry_after(response, body)
    if status == 401:
        if "missing_scope" in tags:
            return ConnectorError(message, code="MISSING_SCOPE")
        return AuthExpiredError(message)
    if (
        status == 429
        or _RATE_TAGS.intersection(tags)
        or (status == 503 and retry_after is not None)
    ):
        return RateLimitedError(message, retry_after=retry_after)
    if status >= 500:
        return TransientConnectorError(message)
    if "not_found" in tags:
        return ItemNotFoundError(message)
    for tag, code in _TAG_CODES:
        if tag in tags:
            return ConnectorError(message, code=code)
    return ConnectorError(message, code=_STATUS_CODES.get(status, f"HTTP_{status}"))


# ----- helpers ---------------------------------------------------------------------------


def _dict(value: object) -> Json:
    return value if isinstance(value, dict) else {}


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _join(parent_path: str, name: str) -> str:
    return parent_path.rstrip("/") + "/" + name


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _format_time(value: datetime) -> str:
    """Dropbox timestamps are UTC with whole seconds: ``2015-05-12T15:50:38Z``."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def api_arg(arg: Json) -> str:
    """``Dropbox-API-Arg`` header value: compact JSON with 0x7F and above escaped."""
    return json.dumps(arg, ensure_ascii=True, separators=(",", ":")).replace("\x7f", "\\u007f")


def _tag(raw: Json) -> str | None:
    return _str(raw.get(".tag"))


def _size_mismatch(declared: int, actual: int | str) -> ConnectorError:
    return ConnectorError(
        f"stream size {actual} differs from declared size {declared}", code="SIZE_MISMATCH"
    )


async def _read_head(data: AsyncIterator[bytes], limit: int) -> tuple[bytes, bool]:
    """Read until more than ``limit`` bytes are buffered or the stream ends."""
    buf = bytearray()
    while len(buf) <= limit:
        try:
            buf += await anext(data)
        except StopAsyncIteration:
            return bytes(buf), True
    return bytes(buf), False


async def _metered(
    data: AsyncIterator[bytes], hasher: DropboxContentHasher, declared: int
) -> AsyncIterator[bytes]:
    """Pass ``data`` through, hashing it; abort the request unless it is ``declared`` bytes."""
    async for chunk in data:
        hasher.update(chunk)
        if hasher.size > declared:
            raise _size_mismatch(declared, "more")
        yield chunk
    if hasher.size != declared:
        raise _size_mismatch(declared, hasher.size)


class DropboxConnector(Connector):
    """Dropbox (individual accounts and team spaces) through Dropbox API v2."""

    kind: ClassVar[ConnectorKind] = "storage"
    capabilities: frozenset[Capability] = frozenset(
        {
            Capability.HASH,
            Capability.VERSIONS,
            Capability.TIMESTAMPS,
            Capability.CHANGE_FEED,
            Capability.PERMISSIONS,
            Capability.RESUMABLE_UPLOAD,
        }
    )

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str | None = None,
        tokens: TokenSet | None = None,
        team_space: bool = False,
        root_namespace_id: str | None = None,
        namespace_id: str | None = None,
        select_user: str | None = None,
        select_admin: str | None = None,
        owner: str | None = None,
        org_domains: Iterable[str] = (),
        scopes: Iterable[str] = DEFAULT_SCOPES,
        upload_chunk_size: int = DEFAULT_UPLOAD_CHUNK,
        page_size: int = 500,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
        clock: Callable[[], datetime] = _utcnow,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        api_url: str = API_URL,
        content_url: str = CONTENT_URL,
        token_url: str = TOKEN_URL,
        authorize_url: str = AUTHORIZE_URL,
    ) -> None:
        if (
            upload_chunk_size <= 0
            or upload_chunk_size % UPLOAD_CHUNK_UNIT
            or upload_chunk_size > MAX_UPLOAD_CHUNK
        ):
            raise ValueError("upload_chunk_size must be a multiple of 4 MiB, at most 148 MiB")
        if not 1 <= page_size <= 2000:
            raise ValueError("page_size must be between 1 and 2000")
        if select_user and select_admin:
            raise ValueError("select_user and select_admin are mutually exclusive")
        for ns in (root_namespace_id, namespace_id):
            if ns is not None and not _NAMESPACE_RE.fullmatch(ns):
                raise ValueError(f"invalid namespace id: {ns!r}")
        for url in (api_url, content_url, token_url, authorize_url):
            if urlsplit(url).scheme != "https":
                raise ValueError(f"endpoint must use https: {url}")
        self.client_id = client_id
        self._client_secret = client_secret
        self.tokens = tokens
        self.team_space = team_space
        self.root_namespace_id = root_namespace_id
        self.namespace_id = namespace_id
        self.select_user = select_user
        self.select_admin = select_admin
        self.owner = owner
        self.org_domains = frozenset(d.lower() for d in org_domains)
        self.scopes = tuple(scopes)
        self.account_id: str | None = None
        self._chunk = upload_chunk_size
        self._page_size = page_size
        self._clock = clock
        self._sleep = sleep
        self._api = api_url.rstrip("/")
        self._content = content_url.rstrip("/")
        self._token_url = token_url
        self._authorize_url = authorize_url
        self.tls_context = tls_context()
        self._http = httpx.AsyncClient(
            transport=transport,
            verify=self.tls_context,
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
        )
        self._paths: dict[str, str] = {}  # item id -> path_lower
        self._ids: dict[str, str] = {}  # path_lower -> item id
        if select_user or select_admin:
            # A team-scoped app token: the team directory endpoints are available.
            self.capabilities = type(self).capabilities | {Capability.DIRECTORY}

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> DropboxConnector:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    @property
    def is_team(self) -> bool:
        return bool(self.team_space or self.namespace_id or self.select_user or self.select_admin)

    # ----- OAuth ------------------------------------------------------------------------

    def authorization_url(
        self,
        state: str,
        *,
        redirect_uri: str | None = None,
        code_challenge: str | None = None,
    ) -> str:
        """URL that starts the authorization-code flow with offline access (refresh token).

        ``code_challenge`` is the S256 PKCE challenge of the verifier later passed to
        :meth:`authorize` as ``ctx.params["code_verifier"]``.
        """
        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "token_access_type": "offline",
            "state": state,
        }
        if self.scopes:
            params["scope"] = " ".join(self.scopes)
        if redirect_uri:
            params["redirect_uri"] = redirect_uri
        if code_challenge:
            params |= {"code_challenge": code_challenge, "code_challenge_method": "S256"}
        return f"{self._authorize_url}?{urlencode(params)}"

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        """Exchange ``ctx.authorization_code`` (with ``code_verifier`` for PKCE) for tokens."""
        if not ctx.authorization_code:
            raise ConnectorError("no authorization code", code="INVALID_REQUEST")
        form = {"grant_type": "authorization_code", "code": ctx.authorization_code}
        if ctx.redirect_uri:
            form["redirect_uri"] = ctx.redirect_uri
        verifier = ctx.params.get("code_verifier")
        if verifier:
            form["code_verifier"] = verifier
        elif not self._client_secret:
            raise ConnectorError("PKCE code_verifier is required", code="INVALID_REQUEST")
        self.tokens = await self._token_request(form, refreshing=False)
        return self.tokens

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        if not tokens.refresh_token:
            raise AuthRefreshError("no refresh token")
        form = {"grant_type": "refresh_token", "refresh_token": tokens.refresh_token}
        new = await self._token_request(form, refreshing=True)
        if new.refresh_token is None:  # Dropbox refresh tokens are long-lived and reused
            new = TokenSet(
                new.access_token, tokens.refresh_token, new.expires_at, new.scopes or tokens.scopes
            )
        self.tokens = new
        return new

    async def _token_request(self, form: dict[str, str], *, refreshing: bool) -> TokenSet:
        form = {"client_id": self.client_id, **form}
        if self._client_secret:
            form["client_secret"] = self._client_secret
        try:
            response = await self._http.post(self._token_url, data=form)
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"token endpoint: {type(exc).__name__}") from None
        if response.status_code in (400, 401, 403):
            reason = _error_summary(_body(response)) or f"HTTP {response.status_code}"
            if refreshing:
                raise AuthRefreshError(f"token refresh rejected: {reason}")
            raise ConnectorError(f"authorization rejected: {reason}", code="AUTH_FAILED")
        if response.is_error:
            raise error_for_response(response)
        body = _body(response)
        access = _str(body.get("access_token"))
        if access is None:
            raise ConnectorError("token response has no access_token", code="AUTH_FAILED")
        expires_in = body.get("expires_in")
        expires_at = None
        if isinstance(expires_in, int | str) and str(expires_in).isdigit():
            expires_at = self._clock() + timedelta(seconds=int(expires_in))
        scope = body.get("scope")
        account_id = _str(body.get("account_id"))
        if account_id:
            self.account_id = account_id
        return TokenSet(
            access,
            _str(body.get("refresh_token")),
            expires_at,
            tuple(scope.split()) if isinstance(scope, str) else (),
        )

    # ----- enumerate and read ---------------------------------------------------------

    def limits(self) -> ProviderLimits:
        return DROPBOX_LIMITS

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        # (Dropbox path or id to list, display path, parent_id to give its children)
        queue: deque[tuple[str, str, str | None]] = deque()
        if not scope.root_ids:
            queue.append(("", "/", None))
        for root_id in scope.root_ids:
            if root_id in _ROOT_IDS:
                queue.append(("", "/", None))
                continue
            raw = await self._rpc("files/get_metadata", {"path": root_id})
            meta = self._to_meta(raw, None, None)
            if self._in_scope(meta, scope):
                yield meta
            if meta.type is ItemType.FOLDER:
                queue.append((meta.source_id, meta.path, meta.source_id))
        while queue:
            folder, folder_path, child_parent = queue.popleft()
            async for raw in self._list_folder(self._list_args(folder, recursive=False)):
                if _tag(raw) not in ("file", "folder"):
                    continue
                meta = self._to_meta(raw, _join(folder_path, str(raw["name"])), child_parent)
                if self._in_scope(meta, scope):
                    yield meta
                if meta.type is ItemType.FOLDER:
                    queue.append((meta.source_id, meta.path, meta.source_id))

    @staticmethod
    def _in_scope(meta: ItemMeta, scope: Scope) -> bool:
        return (
            scope.modified_since is None
            or meta.type.is_container
            or meta.modified_at is None
            or meta.modified_at >= scope.modified_since
        )

    def _list_args(self, path: str, *, recursive: bool, include_deleted: bool = False) -> Json:
        return {
            "path": path,
            "recursive": recursive,
            "include_deleted": include_deleted,
            "include_mounted_folders": True,
            "include_non_downloadable_files": True,
            "limit": self._page_size,
        }

    async def _list_folder(self, args: Json) -> AsyncIterator[Json]:
        page = await self._rpc("files/list_folder", args)
        while True:
            entries = page.get("entries")
            for raw in entries if isinstance(entries, list) else []:
                yield _dict(raw)
            if not page.get("has_more"):
                return
            page = await self._rpc("files/list_folder/continue", {"cursor": self._cursor(page)})

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        async for chunk in self._download({"path": item.source_id}, chunk_size):
            yield chunk

    # ----- write ------------------------------------------------------------------------

    async def write(
        self,
        parent: DestRef,
        meta: ItemMeta,
        data: AsyncIterator[bytes],
        opts: WriteOptions,
    ) -> WriteResult:
        self._check_name(parent, meta.name)
        if opts.resumable:
            self.require(Capability.RESUMABLE_UPLOAD)
        target = _join(await self._dropbox_path(parent.dest_id), meta.name)
        existing = await self._metadata_or_none(target)
        if meta.type.is_container:
            async for chunk in data:
                if chunk:
                    raise ConnectorError("containers have no Content", code="INVALID_REQUEST")
            return await self._write_folder(parent, target, existing, opts)
        prior: str | None = None
        if existing is not None and opts.conflict != "keep_both":
            if _tag(existing) != "file":
                raise ConnectorError(f"{meta.name!r} exists as a folder", code="CONFLICT")
            if opts.conflict == "skip":
                return self._result(parent, existing, "skipped")
            prior = _str(existing.get("rev"))
        commit: Json = {
            "path": target,
            "mode": "overwrite" if opts.conflict == "overwrite" else "add",
            "autorename": opts.conflict == "keep_both",
            "mute": True,
            "strict_conflict": False,
        }
        if (
            opts.preserve_timestamps
            and self.supports(Capability.TIMESTAMPS)
            and meta.modified_at is not None
        ):
            commit["client_modified"] = _format_time(meta.modified_at)
        try:
            raw = await self._upload(commit, meta, data, opts)
        except ConnectorError as exc:
            if exc.code == "CONFLICT" and opts.conflict == "skip":  # created concurrently
                current = await self._metadata_or_none(target)
                if current is not None and _tag(current) == "file":
                    return self._result(parent, current, "skipped")
            raise
        if existing is not None and opts.conflict == "overwrite":
            return self._result(parent, raw, "overwritten", prior)
        return self._result(parent, raw, "created")

    async def _upload(
        self, commit: Json, meta: ItemMeta, data: AsyncIterator[bytes], opts: WriteOptions
    ) -> Json:
        hasher = DropboxContentHasher()
        declared = meta.size if meta.size > 0 else None
        if declared is not None and declared <= SIMPLE_UPLOAD_LIMIT and not opts.resumable:
            # Known size: stream the body without buffering it.
            body: bytes | AsyncIterator[bytes] = _metered(data, hasher, declared)
            raw = await self._content_json("files/upload", commit, body, length=declared)
        else:
            head, exhausted = await _read_head(data, self._chunk)
            if exhausted and len(head) <= SIMPLE_UPLOAD_LIMIT and not (opts.resumable and head):
                if declared is not None and len(head) != declared:
                    raise _size_mismatch(declared, len(head))
                hasher.update(head)
                raw = await self._content_json("files/upload", commit, head, length=len(head))
            else:
                raw = await self._session_upload(commit, head, exhausted, data, hasher, declared)
        stored = _str(raw.get("content_hash"))
        if stored is not None and stored != hasher.hexdigest():
            raise ConnectorError("stored content_hash differs", code="INTEGRITY_MISMATCH")
        return raw

    async def _session_upload(
        self,
        commit: Json,
        head: bytes,
        exhausted: bool,
        data: AsyncIterator[bytes],
        hasher: DropboxContentHasher,
        declared: int | None,
    ) -> Json:
        buf = bytearray(head)
        offset = 0
        session_id: str | None = None
        while True:
            # Keep at least one byte beyond a full piece, so the last piece goes with finish.
            while len(buf) <= self._chunk and not exhausted:
                try:
                    buf += await anext(data)
                except StopAsyncIteration:
                    exhausted = True
            if len(buf) > self._chunk:
                piece = bytes(buf[: self._chunk])
                del buf[: self._chunk]
                if declared is not None and offset + len(piece) >= declared:
                    raise _size_mismatch(declared, "more")
                hasher.update(piece)
                if session_id is None:
                    session_id = await self._session_start(piece)
                else:
                    arg = {"cursor": {"session_id": session_id, "offset": offset}, "close": False}
                    await self._content_json("files/upload_session/append_v2", arg, piece)
                offset += len(piece)
                continue
            last = bytes(buf)
            if declared is not None and offset + len(last) != declared:
                raise _size_mismatch(declared, offset + len(last))
            hasher.update(last)
            if session_id is None:
                session_id = await self._session_start(b"")
            arg = {"cursor": {"session_id": session_id, "offset": offset}, "commit": commit}
            return await self._content_json("files/upload_session/finish", arg, last)

    async def _session_start(self, piece: bytes) -> str:
        raw = await self._content_json("files/upload_session/start", {"close": False}, piece)
        session_id = _str(raw.get("session_id"))
        if session_id is None:
            raise ConnectorError("upload session has no session_id", code="INVALID_RESPONSE")
        return session_id

    async def _write_folder(
        self, parent: DestRef, target: str, existing: Json | None, opts: WriteOptions
    ) -> WriteResult:
        keep_both = opts.conflict == "keep_both"
        if existing is not None and not keep_both:
            if _tag(existing) != "folder":
                raise ConnectorError(f"{target!r} exists as a file", code="CONFLICT")
            return self._result(parent, existing, "skipped")  # folders merge
        try:
            body = await self._rpc(
                "files/create_folder_v2", {"path": target, "autorename": keep_both}
            )
        except ConnectorError as exc:
            if exc.code != "CONFLICT" or keep_both:
                raise
            current = await self._metadata_or_none(target)
            if current is None or _tag(current) != "folder":
                raise
            return self._result(parent, current, "skipped")
        raw = {".tag": "folder", **_dict(body.get("metadata"))}
        return self._result(parent, raw, "created")

    def _check_name(self, parent: DestRef, name: str) -> None:
        lim = DROPBOX_LIMITS
        if (
            not name
            or name in (".", "..")
            or name != name.strip()
            or "\x00" in name
            or any(ch in lim.invalid_chars for ch in name)
            or name.upper() in lim.reserved_names
            or (lim.max_name_length is not None and len(name) > lim.max_name_length)
        ):
            raise ConnectorError(f"invalid name {name!r}", code="INVALID_NAME")
        path = _join(parent.path or "/", name)
        if len(path) > lim.max_path_length:
            raise ConnectorError(f"path too long: {len(path)}", code="PATH_TOO_LONG")

    def _result(
        self,
        parent: DestRef,
        raw: Json,
        action: WriteAction,
        prior_version_id: str | None = None,
    ) -> WriteResult:
        self._remember(raw)
        is_file = _tag(raw) == "file"
        digest = _str(raw.get("content_hash")) if is_file else None
        size = raw.get("size")
        return WriteResult(
            ref=DestRef(str(raw["id"]), _join(parent.path or "/", str(raw["name"]))),
            action=action,
            size=size if isinstance(size, int) and is_file else 0,
            hash=digest,
            hash_algorithm=HASH_ALGORITHM if digest else None,
            prior_version_id=prior_version_id,
        )

    async def _metadata_or_none(self, path: str) -> Json | None:
        try:
            return await self._rpc("files/get_metadata", {"path": path})
        except ItemNotFoundError:
            return None

    async def _dropbox_path(self, ref_id: str) -> str:
        """API path for a DestRef id: ``""`` for the root, ids resolved to ``path_lower``."""
        if ref_id in _ROOT_IDS:
            return ""
        if ref_id.startswith(("/", "ns:")):
            return ref_id.rstrip("/")
        if not ref_id.startswith("id:"):
            raise ConnectorError(f"not a Dropbox id or path: {ref_id!r}", code="INVALID_REQUEST")
        if ref_id not in self._paths:
            raw = await self._rpc("files/get_metadata", {"path": ref_id})
            self._remember(raw)
            if ref_id not in self._paths:
                raise ConnectorError("metadata has no path_lower", code="INVALID_RESPONSE")
        return self._paths[ref_id]

    # ----- permissions ----------------------------------------------------------------

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        """Members of a file, or of a shared folder (inherited when the parent is shared)."""
        self.require(Capability.PERMISSIONS)
        if item.type is ItemType.FILE:
            endpoint = "sharing/list_file_members"
            args: Json = {
                "file": item.source_id,
                "include_inherited": True,
                "limit": _FILE_MEMBERS_LIMIT,
            }
            inherited = False
        else:
            shared = item.extra.get("shared_folder_id")
            inherited = shared is None
            shared = shared or item.extra.get("parent_shared_folder_id")
            if not shared:
                return []
            endpoint = "sharing/list_folder_members"
            args = {"shared_folder_id": shared, "limit": _FOLDER_MEMBERS_LIMIT}
        perms: list[Permission] = []
        page = await self._rpc(endpoint, args)
        while True:
            perms.extend(self._members(page, inherited))
            cursor = _str(page.get("cursor"))
            if cursor is None:
                return perms
            page = await self._rpc(f"{endpoint}/continue", {"cursor": cursor})

    def _members(self, page: Json, inherited: bool) -> list[Permission]:
        perms: list[Permission] = []
        for key in ("users", "groups", "invitees"):
            entries = page.get(key)
            for entry in entries if isinstance(entries, list) else []:
                entry = _dict(entry)
                role = _tag(_dict(entry.get("access_type")))
                if role not in _ROLES:
                    continue
                is_inherited = inherited or entry.get("is_inherited") is True
                if key == "groups":
                    name = _str(_dict(entry.get("group")).get("group_name"))
                    if name:
                        perms.append(Permission(name, role, "group", inherited=is_inherited))
                    continue
                ident = _dict(entry.get("user" if key == "users" else "invitee"))
                email = _str(ident.get("email"))
                if email:
                    external = self._is_external(email, ident.get("same_team"))
                    perms.append(
                        Permission(email, role, "user", external=external, inherited=is_inherited)
                    )
        return perms

    def _is_external(self, email: str, same_team: object) -> bool:
        if self.org_domains and "@" in email:
            return email.rsplit("@", 1)[1].lower() not in self.org_domains
        return self.is_team and same_team is False

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        """Add members with ``add_file_member`` or ``add_folder_member``.

        ``notify=False`` sends ``quiet=true``. A folder that is not yet shared is shared
        first. ``owner`` cannot be granted, so it is downgraded to ``editor``. ``anyone`` and
        ``domain`` principals get a public or team shared link. Groups need a Dropbox group
        id (``g:...``) as principal, otherwise they are ``skipped_unmapped``.
        """
        self.require(Capability.PERMISSIONS)
        target: Json | None = None
        shared_folder_id: str | None = None
        results: list[PermissionResult] = []
        for perm in perms:
            downgraded = perm.role == "owner"
            role = "editor" if downgraded else perm.role
            if role not in _GRANTABLE_ROLES:
                results.append(PermissionResult(perm.principal, perm.role, "failed"))
                continue
            if perm.principal_type == "group" and not perm.principal.startswith("g:"):
                results.append(PermissionResult(perm.principal, perm.role, "skipped_unmapped"))
                continue
            try:
                if target is None:
                    target = await self._rpc("files/get_metadata", {"path": ref.dest_id})
                applied_id: str | None = None
                sent = False
                if perm.principal_type in ("anyone", "domain"):
                    applied_id = await self._create_link(ref, perm, role)
                elif _tag(target) == "file":
                    await self._add_file_member(ref, perm, role, notify)
                    sent = notify
                else:
                    if shared_folder_id is None:
                        shared_folder_id = await self._shared_folder_id(target)
                    await self._add_folder_member(shared_folder_id, perm, role, notify)
                    sent = notify
            except ConnectorError as exc:
                if exc.retryable or isinstance(exc, AuthExpiredError | ItemNotFoundError):
                    raise
                results.append(PermissionResult(perm.principal, perm.role, "failed"))
                continue
            outcome: PermissionOutcome = "downgraded" if downgraded else "applied"
            results.append(PermissionResult(perm.principal, role, outcome, applied_id, sent))
        return results

    @staticmethod
    def _selector(perm: Permission) -> Json:
        if perm.principal_type == "group":
            return {".tag": "dropbox_id", "dropbox_id": perm.principal}
        return {".tag": "email", "email": perm.principal}

    async def _add_file_member(
        self, ref: DestRef, perm: Permission, role: str, notify: bool
    ) -> None:
        body = {
            "file": ref.dest_id,
            "members": [self._selector(perm)],
            "quiet": not notify,
            "access_level": role,
            "add_message_as_comment": False,
        }
        response = await self._rpc_any("sharing/add_file_member", body)
        for entry in response if isinstance(response, list) else []:
            result = _dict(_dict(entry).get("result"))
            if result and _tag(result) != "success":
                raise ConnectorError(f"member not added: {_tag(result)}", code="MEMBER_ERROR")

    async def _add_folder_member(
        self, shared_folder_id: str, perm: Permission, role: str, notify: bool
    ) -> None:
        body = {
            "shared_folder_id": shared_folder_id,
            "members": [{"member": self._selector(perm), "access_level": role}],
            "quiet": not notify,
        }
        await self._rpc_any("sharing/add_folder_member", body)

    async def _shared_folder_id(self, folder: Json) -> str:
        """The folder's shared_folder_id, sharing the folder first when needed."""
        existing = _str(_dict(folder.get("sharing_info")).get("shared_folder_id"))
        if existing is None:
            existing = _str(folder.get("shared_folder_id"))
        if existing is not None:
            return existing
        launch = await self._rpc(
            "sharing/share_folder",
            {"path": str(folder["id"]), "force_async": False, "access_inheritance": "inherit"},
        )
        job_id: str | None = None
        for _ in range(_SHARE_POLLS):
            tag = _tag(launch)
            if tag == "async_job_id":
                job_id = _str(launch.get("async_job_id"))
            if tag in ("async_job_id", "in_progress"):
                if job_id is None:
                    raise ConnectorError("share job has no id", code="INVALID_RESPONSE")
                await self._sleep(1.0)
                launch = await self._rpc("sharing/check_share_job_status", {"async_job_id": job_id})
                continue
            shared = _str(launch.get("shared_folder_id"))
            if tag in (None, "complete") and shared is not None:
                return shared
            raise ConnectorError(f"share_folder failed: {tag}", code="SHARE_FAILED")
        raise ConnectorError("share_folder did not finish", code="SHARE_FAILED")

    async def _create_link(self, ref: DestRef, perm: Permission, role: str) -> str | None:
        settings = {
            "audience": "public" if perm.principal_type == "anyone" else "team",
            "access": "editor" if role == "editor" else "viewer",
        }
        raw = await self._rpc(
            "sharing/create_shared_link_with_settings", {"path": ref.dest_id, "settings": settings}
        )
        return _str(raw.get("url"))

    # ----- delete and versions --------------------------------------------------------

    async def delete(self, ref: DestRef) -> None:
        if ref.dest_id in _ROOT_IDS:
            raise ConnectorError("cannot delete the root", code="INVALID_REQUEST")
        await self._rpc("files/delete_v2", {"path": ref.dest_id})
        path = self._paths.pop(ref.dest_id, None)
        if path is not None:
            self._ids.pop(path, None)

    async def list_versions(self, item: ItemMeta) -> list[VersionMeta]:
        """Prior revisions, oldest first. Dropbox lists newest first, current included."""
        self.require(Capability.VERSIONS)
        mode = "id" if item.source_id.startswith("id:") else "path"
        body = await self._rpc(
            "files/list_revisions",
            {"path": item.source_id, "mode": mode, "limit": _REVISIONS_LIMIT},
        )
        entries = body.get("entries")
        raws = [_dict(e) for e in entries] if isinstance(entries, list) else []
        prior = raws[1:]
        prior.reverse()
        versions = []
        for raw in prior:
            digest = _str(raw.get("content_hash"))
            size = raw.get("size")
            versions.append(
                VersionMeta(
                    version_id=str(raw["rev"]),
                    size=size if isinstance(size, int) else 0,
                    hash=digest,
                    hash_algorithm=HASH_ALGORITHM if digest else None,
                    modified_at=_parse_time(raw.get("server_modified")),
                )
            )
        return versions

    async def read_version(
        self, item: ItemMeta, version_id: str, chunk_size: int
    ) -> AsyncIterator[bytes]:
        self.require(Capability.VERSIONS)
        async for chunk in self._download({"path": f"rev:{self._rev(version_id)}"}, chunk_size):
            yield chunk

    async def restore_version(self, ref: DestRef, version_id: str) -> None:
        self.require(Capability.VERSIONS)
        rev = self._rev(version_id)
        raw = await self._rpc(
            "files/restore", {"path": await self._dropbox_path(ref.dest_id), "rev": rev}
        )
        self._remember({".tag": "file", **raw})

    @staticmethod
    def _rev(version_id: str) -> str:
        if not _REV_RE.fullmatch(version_id):
            raise ConnectorError(f"invalid revision {version_id!r}", code="INVALID_REQUEST")
        return version_id

    # ----- change feed ------------------------------------------------------------------

    async def latest_cursor(self) -> str:
        """Cursor for "now" (``list_folder/get_latest_cursor``): changes() after it reports
        only later changes. Use it to start a delta feed after a full enumerate."""
        self.require(Capability.CHANGE_FEED)
        args = self._list_args("", recursive=True, include_deleted=True)
        return self._cursor(await self._rpc("files/list_folder/get_latest_cursor", args))

    async def changes(self, cursor: str | None) -> AsyncIterator[Change]:
        """Changes after ``cursor`` via ``list_folder/continue``.

        Without a cursor the whole tree is listed (recursively) and reported as ``created``;
        later passes report ``modified`` or ``deleted`` (Dropbox does not mark creations).
        Each change's cursor resumes after it: the page's returned cursor for its last entry,
        otherwise the cursor that fetched the page with a ``#ocm-skip=n`` suffix (an empty
        base restarts the initial listing). A deleted entry has no id, so its source_id is
        the id seen earlier for that path, else its ``path_lower``. An expired cursor raises
        ``INVALID_CURSOR``.
        """
        self.require(Capability.CHANGE_FEED)
        initial = cursor is None
        if cursor is None:
            base, skip = "", 0
        else:
            base, skip = self._decode_cursor(cursor)
            initial = base == ""
        if base == "":
            page = await self._rpc("files/list_folder", self._list_args("", recursive=True))
        else:
            page = await self._rpc("files/list_folder/continue", {"cursor": base})
        while True:
            entries = page.get("entries")
            entries = entries if isinstance(entries, list) else []
            after = self._cursor(page)
            for index in range(skip, len(entries)):
                last = index == len(entries) - 1
                position = after if last else f"{base}{_SKIP_MARK}{index + 1}"
                change = self._change(_dict(entries[index]), position, initial)
                if change is not None:
                    yield change
            if not page.get("has_more"):
                return
            base, skip = after, 0
            page = await self._rpc("files/list_folder/continue", {"cursor": after})

    @staticmethod
    def _decode_cursor(cursor: str) -> tuple[str, int]:
        base, mark, skip = cursor.partition(_SKIP_MARK)
        try:
            count = int(skip) if mark else 0
        except ValueError:
            raise ConnectorError("invalid change cursor", code="INVALID_CURSOR") from None
        if count < 0 or (not base and not mark) or "#" in base:
            raise ConnectorError("invalid change cursor", code="INVALID_CURSOR")
        return base, count

    def _change(self, raw: Json, cursor: str, initial: bool) -> Change | None:
        tag = _tag(raw)
        path_lower = _str(raw.get("path_lower"))
        if tag == "deleted":
            if path_lower is None:
                return None
            source_id = self._ids.pop(path_lower, None) or path_lower
            self._paths.pop(source_id, None)
            return Change("deleted", source_id, cursor)
        if tag not in ("file", "folder"):
            return None
        parent_id = None
        if path_lower is not None:
            parent_id = self._ids.get(path_lower.rsplit("/", 1)[0])
        meta = self._to_meta(raw, None, parent_id)
        return Change("created" if initial else "modified", meta.source_id, cursor, meta)

    # ----- metadata -------------------------------------------------------------------

    def _remember(self, raw: Json) -> None:
        item_id = _str(raw.get("id"))
        path_lower = _str(raw.get("path_lower"))
        if item_id and path_lower:
            self._paths[item_id] = path_lower
            self._ids[path_lower] = item_id

    def _to_meta(self, raw: Json, path: str | None, parent_id: str | None) -> ItemMeta:
        folder = _tag(raw) == "folder"
        self._remember(raw)
        name = str(raw["name"])
        if path is None:
            path = _str(raw.get("path_display")) or "/" + name
        digest = None if folder else _str(raw.get("content_hash"))
        size = raw.get("size")
        extra = {
            key: value
            for key in ("rev", "server_modified", "path_lower")
            if (value := _str(raw.get(key))) is not None
        }
        sharing = _dict(raw.get("sharing_info"))
        for key in ("shared_folder_id", "parent_shared_folder_id"):
            value = _str(sharing.get(key)) or _str(raw.get(key))
            if value is not None:
                extra[key] = value
        if raw.get("is_downloadable") is False:
            extra["is_downloadable"] = "false"
        export_as = _str(_dict(raw.get("export_info")).get("export_as"))
        if export_as is not None:
            extra["export_as"] = export_as
        return ItemMeta(
            source_id=str(raw["id"]),
            name=name,
            path=path,
            type=ItemType.FOLDER if folder else ItemType.FILE,
            parent_id=parent_id,
            size=size if isinstance(size, int) and not folder else 0,
            hash=digest,
            hash_algorithm=HASH_ALGORITHM if digest else None,
            modified_at=_parse_time(raw.get("client_modified") or raw.get("server_modified")),
            owner=self.owner,
            extra=extra,
        )

    # ----- HTTP ---------------------------------------------------------------------------

    @staticmethod
    def _cursor(page: Json) -> str:
        cursor = _str(page.get("cursor"))
        if cursor is None or "#" in cursor:
            raise ConnectorError("listing has no usable cursor", code="INVALID_RESPONSE")
        return cursor

    # ----- directory (Req 5.1) -----

    async def list_users(self) -> AsyncIterator[DirectoryEntry]:
        """Team members (``team/members/list_v2``; needs ``members.read``).

        Available only with a team-scoped token (``select_user`` or ``select_admin`` set).
        Members whose status is not ``active`` (invited, suspended, removed) are inactive.
        """
        self.require(Capability.DIRECTORY)
        async for raw in self._team_pages(
            "team/members/list_v2", "team/members/list/continue_v2", "members"
        ):
            profile = _dict(raw.get("profile"))
            principal_id = text_or_none(profile.get("team_member_id"))
            if principal_id is None:
                continue
            status = _str(_dict(profile.get("status")).get(".tag"))
            yield DirectoryEntry(
                principal_id=principal_id,
                kind="user",
                email=text_or_none(profile.get("email")),
                display_name=text_or_none(_dict(profile.get("name")).get("display_name")),
                active=status == "active",
                extra={"status": status} if status else {},
            )

    async def list_groups(self) -> AsyncIterator[DirectoryEntry]:
        """Team groups (``team/groups/list``; needs ``groups.read``). Groups have no email."""
        self.require(Capability.DIRECTORY)
        async for raw in self._team_pages(
            "team/groups/list", "team/groups/list/continue", "groups"
        ):
            principal_id = text_or_none(raw.get("group_id"))
            if principal_id is None:
                continue
            yield DirectoryEntry(
                principal_id=principal_id,
                kind="group",
                display_name=text_or_none(raw.get("group_name")),
            )

    async def _team_pages(self, first: str, then: str, key: str) -> AsyncIterator[Json]:
        """Entries of a cursor-paginated team endpoint (no Path-Root or Select headers)."""
        page = await self._rpc(
            first, {"limit": min(self._page_size, 1000)}, path_root=False, select=False
        )
        while True:
            for raw in page.get(key) or []:
                if isinstance(raw, dict):
                    yield raw
            cursor = _str(page.get("cursor"))
            if page.get("has_more") is not True or cursor is None:
                return
            page = await self._rpc(then, {"cursor": cursor}, path_root=False, select=False)

    def _auth_headers(self, *, select: bool = True) -> dict[str, str]:
        if self.tokens is None or not self.tokens.access_token:
            raise AuthExpiredError("not authorized")
        headers = {"Authorization": f"Bearer {self.tokens.access_token}"}
        if not select:  # team endpoints act as the team, not a member
            return headers
        if self.select_user:
            headers["Dropbox-API-Select-User"] = self.select_user
        elif self.select_admin:
            headers["Dropbox-API-Select-Admin"] = self.select_admin
        return headers

    async def path_root(self) -> Json | None:
        """The ``Dropbox-API-Path-Root`` value, discovering the team root when needed."""
        if self.namespace_id:
            return {".tag": "namespace_id", "namespace_id": self.namespace_id}
        if not self.team_space:
            return None
        if self.root_namespace_id is None:
            account = await self._rpc("users/get_current_account", None, path_root=False)
            root_id = _str(_dict(account.get("root_info")).get("root_namespace_id"))
            if root_id is None or not _NAMESPACE_RE.fullmatch(root_id):
                raise ConnectorError("account has no root namespace", code="INVALID_RESPONSE")
            self.root_namespace_id = root_id
        return {".tag": "root", "root": self.root_namespace_id}

    async def _send(
        self,
        url: str,
        *,
        stream: bool = False,
        path_root: bool = True,
        select: bool = True,
        content: bytes | AsyncIterator[bytes] | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """POST one request; return the response or raise the mapped error.

        With ``stream=True`` the caller must close the response.
        """
        all_headers = {**(headers or {}), **self._auth_headers(select=select)}
        if path_root:
            root = await self.path_root()
            if root is not None:
                all_headers["Dropbox-API-Path-Root"] = api_arg(root)
        request = self._http.build_request("POST", url, content=content, headers=all_headers)
        try:
            response = await self._http.send(request, stream=True)
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"network error: {type(exc).__name__}") from None
        try:
            if response.is_error:
                await response.aread()
                raise error_for_response(response)
            if not stream:
                await response.aread()
        except httpx.TransportError as exc:
            await response.aclose()
            raise TransientConnectorError(f"network error: {type(exc).__name__}") from None
        except BaseException:
            await response.aclose()
            raise
        if not stream:
            await response.aclose()
        return response

    @staticmethod
    def _parse(response: httpx.Response) -> object:
        if not response.content:
            return None
        try:
            return response.json()
        except ValueError:
            raise ConnectorError("invalid JSON from Dropbox", code="INVALID_RESPONSE") from None

    async def _rpc_any(
        self, endpoint: str, body: Json | None, *, path_root: bool = True, select: bool = True
    ) -> object:
        """RPC endpoint call: JSON body (``null`` when there are no arguments)."""
        content = json.dumps(body, separators=(",", ":")).encode()
        response = await self._send(
            f"{self._api}/{endpoint}",
            path_root=path_root,
            select=select,
            content=content,
            headers={"Content-Type": "application/json"},
        )
        return self._parse(response)

    async def _rpc(
        self, endpoint: str, body: Json | None, *, path_root: bool = True, select: bool = True
    ) -> Json:
        return _dict(await self._rpc_any(endpoint, body, path_root=path_root, select=select))

    async def _content_json(
        self,
        endpoint: str,
        arg: Json,
        content: bytes | AsyncIterator[bytes],
        *,
        length: int | None = None,
    ) -> Json:
        """Content-upload endpoint call: arguments in ``Dropbox-API-Arg``, bytes as body."""
        headers = {"Dropbox-API-Arg": api_arg(arg), "Content-Type": "application/octet-stream"}
        if length is not None:
            headers["Content-Length"] = str(length)
        response = await self._send(f"{self._content}/{endpoint}", content=content, headers=headers)
        return _dict(self._parse(response))

    async def _download(self, arg: Json, chunk_size: int) -> AsyncIterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        response = await self._send(
            f"{self._content}/files/download",
            stream=True,
            headers={"Dropbox-API-Arg": api_arg(arg)},
        )
        try:
            async for chunk in response.aiter_bytes(chunk_size):
                yield chunk
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"download interrupted: {type(exc).__name__}") from None
        finally:
            await response.aclose()
