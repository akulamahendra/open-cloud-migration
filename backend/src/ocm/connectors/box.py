"""Box Storage_Connector over the Box Content API v2.0 (Req 3.1).

Authentication:

* OAuth 2.0 authorization code and refresh tokens. Box rotates refresh tokens: each
  refresh returns a new one and invalidates the old one.
* Client Credentials Grant (CCG) for admin migrations, with ``box_subject_type`` set to
  ``enterprise`` (the service account) or ``user``. CCG has no refresh token, so
  :meth:`BoxConnector.refresh` requests a new token.

``as_user`` sends the ``As-User`` header so an admin or service-account token acts as one
managed user. The bearer token and ``As-User`` go to ``api.box.com`` and
``upload.box.com`` only. Download redirects (``dl.boxcloud.com``) are pre-authenticated
and get neither.

Uploads go to ``upload.box.com``: a multipart upload for files up to 50 MiB, else a
chunked upload session (part size from the session, a SHA-1 ``Digest`` per part and a
whole-file SHA-1 on commit). Conflicts are found by the upload preflight check
(``OPTIONS /files/content``) and by ``409 item_name_in_use``: ``overwrite`` uploads a new
version, ``keep_both`` picks a free ``name (n).ext``, and ``skip`` returns the existing
file. A chunked upload needs the file size up front, so a stream above 50 MiB must come
with ``ItemMeta.size``.

The change feed is the user event stream (``/events``, ``stream_type=changes``). The first
pass (``cursor=None``) reads the current stream position, then reports every item as
``created`` with that position as its cursor. An interrupted first pass must restart from
``None``. Box keeps events for a limited time, so a very old cursor can miss changes.

Error mapping: 401 -> :class:`AuthExpiredError`; 429 -> :class:`RateLimitedError` (with
``Retry-After``); 5xx (except 507) and network errors -> :class:`TransientConnectorError`;
404 -> :class:`ItemNotFoundError`; ``409 item_name_in_use`` -> :class:`BoxConflictError`;
other statuses -> :class:`ConnectorError` with a stable code. All connections require
TLS 1.2 or later.

Web links (``type=web_link``) have no Content and are not enumerated. Box Notes are
reported with :data:`BOX_NOTE_MIME` so a feature fallback can export or skip them.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import dataclasses
import hashlib
import json
import mimetypes
import re
import ssl
from collections import deque
from collections.abc import AsyncIterator, Awaitable, Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar, Final, Literal
from urllib.parse import quote, urlencode, urlsplit

import httpx

from .directory_util import text_or_none
from .interface import (
    AuthContext,
    AuthExpiredError,
    AuthRefreshError,
    Capability,
    Change,
    ChangeKind,
    ConflictPolicy,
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

API_URL: Final = "https://api.box.com/2.0"
UPLOAD_URL: Final = "https://upload.box.com/api/2.0"
AUTHORIZE_URL: Final = "https://account.box.com/api/oauth2/authorize"
TOKEN_URL: Final = "https://api.box.com/oauth2/token"  # noqa: S105 - URL, not a secret
HASH_ALGORITHM: Final = "sha1"
ROOT_FOLDER_ID: Final = "0"
BOX_NOTE_MIME: Final = "application/vnd.box.boxnote"
"""Marks Box Notes (``.boxnote``), which other providers cannot open (Req 3.3)."""

KIB: Final = 1024
MIB: Final = 1024 * KIB
SIMPLE_UPLOAD_LIMIT: Final = 50 * MIB
"""Multipart upload accepts files up to 50 MB; larger files use a chunked upload session."""
CHUNKED_UPLOAD_MIN: Final = 20 * MIB
"""Box rejects upload sessions for files smaller than 20 MB."""
MAX_NAME_LENGTH: Final = 255
MAX_PATH_LENGTH: Final = 32_767
"""Box documents no path length limit; this bound only rejects absurd paths."""
MAX_PAGE_SIZE: Final = 1000
MAX_RENAMES: Final = 100

ITEM_FIELDS: Final = ",".join(
    (
        "type",
        "id",
        "name",
        "size",
        "sha1",
        "etag",
        "sequence_id",
        "parent",
        "path_collection",
        "created_at",
        "modified_at",
        "content_created_at",
        "content_modified_at",
        "owned_by",
        "file_version",
        "version_number",
        "extension",
        "item_status",
    )
)
COLLABORATION_FIELDS: Final = "id,role,status,accessible_by,invite_email,item"

_CONTROL_CHARS: Final = frozenset(chr(c) for c in (*range(32), 127))
BOX_LIMITS: Final = ProviderLimits(
    max_path_length=MAX_PATH_LENGTH,
    max_name_length=MAX_NAME_LENGTH,
    invalid_chars=frozenset("/\\") | _CONTROL_CHARS,
    reserved_names=frozenset({".", ".."}),
    max_file_size=None,  # depends on the account plan; pass max_file_size to the connector
    simple_upload_limit=SIMPLE_UPLOAD_LIMIT,
)
"""Box names: at most 255 characters, no ``/``, ``\\`` or control characters, not ``.`` or
``..``, and no leading or trailing spaces (checked on write)."""

BOX_ROLES: Final = frozenset(
    {
        "editor",
        "viewer",
        "previewer",
        "uploader",
        "previewer uploader",
        "viewer uploader",
        "co-owner",
    }
)
"""Roles a collaboration can grant. Ownership cannot be granted by collaboration."""
_ROLE_ALIASES: Final[Mapping[str, tuple[str, bool]]] = {
    # role -> (Box role, downgraded)
    "owner": ("co-owner", True),
    "organizer": ("co-owner", True),
    "writer": ("editor", False),
    "write": ("editor", False),
    "reader": ("viewer", False),
    "read": ("viewer", False),
    "commenter": ("viewer", True),
}

_CREATED_EVENTS: Final = frozenset({"ITEM_CREATE", "ITEM_COPY", "ITEM_UNDELETE_VIA_TRASH"})
_MODIFIED_EVENTS: Final = frozenset(
    {"ITEM_UPLOAD", "ITEM_RENAME", "ITEM_MOVE", "ITEM_MODIFY", "ITEM_MAKE_CURRENT_VERSION"}
)
_DELETED_EVENTS: Final = frozenset({"ITEM_TRASH"})
_ID_RE: Final = re.compile(r"^[0-9]{1,32}$")
_POSITION_RE: Final = re.compile(r"^[0-9]{1,40}$")
_SKIP_MARK: Final = "#ocm-skip="
_REDIRECTS: Final = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS: Final = 3
_BOX_CODES: Final = {
    "item_name_in_use": "CONFLICT",
    "item_name_invalid": "INVALID_NAME",
    "item_name_too_long": "INVALID_NAME",
    "storage_limit_exceeded": "QUOTA_EXCEEDED",
    "file_size_limit_exceeded": "FILE_TOO_LARGE",
    "access_denied_insufficient_permissions": "FORBIDDEN",
    "access_denied_item_locked": "LOCKED",
    "bad_digest": "HASH_MISMATCH",
    "precondition_failed": "PRECONDITION_FAILED",
    "user_already_collaborator": "ALREADY_EXISTS",
}
_STATUS_CODES: Final = {
    400: "INVALID_REQUEST",
    403: "FORBIDDEN",
    409: "CONFLICT",
    410: "GONE",
    412: "PRECONDITION_FAILED",
    413: "FILE_TOO_LARGE",
    416: "INVALID_RANGE",
    423: "LOCKED",
    507: "QUOTA_EXCEEDED",
}

type Json = dict[str, Any]
SubjectType = Literal["enterprise", "user"]


def _utcnow() -> datetime:
    return datetime.now(UTC)


def tls_context() -> ssl.SSLContext:
    """Default certificate-verifying context that refuses anything older than TLS 1.2."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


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


class BoxConflictError(ConnectorError):
    """``409 item_name_in_use``. ``conflict`` is the existing item Box reported, if any."""

    code = "CONFLICT"

    def __init__(self, message: str = "", *, conflict: Json | None = None) -> None:
        super().__init__(message)
        self.conflict = conflict


def error_for_response(response: httpx.Response) -> ConnectorError:
    """Map a failed Box API, upload or token-endpoint response to a :class:`ConnectorError`."""
    status = response.status_code
    body = _body(response)
    box_code = body.get("code")
    box_code = box_code if isinstance(box_code, str) else None
    token_error = body.get("error")  # token endpoint: {"error": "invalid_grant"}
    detail = box_code or (token_error if isinstance(token_error, str) else None)
    message = f"Box HTTP {status}" + (f" {detail}" if detail else "")
    if status == 401:
        return AuthExpiredError(message)
    if status == 429:
        return RateLimitedError(
            message, retry_after=parse_retry_after(response.headers.get("Retry-After"))
        )
    if status == 404:
        return ItemNotFoundError(message)
    if status >= 500 and status != 507:
        return TransientConnectorError(message)
    if box_code == "item_name_in_use":
        return BoxConflictError(message, conflict=_first_conflict(body))
    code = _BOX_CODES.get(box_code or "") or _STATUS_CODES.get(status, f"HTTP_{status}")
    return ConnectorError(message, code=code)


def _body(response: httpx.Response) -> Json:
    try:
        return _dict(response.json())
    except ValueError:
        return {}


def _first_conflict(body: Json) -> Json | None:
    conflicts = _dict(body.get("context_info")).get("conflicts")
    if isinstance(conflicts, list):
        conflicts = conflicts[0] if conflicts else None
    return conflicts if isinstance(conflicts, dict) else None


def _dict(value: object) -> Json:
    return value if isinstance(value, dict) else {}


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _format_time(value: datetime) -> str:
    """RFC 3339 without fractional seconds, as Box expects (``2024-01-02T03:04:05+00:00``)."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).replace(microsecond=0).isoformat()


def _join(parent_path: str, name: str) -> str:
    return parent_path.rstrip("/") + "/" + name


def _sha1_b64(digest: bytes) -> str:
    return base64.b64encode(digest).decode("ascii")


def numbered_name(name: str, n: int, *, folder: bool = False) -> str:
    """``report.pdf`` -> ``report (n).pdf`` (folders: ``Docs (n)``), within 255 characters."""
    stem, ext = name, ""
    if not folder:
        dot = name.rfind(".")
        if dot > 0:
            stem, ext = name[:dot], name[dot:]
    suffix = f" ({n})"
    room = MAX_NAME_LENGTH - len(suffix) - len(ext)
    if room < 1:
        ext, room = "", MAX_NAME_LENGTH - len(suffix)
    return (stem[:room].rstrip() or stem[:room]) + suffix + ext


def _path_from_collection(raw: Json) -> str:
    """Path of ``raw`` from the user's root ("All Files", id 0), from ``path_collection``."""
    entries = _dict(raw.get("path_collection")).get("entries")
    names = []
    for index, entry in enumerate(entries if isinstance(entries, list) else []):
        entry = _dict(entry)
        if index == 0 and str(entry.get("id")) == ROOT_FOLDER_ID:
            continue
        names.append(str(entry.get("name", "")))
    return "/" + "/".join([*names, str(raw.get("name", ""))])


def _first_entry(body: Json) -> Json:
    entries = body.get("entries")
    if isinstance(entries, list) and entries and isinstance(entries[0], dict):
        return entries[0]
    raise ConnectorError("upload response has no entries", code="INVALID_RESPONSE")


def map_role(role: str) -> tuple[str, bool] | None:
    """(Box role, downgraded) for a Box or common role name, or None when unmapped."""
    if role in BOX_ROLES:
        return role, False
    return _ROLE_ALIASES.get(role)


@dataclass(frozen=True, slots=True)
class _Plan:
    """What a file write does after conflict resolution."""

    kind: Literal["new", "version", "skip"]
    name: str
    file_id: str | None = None  # existing file for "version" and "skip"
    prior_version_id: str | None = None

    def existing_id(self) -> str:
        if self.file_id is None:
            raise ConnectorError("no existing file in plan", code="INVALID_REQUEST")
        return self.file_id


class BoxConnector(Connector):
    """Box through the Content API v2.0."""

    kind: ClassVar[ConnectorKind] = "storage"
    capabilities: frozenset[Capability] = frozenset(
        {
            Capability.HASH,
            Capability.VERSIONS,
            Capability.TIMESTAMPS,
            Capability.CHANGE_FEED,
            Capability.PERMISSIONS,
            Capability.RESUMABLE_UPLOAD,
            Capability.DIRECTORY,
        }
    )

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str | None = None,
        tokens: TokenSet | None = None,
        as_user: str | None = None,
        subject_type: SubjectType | None = None,
        subject_id: str | None = None,
        owner: str | None = None,
        org_domains: Iterable[str] = (),
        page_size: int = MAX_PAGE_SIZE,
        max_file_size: int | None = None,
        commit_retries: int = 10,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
        clock: Callable[[], datetime] = _utcnow,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        api_url: str = API_URL,
        upload_url: str = UPLOAD_URL,
        authorize_url: str = AUTHORIZE_URL,
        token_url: str = TOKEN_URL,
    ) -> None:
        if not 1 <= page_size <= MAX_PAGE_SIZE:
            raise ValueError(f"page_size must be between 1 and {MAX_PAGE_SIZE}")
        if max_file_size is not None and max_file_size <= 0:
            raise ValueError("max_file_size must be positive")
        if commit_retries < 1:
            raise ValueError("commit_retries must be at least 1")
        for url in (api_url, upload_url, authorize_url, token_url):
            if urlsplit(url).scheme != "https":
                raise ValueError(f"endpoint must use https: {url}")
        self.client_id = client_id
        self._client_secret = client_secret
        self.as_user = self._valid_id(as_user, "as_user") if as_user is not None else None
        self.subject_type: SubjectType | None = None
        self.subject_id: str | None = None
        if subject_type is not None or subject_id is not None:
            self._set_subject(subject_type, subject_id)
        self.owner = owner
        self.org_domains = frozenset(d.lower() for d in org_domains)
        self._page_size = page_size
        self._limits = dataclasses.replace(BOX_LIMITS, max_file_size=max_file_size)
        self._commit_retries = commit_retries
        self._clock = clock
        self._sleep = sleep
        self._api = api_url.rstrip("/")
        self._upload = upload_url.rstrip("/")
        self._authorize = authorize_url
        self._token = token_url
        self._box_origins = frozenset({self._origin(self._api), self._origin(self._upload)})
        self.tokens = tokens
        self.tls_context = tls_context()
        self._http = httpx.AsyncClient(
            transport=transport,
            verify=self.tls_context,
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
        )
        self._types: dict[str, str] = {}  # item id -> "file" | "folder"

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> BoxConnector:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # ----- OAuth ------------------------------------------------------------------------

    def authorization_url(self, redirect_uri: str, state: str) -> str:
        """URL that starts the authorization-code flow."""
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "state": state,
        }
        return f"{self._authorize}?{urlencode(params)}"

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        """Exchange an authorization code, or get a Client Credentials Grant token.

        For CCG, ``ctx.params`` carries ``grant_type=client_credentials`` and optionally
        ``box_subject_type`` (``enterprise`` or ``user``) and ``box_subject_id``; without
        them the constructor's subject is used.
        """
        params = ctx.params
        if ctx.authorization_code:
            form = {"grant_type": "authorization_code", "code": ctx.authorization_code}
            self.tokens = await self._token_request(form, refreshing=False)
            return self.tokens
        if params.get("grant_type") != "client_credentials":
            raise ConnectorError("no authorization code or grant", code="INVALID_REQUEST")
        if "box_subject_type" in params or "box_subject_id" in params:
            subject_type = params.get("box_subject_type")
            if subject_type not in ("enterprise", "user"):
                raise ConnectorError("invalid box_subject_type", code="INVALID_REQUEST")
            self._set_subject(subject_type, params.get("box_subject_id"))
        self.tokens = await self._client_credentials(refreshing=False)
        return self.tokens

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        if tokens.refresh_token:
            form = {"grant_type": "refresh_token", "refresh_token": tokens.refresh_token}
            new = await self._token_request(form, refreshing=True)
            if new.refresh_token is None:
                new = TokenSet(new.access_token, tokens.refresh_token, new.expires_at, new.scopes)
        elif self.subject_type is not None:
            new = await self._client_credentials(refreshing=True)
        else:
            raise AuthRefreshError("no refresh token")
        self.tokens = new
        return new

    def _set_subject(self, subject_type: str | None, subject_id: str | None) -> None:
        if subject_type not in ("enterprise", "user"):
            raise ConnectorError("subject_type must be enterprise or user", code="INVALID_REQUEST")
        self.subject_type = "enterprise" if subject_type == "enterprise" else "user"
        self.subject_id = self._valid_id(subject_id, "subject_id")

    async def _client_credentials(self, *, refreshing: bool) -> TokenSet:
        if self.subject_type is None or self.subject_id is None:
            raise ConnectorError("client credentials need a subject", code="INVALID_REQUEST")
        if not self._client_secret:
            raise ConnectorError("client credentials need a client secret", code="INVALID_REQUEST")
        form = {
            "grant_type": "client_credentials",
            "box_subject_type": self.subject_type,
            "box_subject_id": self.subject_id,
        }
        return await self._token_request(form, refreshing=refreshing)

    async def _token_request(self, form: dict[str, str], *, refreshing: bool) -> TokenSet:
        form = {"client_id": self.client_id, **form}
        if self._client_secret:
            form["client_secret"] = self._client_secret
        try:
            response = await self._http.post(self._token, data=form)
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"token endpoint: {type(exc).__name__}") from None
        if response.status_code in (400, 401, 403):
            error = _body(response).get("error")
            reason = error if isinstance(error, str) else f"HTTP {response.status_code}"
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
        return TokenSet(access, _str(body.get("refresh_token")), expires_at)

    # ----- enumerate and read ---------------------------------------------------------

    def limits(self) -> ProviderLimits:
        return self._limits

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        # (folder id, folder path, parent_id to give its children)
        queue: deque[tuple[str, str, str | None]] = deque()
        if not scope.root_ids:
            queue.append((ROOT_FOLDER_ID, "/", None))
        for root_id in scope.root_ids:
            if root_id == ROOT_FOLDER_ID:
                queue.append((ROOT_FOLDER_ID, "/", None))
                continue
            meta = self._resolved_meta(await self._fetch_item(root_id))
            if self._in_scope(meta, scope):
                yield meta
            if meta.type is ItemType.FOLDER:
                queue.append((meta.source_id, meta.path, meta.source_id))
        while queue:
            folder_id, folder_path, child_parent = queue.popleft()
            url = f"{self._api}/folders/{quote(folder_id, safe='')}/items"
            async for raw in self._paged(url, {"fields": ITEM_FIELDS}, marker=True):
                if raw.get("type") not in ("file", "folder"):
                    continue  # web links have no Content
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

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        async for chunk in self._download(f"{self._file_url(item.source_id)}/content", chunk_size):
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
        if meta.type.is_container:
            async for chunk in data:
                if chunk:
                    raise ConnectorError("containers have no Content", code="INVALID_REQUEST")
            return await self._write_folder(parent, meta.name, opts.conflict)
        max_size = self._limits.max_file_size
        if max_size is not None and meta.size > max_size:
            raise ConnectorError(f"file exceeds {max_size} bytes", code="FILE_TOO_LARGE")
        conflict = await self._preflight(parent.dest_id, meta.name, meta.size)
        plan = await self._plan(parent.dest_id, meta.name, meta.size, conflict, opts.conflict)
        if plan.kind == "skip":
            return await self._skipped(parent, plan)
        head, exhausted = await self._read_head(data, SIMPLE_UPLOAD_LIMIT)
        chunked = not exhausted or (opts.resumable and len(head) >= CHUNKED_UPLOAD_MIN)
        total = len(head) if exhausted else meta.size
        if total <= 0 and not exhausted:
            raise ConnectorError(
                "a stream above 50 MiB needs ItemMeta.size for a chunked upload",
                code="SIZE_REQUIRED",
            )
        if total < len(head):
            raise self._size_mismatch(total, "more")
        attrs = self._timestamps(meta, opts, new=plan.kind == "new")
        session: Json | None = None
        raw: Json = {}
        retried = False
        while True:  # a name taken after the preflight is resolved once more
            try:
                if chunked:
                    session = await self._create_session(parent.dest_id, plan, total)
                else:
                    raw = await self._simple_upload(parent.dest_id, plan, head, attrs)
                break
            except BoxConflictError as exc:
                if plan.kind != "new" or retried:
                    raise
                retried = True
                found = exc.conflict
                if found is None:
                    found = await self._preflight(parent.dest_id, plan.name, total) or {}
                plan = await self._plan(parent.dest_id, plan.name, total, found, opts.conflict)
                if plan.kind == "skip":
                    return await self._skipped(parent, plan)
                attrs = self._timestamps(meta, opts, new=plan.kind == "new")
        if session is not None:
            raw = await self._chunked_upload(session, head, exhausted, data, total, attrs)
        if plan.kind == "version":
            return self._result(parent, raw, "overwritten", plan.prior_version_id)
        return self._result(parent, raw, "created")

    async def _preflight(self, parent_id: str, name: str, size: int) -> Json | None:
        """None when ``name`` is free in the folder, else the conflicting item (maybe ``{}``)."""
        body = {"name": name, "parent": {"id": parent_id}, "size": max(size, 0)}
        try:
            await self._json("OPTIONS", f"{self._api}/files/content", json=body)
        except BoxConflictError as exc:
            return exc.conflict or {}
        return None

    async def _plan(
        self,
        parent_id: str,
        name: str,
        size: int,
        conflict: Json | None,
        policy: ConflictPolicy,
    ) -> _Plan:
        if conflict is None:
            return _Plan("new", name)
        if policy == "keep_both":
            for n in range(1, MAX_RENAMES + 1):
                candidate = numbered_name(name, n)
                if await self._preflight(parent_id, candidate, size) is None:
                    return _Plan("new", candidate)
            raise ConnectorError(f"no free name for {name!r}", code="CONFLICT")
        file_id = _str(conflict.get("id"))
        if conflict.get("type") != "file" or file_id is None:
            raise ConnectorError(f"{name!r} exists and is not a file", code="CONFLICT")
        if policy == "skip":
            return _Plan("skip", name, file_id)
        prior = _str(_dict(conflict.get("file_version")).get("id"))
        return _Plan("version", name, file_id, prior)

    async def _skipped(self, parent: DestRef, plan: _Plan) -> WriteResult:
        url = self._file_url(plan.existing_id())
        raw = await self._get_json(url, params={"fields": ITEM_FIELDS})
        return self._result(parent, raw, "skipped")

    async def _write_folder(
        self, parent: DestRef, name: str, policy: ConflictPolicy
    ) -> WriteResult:
        candidate = name
        for n in range(1, MAX_RENAMES + 2):
            body = {"name": candidate, "parent": {"id": parent.dest_id}}
            try:
                raw = await self._json(
                    "POST", f"{self._api}/folders", params={"fields": ITEM_FIELDS}, json=body
                )
            except BoxConflictError as exc:
                if policy == "keep_both":
                    candidate = numbered_name(name, n, folder=True)
                    continue
                existing = exc.conflict or {}
                if existing.get("type") != "folder" or _str(existing.get("id")) is None:
                    raise ConnectorError(f"{name!r} exists as a file", code="CONFLICT") from None
                return self._result(parent, existing, "skipped")  # folders merge
            return self._result(parent, raw, "created")
        raise ConnectorError(f"no free name for {name!r}", code="CONFLICT")

    async def _simple_upload(self, parent_id: str, plan: _Plan, body: bytes, attrs: Json) -> Json:
        attributes: Json = {"name": plan.name, **attrs}
        if plan.kind == "new":
            attributes["parent"] = {"id": parent_id}
            url = f"{self._upload}/files/content"
        else:
            url = f"{self._upload}/files/{quote(plan.existing_id(), safe='')}/content"
        raw = await self._json(
            "POST",
            url,
            params={"fields": ITEM_FIELDS},
            data={"attributes": json.dumps(attributes)},
            files={"file": ("file", body, "application/octet-stream")},
            # Box checks the SHA-1 of the body against Content-MD5 (despite the name).
            headers={"Content-MD5": hashlib.sha1(body, usedforsecurity=False).hexdigest()},
        )
        return _first_entry(raw)

    async def _create_session(self, parent_id: str, plan: _Plan, total: int) -> Json:
        if plan.kind == "new":
            url = f"{self._upload}/files/upload_sessions"
            body: Json = {"folder_id": parent_id, "file_size": total, "file_name": plan.name}
        else:
            url = f"{self._upload}/files/{quote(plan.existing_id(), safe='')}/upload_sessions"
            body = {"file_size": total, "file_name": plan.name}
        session = await self._json("POST", url, json=body)
        part_size = session.get("part_size")
        session_id = _str(session.get("id"))
        if not isinstance(part_size, int) or part_size <= 0 or session_id is None:
            raise ConnectorError("invalid upload session", code="INVALID_RESPONSE")
        base = f"{self._upload}/files/upload_sessions/{quote(session_id, safe='')}"
        endpoints = _dict(session.get("session_endpoints"))
        urls = {
            "upload_part": endpoints.get("upload_part") or base,
            "commit": endpoints.get("commit") or f"{base}/commit",
            "abort": endpoints.get("abort") or base,
        }
        for url in urls.values():
            self._check_box_url(url)
        return {"part_size": part_size, **urls}

    async def _chunked_upload(
        self,
        session: Json,
        head: bytes,
        exhausted: bool,
        data: AsyncIterator[bytes],
        total: int,
        attrs: Json,
    ) -> Json:
        part_size: int = session["part_size"]
        whole = hashlib.sha1(usedforsecurity=False)
        parts: list[Json] = []
        buf = bytearray(head)
        offset = 0
        try:
            while True:
                while len(buf) < part_size and not exhausted:
                    try:
                        buf += await anext(data)
                    except StopAsyncIteration:
                        exhausted = True
                if not buf:
                    break
                piece = bytes(buf[:part_size])
                del buf[:part_size]
                if offset + len(piece) > total:
                    raise self._size_mismatch(total, "more")
                parts.append(await self._put_part(session["upload_part"], piece, offset, total))
                whole.update(piece)
                offset += len(piece)
            if offset != total:
                raise self._size_mismatch(total, offset)
            return await self._commit(session["commit"], parts, whole.digest(), attrs)
        except BaseException:
            with contextlib.suppress(Exception):
                response = await self._send("DELETE", session["abort"])
                await response.aclose()
            raise

    async def _put_part(self, url: str, piece: bytes, offset: int, total: int) -> Json:
        headers = {
            "Digest": f"sha={_sha1_b64(hashlib.sha1(piece, usedforsecurity=False).digest())}",
            "Content-Range": f"bytes {offset}-{offset + len(piece) - 1}/{total}",
            "Content-Type": "application/octet-stream",
        }
        body = await self._json("PUT", url, content=piece, headers=headers)
        part = body.get("part")
        if not isinstance(part, dict):
            raise ConnectorError("upload part response has no part", code="INVALID_RESPONSE")
        return part

    async def _commit(self, url: str, parts: list[Json], digest: bytes, attrs: Json) -> Json:
        headers = {"Digest": f"sha={_sha1_b64(digest)}"}
        body: Json = {"parts": parts}
        if attrs:
            body["attributes"] = attrs
        for _ in range(self._commit_retries):
            response = await self._send("POST", url, json=body, headers=headers)
            if response.status_code == 202:  # parts still processing: retry after a wait
                wait = parse_retry_after(response.headers.get("Retry-After"), self._clock())
                await self._sleep(min(wait if wait is not None else 1.0, 60.0))
                continue
            return _first_entry(_body(response))
        raise TransientConnectorError("upload session commit did not finish")

    @staticmethod
    def _size_mismatch(declared: int, actual: int | str) -> ConnectorError:
        return ConnectorError(
            f"stream size {actual} differs from declared size {declared}", code="SIZE_MISMATCH"
        )

    @staticmethod
    async def _read_head(data: AsyncIterator[bytes], limit: int) -> tuple[bytes, bool]:
        """Read until more than ``limit`` bytes are buffered or the stream ends."""
        buf = bytearray()
        while len(buf) <= limit:
            try:
                buf += await anext(data)
            except StopAsyncIteration:
                return bytes(buf), True
        return bytes(buf), False

    def _timestamps(self, meta: ItemMeta, opts: WriteOptions, *, new: bool) -> Json:
        """``content_created_at`` (new files only) and ``content_modified_at``."""
        if not (opts.preserve_timestamps and self.supports(Capability.TIMESTAMPS)):
            return {}
        attrs: Json = {}
        if new and meta.created_at is not None:
            attrs["content_created_at"] = _format_time(meta.created_at)
        if meta.modified_at is not None:
            attrs["content_modified_at"] = _format_time(meta.modified_at)
        return attrs

    def _check_name(self, parent: DestRef, name: str) -> None:
        lim = self._limits
        if (
            not name
            or name != name.strip()
            or name in lim.reserved_names
            or any(ch in lim.invalid_chars for ch in name)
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
        item_id = str(raw["id"])
        folder = raw.get("type") == "folder"
        self._types[item_id] = "folder" if folder else "file"
        digest = None if folder else _str(raw.get("sha1"))
        size = raw.get("size")
        return WriteResult(
            ref=DestRef(item_id, _join(parent.path or "/", str(raw["name"]))),
            action=action,
            size=size if isinstance(size, int) and not folder else 0,
            hash=digest,
            hash_algorithm=HASH_ALGORITHM if digest else None,
            prior_version_id=prior_version_id,
        )

    # ----- permissions ----------------------------------------------------------------

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        """Collaborations (accepted and pending), plus the shared link as anyone/domain."""
        self.require(Capability.PERMISSIONS)
        url = self._typed_url("folder" if item.type.is_container else "file", item.source_id)
        perms: list[Permission] = []
        async for raw in self._paged(
            f"{url}/collaborations", {"fields": COLLABORATION_FIELDS}, marker=True
        ):
            perm = self._permission_from(raw, item.source_id)
            if perm is not None:
                perms.append(perm)
        info = await self._get_json(url, params={"fields": "shared_link"})
        link = _dict(info.get("shared_link"))
        access = link.get("access")
        can_edit = _dict(link.get("permissions")).get("can_edit") is True
        role = "editor" if can_edit else "viewer"
        if access == "open":
            perms.append(Permission("anyone", role, "anyone", external=True))
        elif access == "company":
            domain = min(self.org_domains) if self.org_domains else "company"
            perms.append(Permission(domain, role, "domain"))
        return perms

    def _permission_from(self, raw: Json, item_id: str) -> Permission | None:
        role = _str(raw.get("role"))
        if role is None or raw.get("status") == "rejected":
            return None
        inherited_from = _str(_dict(raw.get("item")).get("id"))
        inherited = inherited_from is not None and inherited_from != item_id
        accessible = _dict(raw.get("accessible_by"))
        if accessible.get("type") == "group":
            name = _str(accessible.get("name")) or _str(accessible.get("id"))
            if name is None:
                return None
            return Permission(name, role, "group", inherited=inherited)
        email = _str(accessible.get("login")) or _str(raw.get("invite_email"))
        if email is None:
            return None
        return Permission(
            email, role, "user", external=self._is_external(email), inherited=inherited
        )

    def _is_external(self, email: str) -> bool:
        if not self.org_domains or "@" not in email:
            return False
        return email.rsplit("@", 1)[1].lower() not in self.org_domains

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        """Create a collaboration per user or group (``notify`` sets the ``notify`` query).

        Roles are Box roles (editor, viewer, previewer, uploader, previewer uploader, viewer
        uploader, co-owner) or common names (writer -> editor, reader -> viewer; owner ->
        co-owner and commenter -> viewer are downgrades). A group principal is a Box group
        id or an exact group name. ``anyone`` and ``domain`` set the item's shared link
        (``open`` or ``company`` access); only files allow editing through a link.
        """
        self.require(Capability.PERMISSIONS)
        item_type = await self._item_type(ref.dest_id)
        results: list[PermissionResult] = []
        for perm in perms:
            mapped = map_role(perm.role)
            if mapped is None:
                results.append(PermissionResult(perm.principal, perm.role, "failed"))
                continue
            role, downgraded = mapped
            try:
                if perm.principal_type in ("anyone", "domain"):
                    result = await self._set_shared_link(ref, item_type, perm, role, downgraded)
                else:
                    result = await self._collaborate(ref, item_type, perm, role, downgraded, notify)
            except ConnectorError as exc:
                if exc.retryable or isinstance(exc, AuthExpiredError | ItemNotFoundError):
                    raise
                results.append(PermissionResult(perm.principal, perm.role, "failed"))
                continue
            results.append(result)
        return results

    async def _collaborate(
        self,
        ref: DestRef,
        item_type: str,
        perm: Permission,
        role: str,
        downgraded: bool,
        notify: bool,
    ) -> PermissionResult:
        if perm.principal_type == "group":
            group_id = await self._group_id(perm.principal)
            if group_id is None:
                return PermissionResult(perm.principal, perm.role, "skipped_unmapped")
            accessible: Json = {"type": "group", "id": group_id}
        else:
            accessible = {"type": "user", "login": perm.principal}
        body: Json = {
            "item": {"type": item_type, "id": ref.dest_id},
            "accessible_by": accessible,
            "role": role,
        }
        outcome: PermissionOutcome = "downgraded" if downgraded else "applied"
        try:
            raw = await self._json(
                "POST",
                f"{self._api}/collaborations",
                params={"notify": "true" if notify else "false", "fields": "id"},
                json=body,
            )
        except ConnectorError as exc:
            if exc.code != "ALREADY_EXISTS":
                raise
            # Existing access is kept; no applied_id, so rollback leaves it alone.
            return PermissionResult(perm.principal, role, outcome)
        return PermissionResult(perm.principal, role, outcome, _str(raw.get("id")), notify)

    async def _group_id(self, principal: str) -> str | None:
        if _ID_RE.fullmatch(principal):
            return principal
        params = {"filter_term": principal, "fields": "id,name"}
        async for raw in self._paged(f"{self._api}/groups", params):
            if str(raw.get("name", "")).casefold() == principal.casefold():
                return _str(raw.get("id"))
        return None

    async def _set_shared_link(
        self, ref: DestRef, item_type: str, perm: Permission, role: str, downgraded: bool
    ) -> PermissionResult:
        permissions: Json = {"can_download": role != "previewer"}
        if role == "editor" and item_type == "file":
            permissions["can_edit"] = True
        elif role not in ("viewer", "previewer"):
            role, downgraded = "viewer", True
        access = "open" if perm.principal_type == "anyone" else "company"
        body = {"shared_link": {"access": access, "permissions": permissions}}
        url = self._typed_url(item_type, ref.dest_id)
        await self._json("PUT", url, params={"fields": "shared_link"}, json=body)
        outcome: PermissionOutcome = "downgraded" if downgraded else "applied"
        return PermissionResult(perm.principal, role, outcome, f"shared_link:{ref.dest_id}")

    # ----- delete and versions --------------------------------------------------------

    async def delete(self, ref: DestRef) -> None:
        """Move a file or folder (recursively) to the Box trash."""
        if ref.dest_id == ROOT_FOLDER_ID:
            raise ConnectorError("cannot delete the root folder", code="INVALID_REQUEST")
        item_type = await self._item_type(ref.dest_id)
        params = {"recursive": "true"} if item_type == "folder" else None
        response = await self._send(
            "DELETE", self._typed_url(item_type, ref.dest_id), params=params
        )
        await response.aclose()
        self._types.pop(ref.dest_id, None)

    async def list_versions(self, item: ItemMeta) -> list[VersionMeta]:
        """Prior versions, oldest first. Box lists them newest first, without the current one."""
        self.require(Capability.VERSIONS)
        url = f"{self._file_url(item.source_id)}/versions"
        params = {"fields": "id,sha1,size,modified_at,trashed_at"}
        raws = [raw async for raw in self._paged(url, params) if not raw.get("trashed_at")]
        raws.reverse()
        versions = []
        for raw in raws:
            digest = _str(raw.get("sha1"))
            versions.append(
                VersionMeta(
                    version_id=str(raw["id"]),
                    size=raw["size"] if isinstance(raw.get("size"), int) else 0,
                    hash=digest,
                    hash_algorithm=HASH_ALGORITHM if digest else None,
                    modified_at=_parse_time(raw.get("modified_at")),
                )
            )
        return versions

    async def read_version(
        self, item: ItemMeta, version_id: str, chunk_size: int
    ) -> AsyncIterator[bytes]:
        self.require(Capability.VERSIONS)
        url = f"{self._file_url(item.source_id)}/content?{urlencode({'version': version_id})}"
        async for chunk in self._download(url, chunk_size):
            yield chunk

    async def restore_version(self, ref: DestRef, version_id: str) -> None:
        """Promote ``version_id`` to be the current version (Box copies it as a new one)."""
        self.require(Capability.VERSIONS)
        url = f"{self._file_url(ref.dest_id)}/versions/current"
        await self._json("POST", url, json={"type": "file_version", "id": version_id})

    # ----- directory (Req 5.1) ----------------------------------------------------------

    async def list_users(self) -> AsyncIterator[DirectoryEntry]:
        """Enterprise users (``GET /users``; needs an admin or co-admin token).

        Runs as the token's user even when ``as_user`` is set. ``login`` is the email;
        any status other than ``active`` is inactive.
        """
        self.require(Capability.DIRECTORY)
        params = {"fields": "id,login,name,status", "user_type": "managed"}
        async for raw in self._directory_pages(f"{self._api}/users", params):
            principal_id = text_or_none(raw.get("id"))
            if principal_id is None:
                continue
            status = _str(raw.get("status"))
            yield DirectoryEntry(
                principal_id=principal_id,
                kind="user",
                email=text_or_none(raw.get("login")),
                display_name=text_or_none(raw.get("name")),
                active=status in (None, "active"),
                extra={"status": status} if status else {},
            )

    async def list_groups(self) -> AsyncIterator[DirectoryEntry]:
        """Enterprise groups (``GET /groups``). Box groups have no email."""
        self.require(Capability.DIRECTORY)
        async for raw in self._directory_pages(f"{self._api}/groups", {"fields": "id,name"}):
            principal_id = text_or_none(raw.get("id"))
            if principal_id is None:
                continue
            yield DirectoryEntry(
                principal_id=principal_id, kind="group", display_name=text_or_none(raw.get("name"))
            )

    async def _directory_pages(self, url: str, params: Mapping[str, str]) -> AsyncIterator[Json]:
        """Offset-paginated enterprise collection, without the As-User header."""
        query = {**params, "limit": str(self._page_size)}
        offset = 0
        while True:
            page = await self._json("GET", url, params=query, impersonate=False)
            entries = page.get("entries")
            entries = entries if isinstance(entries, list) else []
            for raw in entries:
                yield _dict(raw)
            total = page.get("total_count")
            offset += len(entries)
            if not entries or not isinstance(total, int) or offset >= total:
                return
            query["offset"] = str(offset)

    # ----- events -----------------------------------------------------------------------

    async def changes(self, cursor: str | None) -> AsyncIterator[Change]:
        """Changes from the user event stream. A cursor is a stream position, maybe with a skip.

        Each change's cursor resumes after it: ``next_stream_position`` for a chunk's last
        event, otherwise the chunk's own position with a ``#ocm-skip=n`` suffix.
        """
        self.require(Capability.CHANGE_FEED)
        if cursor is None:
            start = await self._current_position()
            async for meta in self.enumerate(Scope()):
                yield Change("created", meta.source_id, start, meta)
            return
        position, skip = self._decode_cursor(cursor)
        seen: set[str] = set()
        while True:
            page = await self._events(position)
            entries = page.get("entries")
            entries = entries if isinstance(entries, list) else []
            next_position = str(page.get("next_stream_position", ""))
            if not _POSITION_RE.fullmatch(next_position):
                raise ConnectorError("invalid next_stream_position", code="INVALID_RESPONSE")
            for index in range(skip, len(entries)):
                last = index == len(entries) - 1
                at = next_position if last else f"{position}{_SKIP_MARK}{index + 1}"
                change = await self._change(_dict(entries[index]), at, seen)
                if change is not None:
                    yield change
            if not entries or next_position == position:
                return
            position, skip = next_position, 0

    async def _events(self, position: str) -> Json:
        params = {
            "stream_type": "changes",
            "stream_position": position,
            "limit": "500",
        }
        return await self._get_json(f"{self._api}/events", params=params)

    async def _current_position(self) -> str:
        page = await self._events("now")
        position = str(page.get("next_stream_position", ""))
        if not _POSITION_RE.fullmatch(position):
            raise ConnectorError("invalid next_stream_position", code="INVALID_RESPONSE")
        return position

    @staticmethod
    def _decode_cursor(cursor: str) -> tuple[str, int]:
        position, mark, skip = cursor.partition(_SKIP_MARK)
        if not _POSITION_RE.fullmatch(position) or (mark and not skip.isdigit()):
            raise ConnectorError("invalid event cursor", code="INVALID_CURSOR")
        return position, int(skip) if mark else 0

    async def _change(self, event: Json, cursor: str, seen: set[str]) -> Change | None:
        event_id = _str(event.get("event_id"))
        if event_id is not None:
            if event_id in seen:  # Box may deliver an event twice
                return None
            seen.add(event_id)
        event_type = event.get("event_type")
        source = _dict(event.get("source"))
        source_type = source.get("type")
        source_id = _str(source.get("id"))
        if source_type not in ("file", "folder") or source_id is None:
            return None
        if event_type in _DELETED_EVENTS:
            self._types.pop(source_id, None)
            return Change("deleted", source_id, cursor)
        kind: ChangeKind
        if event_type in _CREATED_EVENTS:
            kind = "created"
        elif event_type in _MODIFIED_EVENTS:
            kind = "modified"
        else:
            return None
        try:
            raw = await self._get_json(
                self._typed_url(str(source_type), source_id), params={"fields": ITEM_FIELDS}
            )
        except ItemNotFoundError:
            return Change("deleted", source_id, cursor)
        if raw.get("item_status") not in (None, "active"):
            return Change("deleted", source_id, cursor)
        meta = self._resolved_meta(raw)
        if event_type == "ITEM_UPLOAD" and meta.version_count == 1:
            kind = "created"  # first upload of a new file
        return Change(kind, source_id, cursor, meta)

    # ----- metadata -------------------------------------------------------------------

    async def _fetch_item(self, item_id: str) -> Json:
        """A folder or file by id (the type is unknown), with :data:`ITEM_FIELDS`."""
        params = {"fields": ITEM_FIELDS}
        known = self._types.get(item_id)
        if known is not None:
            return await self._get_json(self._typed_url(known, item_id), params=params)
        try:
            raw = await self._get_json(self._typed_url("folder", item_id), params=params)
        except ItemNotFoundError:
            raw = await self._get_json(self._typed_url("file", item_id), params=params)
        self._types[item_id] = "folder" if raw.get("type") == "folder" else "file"
        return raw

    async def _item_type(self, item_id: str) -> str:
        if item_id == ROOT_FOLDER_ID:
            return "folder"
        if item_id not in self._types:
            try:
                await self._get_json(self._file_url(item_id), params={"fields": "id,type"})
                self._types[item_id] = "file"
            except ItemNotFoundError:
                url = self._typed_url("folder", item_id)
                await self._get_json(url, params={"fields": "id,type"})
                self._types[item_id] = "folder"
        return self._types[item_id]

    def _resolved_meta(self, raw: Json) -> ItemMeta:
        """ItemMeta for an item fetched outside a tree walk (path from ``path_collection``)."""
        parent_id = _str(_dict(raw.get("parent")).get("id"))
        return self._to_meta(
            raw,
            _path_from_collection(raw),
            None if parent_id in (None, ROOT_FOLDER_ID) else parent_id,
        )

    def _to_meta(self, raw: Json, path: str, parent_id: str | None) -> ItemMeta:
        folder = raw.get("type") == "folder"
        item_id = str(raw["id"])
        name = str(raw["name"])
        self._types[item_id] = "folder" if folder else "file"
        digest = None if folder else _str(raw.get("sha1"))
        size = raw.get("size")
        extension = _str(raw.get("extension"))
        mime = None
        if not folder:
            mime = BOX_NOTE_MIME if extension == "boxnote" else mimetypes.guess_type(name)[0]
        version = raw.get("version_number")
        version_count = int(version) if isinstance(version, str) and version.isdigit() else 1
        extra = {
            key: str(raw[key])
            for key in ("etag", "sequence_id", "extension")
            if isinstance(raw.get(key), str | int)
        }
        file_version = _str(_dict(raw.get("file_version")).get("id"))
        if file_version is not None:
            extra["file_version_id"] = file_version
        owner = _str(_dict(raw.get("owned_by")).get("login"))
        return ItemMeta(
            source_id=item_id,
            name=name,
            path=path,
            type=ItemType.FOLDER if folder else ItemType.FILE,
            parent_id=parent_id,
            size=size if isinstance(size, int) and not folder else 0,
            mime_type=mime,
            hash=digest,
            hash_algorithm=HASH_ALGORITHM if digest else None,
            created_at=_parse_time(raw.get("content_created_at") or raw.get("created_at")),
            modified_at=_parse_time(raw.get("content_modified_at") or raw.get("modified_at")),
            version_count=max(version_count, 1),
            owner=self.owner or owner,
            extra=extra,
        )

    # ----- HTTP ---------------------------------------------------------------------------

    def _typed_url(self, item_type: str, item_id: str) -> str:
        kind = "folders" if item_type == "folder" else "files"
        return f"{self._api}/{kind}/{quote(item_id, safe='')}"

    def _file_url(self, item_id: str) -> str:
        return self._typed_url("file", item_id)

    @staticmethod
    def _origin(url: str) -> tuple[str, str]:
        parts = urlsplit(url)
        return parts.scheme, parts.netloc.lower()

    def _check_box_url(self, url: object) -> None:
        """Only Box API and upload URLs receive the bearer token (guards session endpoints)."""
        if not isinstance(url, str) or self._origin(url) not in self._box_origins:
            raise ConnectorError("URL outside the Box API", code="INVALID_RESPONSE")

    @staticmethod
    def _valid_id(value: str | None, what: str) -> str:
        if value is None or not _ID_RE.fullmatch(value):
            raise ConnectorError(f"{what} must be a numeric Box id", code="INVALID_REQUEST")
        return value

    def _auth_headers(self) -> dict[str, str]:
        if self.tokens is None or not self.tokens.access_token:
            raise AuthExpiredError("not authorized")
        headers = {"Authorization": f"Bearer {self.tokens.access_token}"}
        if self.as_user is not None:
            headers["As-User"] = self.as_user
        return headers

    async def _send(
        self,
        method: str,
        url: str,
        *,
        auth: bool = True,
        stream: bool = False,
        params: Mapping[str, str] | None = None,
        json: Json | None = None,
        content: bytes | None = None,
        data: Mapping[str, str] | None = None,
        files: Mapping[str, tuple[str, bytes, str]] | None = None,
        headers: Mapping[str, str] | None = None,
        impersonate: bool = True,
    ) -> httpx.Response:
        """Send one request; return the response or raise the mapped error.

        Redirects are not followed. With ``stream=True`` the caller must close the response.
        """
        all_headers = dict(headers or {})
        if auth:
            all_headers |= self._auth_headers()
            if not impersonate:  # enterprise-wide calls run as the token's own user
                all_headers.pop("As-User", None)
        request = self._http.build_request(
            method,
            url,
            params=params,
            json=json,
            content=content,
            data=data,
            files=files,
            headers=all_headers,
        )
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

    async def _json(self, method: str, url: str, **kwargs: Any) -> Json:
        response = await self._send(method, url, **kwargs)
        if not response.content:
            return {}
        try:
            return _dict(response.json())
        except ValueError:
            raise ConnectorError("invalid JSON from Box", code="INVALID_RESPONSE") from None

    async def _get_json(self, url: str, *, params: Mapping[str, str] | None = None) -> Json:
        return await self._json("GET", url, params=params)

    async def _paged(
        self, url: str, params: Mapping[str, str] | None = None, *, marker: bool = False
    ) -> AsyncIterator[Json]:
        """Entries of a collection, following ``next_marker`` or ``offset``/``total_count``."""
        query = dict(params or {})
        query["limit"] = str(self._page_size)
        if marker:
            query["usemarker"] = "true"
        offset = 0
        while True:
            page = await self._get_json(url, params=query)
            entries = page.get("entries")
            entries = entries if isinstance(entries, list) else []
            for raw in entries:
                yield _dict(raw)
            if "next_marker" in page:
                next_marker = page.get("next_marker")
                if not next_marker or str(next_marker) == query.get("marker"):
                    return
                query["marker"] = str(next_marker)
                continue
            total = page.get("total_count")
            offset += len(entries)
            if not entries or not isinstance(total, int) or offset >= total:
                return
            query["offset"] = str(offset)

    async def _download(self, url: str, chunk_size: int) -> AsyncIterator[bytes]:
        """Stream ``url``, following the redirect to the pre-authenticated download URL."""
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        auth = True
        for _ in range(_MAX_REDIRECTS + 1):
            response = await self._send("GET", url, auth=auth, stream=True)
            try:
                if response.status_code == 202:  # file not ready for download yet
                    retry_after = parse_retry_after(response.headers.get("Retry-After"))
                    raise RateLimitedError("download not ready", retry_after=retry_after)
                if response.status_code in _REDIRECTS:
                    location = response.headers.get("Location")
                    if not location:
                        raise ConnectorError("redirect without Location", code="INVALID_RESPONSE")
                    target = str(response.url.join(location))
                    if urlsplit(target).scheme != "https":
                        raise ConnectorError("refusing non-https redirect", code="INVALID_RESPONSE")
                    # dl.boxcloud.com is pre-authenticated; the token stays on Box API hosts.
                    auth = auth and self._origin(target) in self._box_origins
                    url = target
                    continue
                try:
                    async for chunk in response.aiter_bytes(chunk_size):
                        yield chunk
                except httpx.TransportError as exc:
                    raise TransientConnectorError(
                        f"download interrupted: {type(exc).__name__}"
                    ) from None
                return
            finally:
                await response.aclose()
        raise ConnectorError("too many redirects", code="INVALID_RESPONSE")
