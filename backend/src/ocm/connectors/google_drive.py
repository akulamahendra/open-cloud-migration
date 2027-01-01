"""Google Drive Storage_Connector over the Drive API v3 (Req 1.2, 2.1).

One connector instance covers one drive: the authorizing user's My Drive (``drive_id=None``)
or a Shared Drive (``drive_id=<shared drive id>``). Paths are relative to that drive's root,
so ``/`` is the drive root and :attr:`GoogleDriveConnector.root` is its :class:`DestRef`.
Every request sets ``supportsAllDrives=true``, so ids in other shared drives also work.

* OAuth 2.0 authorization-code flow (:meth:`~GoogleDriveConnector.authorization_url`,
  ``authorize``, ``refresh``); the connector keeps the current TokenSet for its requests.
* ``enumerate`` walks folders breadth first (each parent before its children) with a
  ``fields`` mask and ``pageToken`` pagination.
* ``read`` streams ``alt=media``; Google native documents have no bytes and must use
  ``export`` (``files.export``, falling back to the file's ``exportLinks`` above the 10 MB
  export limit).
* ``write`` uses a multipart upload up to ``simple_upload_limit`` and a resumable session
  above it (or when ``WriteOptions.resumable``), in chunks that are multiples of 256 KiB.
  A ``meta.mime_type`` naming a Docs, Sheets or Slides type converts the Office upload to the
  native type (``Capability.NATIVE_IMPORT``).
* ``md5Checksum`` is the content hash; revisions are versions; the changes API with a
  ``startPageToken`` cursor is the change feed.

HTTP 401 maps to :class:`AuthExpiredError`, 429 and 403 rate-limit reasons to
:class:`RateLimitedError` (with Retry-After), 5xx, 408 and network errors to
:class:`TransientConnectorError`, and 404 to :class:`ItemNotFoundError`. The default HTTP
client enforces TLS 1.2 or later (Req 14.3).
"""

from __future__ import annotations

import json
import math
import re
import secrets
import ssl
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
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
    PermissionResult,
    PrincipalType,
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

API_URL: Final = "https://www.googleapis.com/drive/v3"
UPLOAD_URL: Final = "https://www.googleapis.com/upload/drive/v3"
TOKEN_URL: Final = "https://oauth2.googleapis.com/token"  # noqa: S105 - an endpoint, not a secret
AUTH_URL: Final = "https://accounts.google.com/o/oauth2/v2/auth"
DEFAULT_SCOPES: Final = ("https://www.googleapis.com/auth/drive",)
DIRECTORY_URL: Final = "https://admin.googleapis.com/admin/directory/v1"
# Add these to ``scopes`` (as an administrator) to import the user directory (Req 5.1).
DIRECTORY_SCOPES: Final = (
    "https://www.googleapis.com/auth/admin.directory.user.readonly",
    "https://www.googleapis.com/auth/admin.directory.group.readonly",
)

FOLDER_MIME: Final = "application/vnd.google-apps.folder"
GOOGLE_APPS_PREFIX: Final = "application/vnd.google-apps."
# Native types Drive converts Office uploads into (Req 2.5), with the Office upload type.
NATIVE_IMPORT_TYPES: Final[Mapping[str, str]] = {
    "application/vnd.google-apps.document": (
        "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    ),
    "application/vnd.google-apps.spreadsheet": (
        "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    ),
    "application/vnd.google-apps.presentation": (
        "application/vnd.openxmlformats-officedocument.presentationml.presentation"
    ),
}

HASH_ALGORITHM: Final = "md5"
KIB: Final = 1024
MIB: Final = 1024 * KIB
UPLOAD_GRANULARITY: Final = 256 * KIB  # resumable chunks must be multiples of this
DEFAULT_UPLOAD_CHUNK: Final = 8 * MIB
SIMPLE_UPLOAD_LIMIT: Final = 5 * MIB  # Drive's multipart upload limit
MAX_FILE_SIZE: Final = 5 * 1024**4  # 5 TiB
MAX_PARENT_DEPTH: Final = 256
CHUNK_RETRIES: Final = 3

FILE_FIELDS: Final = (
    "id,name,mimeType,parents,size,md5Checksum,createdTime,modifiedTime,"
    "owners(emailAddress),driveId,headRevisionId,trashed"
)
LIST_FIELDS: Final = f"nextPageToken,files({FILE_FIELDS})"
WRITE_FIELDS: Final = "id,name,mimeType,size,md5Checksum,headRevisionId"
PERMISSION_FIELDS: Final = (
    "nextPageToken,permissions(id,type,role,emailAddress,domain,deleted,"
    "permissionDetails(inherited))"
)
REVISION_FIELDS: Final = "nextPageToken,revisions(id,size,md5Checksum,modifiedTime,mimeType)"
CHANGE_FIELDS: Final = (
    f"nextPageToken,newStartPageToken,changes(changeType,removed,fileId,file({FILE_FIELDS}))"
)
FULL_HISTORY_CURSOR: Final = "1"  # Drive page tokens count from 1: the whole change log

_RATE_LIMIT_REASONS: Final = frozenset(
    {"rateLimitExceeded", "userRateLimitExceeded", "sharingRateLimitExceeded"}
)
_ALLOWED_HOST_SUFFIXES: Final = (".googleapis.com", ".google.com", ".googleusercontent.com")
_MIME_RE: Final = re.compile(r"^[A-Za-z0-9!#$&^_.+-]+/[A-Za-z0-9!#$&^_.+-]+$")
_ALL_DRIVES: Final = {"supportsAllDrives": "true"}

Json = dict[str, Any]


class UploadSessionExpiredError(TransientConnectorError):
    """The resumable session is gone; ConnectorClient retries the whole write."""

    code = "UPLOAD_SESSION_EXPIRED"


def tls_context() -> ssl.SSLContext:
    """A certificate-verifying SSL context that refuses anything older than TLS 1.2."""
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


def default_http_client() -> httpx.AsyncClient:
    return httpx.AsyncClient(
        verify=tls_context(),
        timeout=httpx.Timeout(60.0, connect=15.0),
        follow_redirects=False,
    )


def parse_retry_after(value: str | None, now: datetime) -> float | None:
    """Seconds to wait from a Retry-After header (delta-seconds or HTTP-date), or None."""
    if value is None or not value.strip():
        return None
    text = value.strip()
    try:
        seconds = float(text)
    except ValueError:
        try:
            when = parsedate_to_datetime(text)
        except (TypeError, ValueError, IndexError):
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        seconds = (when - now).total_seconds()
    if not math.isfinite(seconds):
        return None
    return max(0.0, seconds)


def _error_info(resp: httpx.Response) -> tuple[str | None, str]:
    """``(reason, message)`` from a Google API or OAuth error body."""
    try:
        body = resp.json()
    except ValueError:
        return None, ""
    if not isinstance(body, dict):
        return None, ""
    err = body.get("error")
    if isinstance(err, str):  # OAuth token endpoint
        return err, str(body.get("error_description", ""))
    if not isinstance(err, dict):
        return None, ""
    reason: str | None = None
    errors = err.get("errors")
    if isinstance(errors, list) and errors and isinstance(errors[0], dict):
        raw = errors[0].get("reason")
        reason = str(raw) if raw is not None else None
    if reason is None:
        details = err.get("details")
        if isinstance(details, list):
            for detail in details:
                if isinstance(detail, dict) and detail.get("reason"):
                    reason = str(detail["reason"])
                    break
    if reason is None and err.get("status"):
        reason = str(err["status"])
    return reason, str(err.get("message", ""))


def _format_time(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _quote(value: str) -> str:
    """Escape a string literal for a Drive ``q`` expression."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _content_type(mime_type: str | None) -> str:
    if mime_type and _MIME_RE.match(mime_type):
        return mime_type
    return "application/octet-stream"


def _is_native(mime_type: str | None) -> bool:
    return (
        mime_type is not None
        and mime_type.startswith(GOOGLE_APPS_PREFIX)
        and mime_type != FOLDER_MIME
    )


def _join(parent_path: str, name: str) -> str:
    return parent_path.rstrip("/") + "/" + name


def _int(value: object) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


def _check_google_url(url: str) -> None:
    """Refuse to send a bearer token anywhere but an HTTPS Google host."""
    parts = urlsplit(url)
    host = (parts.hostname or "").lower()
    if parts.scheme != "https" or not host.endswith(_ALLOWED_HOST_SUFFIXES):
        raise ConnectorError("unexpected provider URL", code="PROVIDER_ERROR")


def _split_name(name: str) -> tuple[str, str]:
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        return name, ""
    return stem, f".{ext}"


def _parse_cursor(cursor: str) -> tuple[str, int]:
    token, sep, offset = cursor.rpartition(":")
    if not sep:
        token, offset = cursor, "0"
    if not token or not offset.isdigit():
        raise ConnectorError(f"invalid cursor {cursor!r}", code="INVALID_CURSOR")
    return token, int(offset)


def _range_end(resp: httpx.Response) -> int:
    """Bytes the upload session has persisted, from a 308 response's Range header."""
    header = resp.headers.get("Range")
    if not header:
        return 0
    match = re.fullmatch(r"bytes=0-(\d+)", header.strip())
    if match is None:
        raise ConnectorError("malformed upload Range header", code="PROVIDER_ERROR")
    return int(match.group(1)) + 1


def _utcnow() -> datetime:
    return datetime.now(UTC)


class GoogleDriveConnector(Connector):
    """Google Drive (My Drive or one Shared Drive) through the Drive API v3."""

    kind: ClassVar[ConnectorKind] = "storage"
    capabilities: frozenset[Capability] = frozenset(
        {
            Capability.HASH,
            Capability.VERSIONS,
            Capability.TIMESTAMPS,
            Capability.CHANGE_FEED,
            Capability.PERMISSIONS,
            Capability.RESUMABLE_UPLOAD,
            Capability.EXPORT,
            Capability.NATIVE_IMPORT,
            Capability.DIRECTORY,
        }
    )

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str | None = None,
        tokens: TokenSet | None = None,
        drive_id: str | None = None,
        redirect_uri: str | None = None,
        scopes: Iterable[str] = DEFAULT_SCOPES,
        org_domains: Iterable[str] = (),
        http: httpx.AsyncClient | None = None,
        clock: Callable[[], datetime] = _utcnow,
        upload_chunk_size: int = DEFAULT_UPLOAD_CHUNK,
        simple_upload_limit: int = SIMPLE_UPLOAD_LIMIT,
        page_size: int = 1000,
        permanent_delete: bool = False,
        customer: str = "my_customer",
    ) -> None:
        """Create a connector.

        ``org_domains`` lists the source organization's email domains; permissions for
        principals outside them are marked ``external``. ``permanent_delete=False`` (the
        default) moves deleted objects to the trash so a mistaken delete can be undone.
        """
        if upload_chunk_size <= 0 or upload_chunk_size % UPLOAD_GRANULARITY:
            raise ValueError("upload_chunk_size must be a positive multiple of 256 KiB")
        if not 0 < simple_upload_limit <= SIMPLE_UPLOAD_LIMIT:
            raise ValueError("simple_upload_limit must be in (0, 5 MiB]")
        if not 1 <= page_size <= 1000:
            raise ValueError("page_size must be in [1, 1000]")
        self.client_id = client_id
        self._client_secret = client_secret
        self._tokens = tokens
        self.drive_id = drive_id
        self.redirect_uri = redirect_uri
        self.scopes = tuple(scopes)
        self.org_domains = frozenset(d.lower().lstrip("@") for d in org_domains)
        self._owns_http = http is None
        self._http = http or default_http_client()
        self._clock = clock
        self.upload_chunk_size = upload_chunk_size
        self.simple_upload_limit = simple_upload_limit
        self.page_size = page_size
        self.permanent_delete = permanent_delete
        # Directory API customer: "my_customer" is the account of the authorized admin.
        self.customer = customer
        self._root_id: str | None = drive_id
        self._parents: dict[str, Json] = {}  # folder metadata cache for path resolution

    # ----- lifecycle and tokens -----

    @property
    def tokens(self) -> TokenSet | None:
        return self._tokens

    def set_tokens(self, tokens: TokenSet) -> None:
        """Install tokens, for example after ConnectorClient loaded them from the store."""
        self._tokens = tokens

    async def aclose(self) -> None:
        if self._owns_http:
            await self._http.aclose()

    async def __aenter__(self) -> GoogleDriveConnector:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    @property
    def root(self) -> DestRef:
        return DestRef(self.drive_id or "root", "/")

    def limits(self) -> ProviderLimits:
        # Drive has no path length limit and allows any character; "/" is excluded because
        # the Platform uses it as the path separator.
        return ProviderLimits(
            max_path_length=32_767,
            max_name_length=32_767,
            invalid_chars=frozenset({"/"}),
            max_file_size=MAX_FILE_SIZE,
            simple_upload_limit=self.simple_upload_limit,
        )

    # ----- OAuth 2.0 (Req 1.2) -----

    def authorization_url(
        self,
        state: str,
        *,
        redirect_uri: str | None = None,
        code_challenge: str | None = None,
        login_hint: str | None = None,
    ) -> str:
        """The consent URL for the authorization-code flow, asking for a refresh token."""
        uri = redirect_uri or self.redirect_uri
        if not uri:
            raise ValueError("redirect_uri is required")
        params = {
            "client_id": self.client_id,
            "redirect_uri": uri,
            "response_type": "code",
            "scope": " ".join(self.scopes),
            "access_type": "offline",
            "prompt": "consent",
            "include_granted_scopes": "true",
            "state": state,
        }
        if code_challenge:
            params["code_challenge"] = code_challenge
            params["code_challenge_method"] = "S256"
        if login_hint:
            params["login_hint"] = login_hint
        return f"{AUTH_URL}?{urlencode(params)}"

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        redirect_uri = ctx.redirect_uri or self.redirect_uri
        if not ctx.authorization_code or not redirect_uri:
            raise ConnectorError(
                "authorization_code and redirect_uri are required", code="INVALID_REQUEST"
            )
        form = {
            "grant_type": "authorization_code",
            "code": ctx.authorization_code,
            "redirect_uri": redirect_uri,
            "client_id": self.client_id,
        }
        if self._client_secret:
            form["client_secret"] = self._client_secret
        verifier = ctx.params.get("code_verifier")
        if verifier:
            form["code_verifier"] = verifier
        body = await self._token_request(form, refreshing=False)
        self._tokens = self._token_set(body, previous=None)
        return self._tokens

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        if not tokens.refresh_token:
            raise AuthRefreshError("no refresh token")
        form = {
            "grant_type": "refresh_token",
            "refresh_token": tokens.refresh_token,
            "client_id": self.client_id,
        }
        if self._client_secret:
            form["client_secret"] = self._client_secret
        body = await self._token_request(form, refreshing=True)
        self._tokens = self._token_set(body, previous=tokens)
        return self._tokens

    async def _token_request(self, form: dict[str, str], *, refreshing: bool) -> Json:
        try:
            resp = await self._http.post(TOKEN_URL, data=form)
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"network error: {type(exc).__name__}") from exc
        if resp.status_code == 200:
            body = resp.json()
            if isinstance(body, dict) and isinstance(body.get("access_token"), str):
                return body
            raise ConnectorError("token response without access_token", code="PROVIDER_ERROR")
        if resp.status_code == 429:
            raise RateLimitedError(
                "token endpoint rate limited",
                retry_after=parse_retry_after(resp.headers.get("Retry-After"), self._clock()),
            )
        if resp.status_code >= 500:
            raise TransientConnectorError(f"token endpoint HTTP {resp.status_code}")
        reason, _ = _error_info(resp)
        detail = reason or f"HTTP {resp.status_code}"
        if refreshing:
            raise AuthRefreshError(f"token refresh rejected: {detail}")
        raise ConnectorError(f"authorization rejected: {detail}", code="AUTH_FAILED")

    def _token_set(self, body: Json, previous: TokenSet | None) -> TokenSet:
        expires_in = body.get("expires_in")
        expires_at = (
            self._clock() + timedelta(seconds=float(expires_in))
            if isinstance(expires_in, int | float)
            else None
        )
        scope = body.get("scope")
        scopes = (
            tuple(str(scope).split())
            if scope
            else (previous.scopes if previous is not None else self.scopes)
        )
        refresh_token = body.get("refresh_token") or (
            previous.refresh_token if previous is not None else None
        )
        return TokenSet(
            access_token=str(body["access_token"]),
            refresh_token=refresh_token,
            expires_at=expires_at,
            scopes=scopes,
        )

    # ----- HTTP plumbing -----

    def _auth_headers(self) -> dict[str, str]:
        if self._tokens is None:
            raise AuthExpiredError("not authorized")
        return {"Authorization": f"Bearer {self._tokens.access_token}"}

    def _raise_for(self, resp: httpx.Response) -> None:
        status = resp.status_code
        reason, message = _error_info(resp)
        detail = f"HTTP {status}" + (f" {reason}" if reason else "")
        if message:
            detail += f": {message}"
        retry_after = parse_retry_after(resp.headers.get("Retry-After"), self._clock())
        if status == 401:
            raise AuthExpiredError(detail)
        if status == 429 or (status == 403 and reason in _RATE_LIMIT_REASONS):
            raise RateLimitedError(detail, retry_after=retry_after)
        if status >= 500 or status == 408:
            raise TransientConnectorError(detail)
        if status == 404:
            raise ItemNotFoundError(detail)
        if status == 403 and reason == "exportSizeLimitExceeded":
            raise ConnectorError(detail, code="EXPORT_TOO_LARGE")
        if status == 403 and reason == "storageQuotaExceeded":
            raise ConnectorError(detail, code="QUOTA_EXCEEDED")
        codes = {400: "INVALID_REQUEST", 403: "FORBIDDEN", 409: "CONFLICT", 413: "FILE_TOO_LARGE"}
        raise ConnectorError(detail, code=codes.get(status, "PROVIDER_ERROR"))

    async def _send(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: Json | None = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
        ok: tuple[int, ...] = (),
    ) -> httpx.Response:
        """Send one request; raise the mapped ConnectorError unless 2xx or in ``ok``."""
        request_headers = {**self._auth_headers(), **(headers or {})}
        try:
            resp = await self._http.request(
                method,
                url,
                params=dict(params) if params else None,
                json=json_body,
                content=content,
                headers=request_headers,
            )
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"network error: {type(exc).__name__}") from exc
        if resp.status_code >= 300 and resp.status_code not in ok:
            self._raise_for(resp)
        return resp

    async def _json(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str] | None = None,
        json_body: Json | None = None,
    ) -> Json:
        resp = await self._send(method, url, params=params, json_body=json_body)
        if resp.status_code == 204 or not resp.content:
            return {}
        body = resp.json()
        if not isinstance(body, dict):
            raise ConnectorError("unexpected response body", code="PROVIDER_ERROR")
        return body

    async def _pages(self, url: str, params: Mapping[str, str], key: str) -> AsyncIterator[Json]:
        """Yield the ``key`` entries of every page of a paginated list call."""
        query = dict(params)
        while True:
            page = await self._json("GET", url, params=query)
            for entry in page.get(key) or []:
                if isinstance(entry, dict):
                    yield entry
            token = page.get("nextPageToken")
            if not token:
                return
            query["pageToken"] = str(token)

    async def _download(
        self,
        url: str,
        params: Mapping[str, str] | None,
        chunk_size: int,
        *,
        follow_redirects: bool = False,
    ) -> AsyncIterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        headers = self._auth_headers()
        try:
            async with self._http.stream(
                "GET",
                url,
                params=dict(params) if params else None,
                headers=headers,
                follow_redirects=follow_redirects,
            ) as resp:
                if resp.status_code >= 300:
                    await resp.aread()
                    self._raise_for(resp)
                async for chunk in resp.aiter_bytes(chunk_size):
                    yield chunk
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"network error: {type(exc).__name__}") from exc

    # ----- metadata and paths -----

    async def _get_file(self, file_id: str, fields: str = FILE_FIELDS) -> Json:
        return await self._json(
            "GET", f"{API_URL}/files/{file_id}", params={**_ALL_DRIVES, "fields": fields}
        )

    async def _drive_root_id(self) -> str:
        if self._root_id is None:
            body = await self._get_file("root", "id")
            self._root_id = str(body["id"])
        return self._root_id

    async def _is_root(self, file: Json) -> bool:
        file_id = file.get("id")
        if file_id is not None and file_id == file.get("driveId"):
            return True  # a shared drive's root folder
        return file_id == await self._drive_root_id()

    async def _scope_parent(self, file: Json) -> str | None:
        parents = file.get("parents") or []
        if not parents:
            return None
        parent = str(parents[0])
        return None if parent == await self._drive_root_id() else parent

    async def _path_of(self, file: Json) -> str:
        """The file's path from its drive root, found by walking ``parents``."""
        names: list[str] = []
        current = file
        for _ in range(MAX_PARENT_DEPTH):
            if await self._is_root(current):
                break
            names.append(str(current.get("name", "")))
            parents = current.get("parents") or []
            if not parents:
                break  # top of what the user can see, e.g. shared with them
            parent_id = str(parents[0])
            cached = self._parents.get(parent_id)
            if cached is None:
                try:
                    cached = await self._get_file(parent_id, "id,name,parents,driveId")
                except ItemNotFoundError:
                    break  # parent not visible to this user
                if len(self._parents) >= 10_000:
                    self._parents.clear()
                self._parents[parent_id] = cached
            current = cached
        return "/" + "/".join(reversed(names))

    def _meta(self, file: Json, path: str, parent_id: str | None) -> ItemMeta:
        mime = file.get("mimeType")
        is_folder = mime == FOLDER_MIME
        md5 = file.get("md5Checksum")
        owners = file.get("owners") or []
        owner = None
        if owners and isinstance(owners[0], dict) and owners[0].get("emailAddress"):
            owner = str(owners[0]["emailAddress"])
        extra: dict[str, str] = {}
        if file.get("driveId"):
            extra["drive_id"] = str(file["driveId"])
        if file.get("headRevisionId"):
            extra["head_revision_id"] = str(file["headRevisionId"])
        return ItemMeta(
            source_id=str(file["id"]),
            name=str(file.get("name", "")),
            path=path,
            type=ItemType.FOLDER if is_folder else ItemType.FILE,
            parent_id=parent_id,
            size=0 if is_folder else _int(file.get("size")),
            mime_type=str(mime) if mime else None,
            hash=str(md5) if md5 and not is_folder else None,
            hash_algorithm=HASH_ALGORITHM if md5 and not is_folder else None,
            created_at=_parse_time(file.get("createdTime")),
            modified_at=_parse_time(file.get("modifiedTime")),
            owner=owner,
            extra=extra,
        )

    def _list_params(self, q: str) -> dict[str, str]:
        params = {
            **_ALL_DRIVES,
            "includeItemsFromAllDrives": "true",
            "q": q,
            "fields": LIST_FIELDS,
            "pageSize": str(self.page_size),
            "orderBy": "folder,name",
        }
        if self.drive_id:
            params["corpora"] = "drive"
            params["driveId"] = self.drive_id
        else:
            params["corpora"] = "allDrives"
        return params

    # ----- enumerate, read, export -----

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        since = scope.modified_since
        # Breadth first: (folder id, folder path, parent_id reported for its children).
        queue: deque[tuple[str, str, str | None]] = deque()
        if scope.root_ids:
            for root_id in scope.root_ids:
                file = await self._get_file(root_id)
                if await self._is_root(file):
                    queue.append((str(file["id"]), "/", None))
                    continue
                meta = self._meta(file, await self._path_of(file), await self._scope_parent(file))
                if not self._before(meta, since):
                    yield meta
                if meta.type is ItemType.FOLDER:
                    queue.append((meta.source_id, meta.path, meta.source_id))
        else:
            queue.append((self.drive_id or "root", "/", None))
        while queue:
            folder_id, folder_path, child_parent = queue.popleft()
            q = f"'{_quote(folder_id)}' in parents and trashed = false"
            if since is not None:
                q += f" and (mimeType = '{FOLDER_MIME}' or modifiedTime >= '{_format_time(since)}')"
            async for file in self._pages(f"{API_URL}/files", self._list_params(q), "files"):
                meta = self._meta(file, _join(folder_path, str(file.get("name", ""))), child_parent)
                if self._before(meta, since):
                    continue
                yield meta
                if meta.type is ItemType.FOLDER:
                    queue.append((meta.source_id, meta.path, meta.source_id))

    @staticmethod
    def _before(meta: ItemMeta, since: datetime | None) -> bool:
        return (
            since is not None
            and not meta.type.is_container
            and meta.modified_at is not None
            and meta.modified_at < since
        )

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        if item.type.is_container:
            raise ConnectorError(f"{item.source_id} is a folder", code="NOT_A_FILE")
        if _is_native(item.mime_type):
            raise ConnectorError(
                "Google native documents have no bytes; use export", code="EXPORT_REQUIRED"
            )
        url = f"{API_URL}/files/{item.source_id}"
        async for chunk in self._download(url, {**_ALL_DRIVES, "alt": "media"}, chunk_size):
            yield chunk

    async def export(self, item: ItemMeta, mime_type: str, chunk_size: int) -> AsyncIterator[bytes]:
        """Render a native document as ``mime_type`` (files.export, then exportLinks)."""
        url = f"{API_URL}/files/{item.source_id}/export"
        yielded = False
        try:
            async for chunk in self._download(url, {"mimeType": mime_type}, chunk_size):
                yielded = True
                yield chunk
            return
        except ConnectorError as exc:
            if yielded or exc.code != "EXPORT_TOO_LARGE":
                raise
        # files.export is capped at 10 MB; exportLinks serve larger documents.
        body = await self._get_file(item.source_id, "exportLinks")
        links = body.get("exportLinks") or {}
        link = links.get(mime_type) if isinstance(links, dict) else None
        if not link:
            raise ConnectorError(f"no export to {mime_type}", code="EXPORT_TOO_LARGE")
        _check_google_url(str(link))
        async for chunk in self._download(str(link), None, chunk_size, follow_redirects=True):
            yield chunk

    # ----- write -----

    async def write(
        self,
        parent: DestRef,
        meta: ItemMeta,
        data: AsyncIterator[bytes],
        opts: WriteOptions,
    ) -> WriteResult:
        if meta.type.is_container:
            return await self._write_folder(parent, meta, data, opts)
        target_mime, upload_mime = self._upload_types(meta)
        existing = await self._find_child(parent.dest_id, meta.name)
        name = meta.name
        if existing is not None:
            if opts.conflict == "keep_both":
                name = await self._unique_name(parent.dest_id, meta.name, folder=False)
            elif existing.get("mimeType") == FOLDER_MIME:
                raise ConnectorError(f"{meta.name!r} exists as a folder", code="CONFLICT")
            elif opts.conflict == "skip":
                return self._result(parent, existing, "skipped", _int(existing.get("size")))
            else:
                return await self._overwrite(parent, existing, meta, data, opts, upload_mime)
        body: Json = {"name": name, "parents": [parent.dest_id]}
        if target_mime:
            body["mimeType"] = target_mime
        if opts.preserve_timestamps:
            if meta.created_at is not None:
                body["createdTime"] = _format_time(meta.created_at)
            if meta.modified_at is not None:
                body["modifiedTime"] = _format_time(meta.modified_at)
        file, sent = await self._upload(data, body, upload_mime, None, opts.resumable)
        return self._result(parent, file, "created", sent)

    async def _overwrite(
        self,
        parent: DestRef,
        existing: Json,
        meta: ItemMeta,
        data: AsyncIterator[bytes],
        opts: WriteOptions,
        upload_mime: str,
    ) -> WriteResult:
        prior = existing.get("headRevisionId")
        file_id = str(existing["id"])
        if prior:
            # Keep the replaced revision so rollback can restore it (Req 8.1).
            await self._json(
                "PATCH",
                f"{API_URL}/files/{file_id}/revisions/{prior}",
                params={"fields": "id"},
                json_body={"keepForever": True},
            )
        body: Json = {}
        if opts.preserve_timestamps and meta.modified_at is not None:
            body["modifiedTime"] = _format_time(meta.modified_at)
        file, sent = await self._upload(data, body, upload_mime, file_id, opts.resumable)
        return self._result(
            parent, file, "overwritten", sent, prior_version_id=str(prior) if prior else None
        )

    async def _write_folder(
        self, parent: DestRef, meta: ItemMeta, data: AsyncIterator[bytes], opts: WriteOptions
    ) -> WriteResult:
        async for chunk in data:
            if chunk:
                raise ConnectorError("folders have no Content", code="INVALID_REQUEST")
        existing = await self._find_child(parent.dest_id, meta.name)
        name = meta.name
        if existing is not None:
            if opts.conflict == "keep_both":
                name = await self._unique_name(parent.dest_id, meta.name, folder=True)
            elif existing.get("mimeType") != FOLDER_MIME:
                raise ConnectorError(f"{meta.name!r} exists as a file", code="CONFLICT")
            else:
                return self._result(parent, existing, "skipped", 0)  # folders merge
        body: Json = {"name": name, "parents": [parent.dest_id], "mimeType": FOLDER_MIME}
        if opts.preserve_timestamps:
            if meta.created_at is not None:
                body["createdTime"] = _format_time(meta.created_at)
            if meta.modified_at is not None:
                body["modifiedTime"] = _format_time(meta.modified_at)
        file = await self._json(
            "POST",
            f"{API_URL}/files",
            params={**_ALL_DRIVES, "fields": WRITE_FIELDS},
            json_body=body,
        )
        return self._result(parent, file, "created", 0)

    @staticmethod
    def _upload_types(meta: ItemMeta) -> tuple[str | None, str]:
        """``(metadata mimeType, upload Content-Type)`` for a file write."""
        if meta.mime_type is not None and meta.mime_type in NATIVE_IMPORT_TYPES:
            return meta.mime_type, NATIVE_IMPORT_TYPES[meta.mime_type]
        if _is_native(meta.mime_type):
            raise ConnectorError(f"cannot upload as {meta.mime_type}", code="UNSUPPORTED_FORMAT")
        content_type = _content_type(meta.mime_type)
        target = content_type if meta.mime_type else None
        return target, content_type

    def _result(
        self,
        parent: DestRef,
        file: Json,
        action: WriteAction,
        sent: int,
        *,
        prior_version_id: str | None = None,
    ) -> WriteResult:
        md5 = file.get("md5Checksum")
        size = _int(file["size"]) if file.get("size") is not None else sent
        return WriteResult(
            ref=DestRef(str(file["id"]), _join(parent.path, str(file.get("name", "")))),
            action=action,
            size=size,
            hash=str(md5) if md5 else None,
            hash_algorithm=HASH_ALGORITHM if md5 else None,
            prior_version_id=prior_version_id,
        )

    async def _find_child(self, parent_id: str, name: str) -> Json | None:
        q = f"name = '{_quote(name)}' and '{_quote(parent_id)}' in parents and trashed = false"
        params = {**self._list_params(q), "pageSize": "10"}
        params.pop("orderBy")
        async for file in self._pages(f"{API_URL}/files", params, "files"):
            return file
        return None

    async def _unique_name(self, parent_id: str, name: str, *, folder: bool) -> str:
        stem, ext = (name, "") if folder else _split_name(name)
        for n in range(1, 10_000):
            candidate = f"{stem} ({n}){ext}"
            if await self._find_child(parent_id, candidate) is None:
                return candidate
        raise ConnectorError(f"no free name for {name!r}", code="CONFLICT")

    async def _upload(
        self,
        data: AsyncIterator[bytes],
        metadata: Json,
        content_type: str,
        file_id: str | None,
        resumable: bool,
    ) -> tuple[Json, int]:
        """Upload Content; multipart when it fits ``simple_upload_limit``, else resumable."""
        iterator = aiter(data)
        head = bytearray()
        exhausted = False
        while len(head) <= self.simple_upload_limit:
            try:
                head += await anext(iterator)
            except StopAsyncIteration:
                exhausted = True
                break
        if exhausted and not resumable:
            return await self._multipart(bytes(head), metadata, content_type, file_id), len(head)
        return await self._resumable(iterator, head, exhausted, metadata, content_type, file_id)

    async def _multipart(
        self, content: bytes, metadata: Json, content_type: str, file_id: str | None
    ) -> Json:
        boundary = f"ocm-{secrets.token_hex(16)}"
        body = b"".join(
            [
                f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n".encode(),
                json.dumps(metadata).encode(),
                f"\r\n--{boundary}\r\nContent-Type: {content_type}\r\n\r\n".encode(),
                content,
                f"\r\n--{boundary}--\r\n".encode(),
            ]
        )
        url = f"{UPLOAD_URL}/files" + (f"/{file_id}" if file_id else "")
        resp = await self._send(
            "PATCH" if file_id else "POST",
            url,
            params={**_ALL_DRIVES, "uploadType": "multipart", "fields": WRITE_FIELDS},
            content=body,
            headers={"Content-Type": f"multipart/related; boundary={boundary}"},
        )
        result = resp.json()
        if not isinstance(result, dict):
            raise ConnectorError("unexpected upload response", code="PROVIDER_ERROR")
        return result

    async def _resumable(
        self,
        iterator: AsyncIterator[bytes],
        buffer: bytearray,
        exhausted: bool,
        metadata: Json,
        content_type: str,
        file_id: str | None,
    ) -> tuple[Json, int]:
        session = await self._start_session(metadata, content_type, file_id)
        size = self.upload_chunk_size
        offset = 0
        while True:
            # Hold more than one chunk before sending, so the final chunk is always known.
            while not exhausted and len(buffer) <= size:
                try:
                    buffer += await anext(iterator)
                except StopAsyncIteration:
                    exhausted = True
            if exhausted and len(buffer) <= size:
                break
            piece = bytes(buffer[:size])
            del buffer[:size]
            if await self._put_chunk(session, piece, offset, None) is not None:
                raise ConnectorError("upload completed early", code="PROVIDER_ERROR")
            offset += size
        total = offset + len(buffer)
        file = await self._put_chunk(session, bytes(buffer), offset, total)
        if file is None:
            raise TransientConnectorError("upload session did not complete")
        return file, total

    async def _start_session(self, metadata: Json, content_type: str, file_id: str | None) -> str:
        url = f"{UPLOAD_URL}/files" + (f"/{file_id}" if file_id else "")
        resp = await self._send(
            "PATCH" if file_id else "POST",
            url,
            params={**_ALL_DRIVES, "uploadType": "resumable", "fields": WRITE_FIELDS},
            json_body=metadata,
            headers={"X-Upload-Content-Type": content_type},
        )
        location = resp.headers.get("Location")
        if not location:
            raise ConnectorError("no upload session URI", code="PROVIDER_ERROR")
        _check_google_url(str(location))
        return str(location)

    async def _put_chunk(
        self, session: str, data: bytes, offset: int, total: int | None
    ) -> Json | None:
        """Send ``data`` at ``offset``; resend what the session did not persist.

        Returns the file resource when the upload completes, otherwise None.
        """
        pos = 0
        stalls = 0
        total_text = "*" if total is None else str(total)
        while True:
            part = data[pos:]
            start = offset + pos
            content_range = (
                f"bytes {start}-{start + len(part) - 1}/{total_text}"
                if part
                else f"bytes */{total_text}"
            )
            try:
                resp = await self._session_put(session, part, content_range)
            except UploadSessionExpiredError:
                raise
            except TransientConnectorError:
                stalls += 1
                if stalls > CHUNK_RETRIES:
                    raise
                # Ask the session how much it stored, then resend from there.
                resp = await self._session_put(session, b"", f"bytes */{total_text}")
            if resp.status_code in (200, 201):
                body = resp.json()
                if not isinstance(body, dict):
                    raise ConnectorError("unexpected upload response", code="PROVIDER_ERROR")
                return body
            persisted = _range_end(resp) - offset
            if persisted < 0:
                raise TransientConnectorError("upload session lost persisted data")
            if persisted >= len(data):
                return None
            if persisted <= pos:
                stalls += 1
                if stalls > CHUNK_RETRIES:
                    raise TransientConnectorError("upload session is not accepting data")
            pos = persisted

    async def _session_put(self, session: str, part: bytes, content_range: str) -> httpx.Response:
        resp = await self._send(
            "PUT",
            session,
            content=part,
            headers={"Content-Range": content_range},
            ok=(308, 404, 410),
        )
        if resp.status_code in (404, 410):
            # The session expired; restarting the whole write is the only way on.
            raise UploadSessionExpiredError("upload session expired")
        return resp

    # ----- permissions -----

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        perms: list[Permission] = []
        url = f"{API_URL}/files/{item.source_id}/permissions"
        params = {**_ALL_DRIVES, "fields": PERMISSION_FIELDS, "pageSize": "100"}
        async for entry in self._pages(url, params, "permissions"):
            if entry.get("deleted"):
                continue
            perm = self._permission(entry)
            if perm is not None:
                perms.append(perm)
        return perms

    def _permission(self, entry: Json) -> Permission | None:
        kind = entry.get("type")
        principal_type: PrincipalType
        if kind in ("user", "group"):
            principal_type = "user" if kind == "user" else "group"
            principal = str(entry.get("emailAddress") or "")
            domain = principal.rpartition("@")[2].lower()
        elif kind == "domain":
            principal_type = "domain"
            principal = str(entry.get("domain") or "")
            domain = principal.lower()
        elif kind == "anyone":
            principal_type, principal, domain = "anyone", "anyone", ""
        else:
            return None
        if not principal:
            return None
        details = entry.get("permissionDetails") or []
        inherited = bool(details) and all(
            isinstance(d, dict) and d.get("inherited") for d in details
        )
        external = (
            bool(self.org_domains)
            and principal_type != "anyone"
            and (domain not in self.org_domains)
        )
        return Permission(
            principal=principal,
            role=str(entry.get("role", "")),
            principal_type=principal_type,
            external=external,
            inherited=inherited,
        )

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        """Create each permission; ``notify=False`` suppresses sharing emails (Req 6.5).

        ``owner`` is applied as ``writer`` (outcome ``downgraded``): transferring ownership
        is not done implicitly. Retryable and auth errors propagate so ConnectorClient can
        retry; creating the same permission again is idempotent on Drive.
        """
        results: list[PermissionResult] = []
        url = f"{API_URL}/files/{ref.dest_id}/permissions"
        for perm in perms:
            role, outcome = perm.role, "applied"
            if role == "owner":
                role, outcome = "writer", "downgraded"
            body: Json = {"type": perm.principal_type, "role": role}
            params = {**_ALL_DRIVES, "fields": "id"}
            emails = perm.principal_type in ("user", "group")
            if emails:
                body["emailAddress"] = perm.principal
                params["sendNotificationEmail"] = "true" if notify else "false"
            elif perm.principal_type == "domain":
                body["domain"] = perm.principal
            try:
                created = await self._json("POST", url, params=params, json_body=body)
            except (RateLimitedError, TransientConnectorError, AuthExpiredError):
                raise
            except ConnectorError:
                results.append(PermissionResult(perm.principal, perm.role, "failed"))
                continue
            results.append(
                PermissionResult(
                    perm.principal,
                    role,
                    "applied" if outcome == "applied" else "downgraded",
                    applied_id=str(created["id"]) if created.get("id") else None,
                    notification_sent=notify and emails,
                )
            )
        return results

    # ----- delete -----

    async def delete(self, ref: DestRef) -> None:
        """Trash the object (default), or delete it permanently with ``permanent_delete``."""
        if ref.dest_id in ("root", self.drive_id) or ref.dest_id == self._root_id:
            raise ConnectorError("cannot delete the drive root", code="INVALID_REQUEST")
        url = f"{API_URL}/files/{ref.dest_id}"
        if self.permanent_delete:
            await self._send("DELETE", url, params=_ALL_DRIVES)
        else:
            await self._json(
                "PATCH", url, params={**_ALL_DRIVES, "fields": "id"}, json_body={"trashed": True}
            )

    # ----- versions -----

    async def list_versions(self, item: ItemMeta) -> list[VersionMeta]:
        """Prior revisions, oldest first. Native documents return none: their revisions
        have no downloadable bytes."""
        if item.type.is_container or _is_native(item.mime_type):
            return []
        url = f"{API_URL}/files/{item.source_id}/revisions"
        revisions = [
            rev
            async for rev in self._pages(
                url, {"fields": REVISION_FIELDS, "pageSize": "1000"}, "revisions"
            )
        ]
        versions = []
        for rev in revisions[:-1]:  # the last revision is the current content
            md5 = rev.get("md5Checksum")
            versions.append(
                VersionMeta(
                    version_id=str(rev["id"]),
                    size=_int(rev.get("size")),
                    hash=str(md5) if md5 else None,
                    hash_algorithm=HASH_ALGORITHM if md5 else None,
                    modified_at=_parse_time(rev.get("modifiedTime")),
                )
            )
        return versions

    async def read_version(
        self, item: ItemMeta, version_id: str, chunk_size: int
    ) -> AsyncIterator[bytes]:
        url = f"{API_URL}/files/{item.source_id}/revisions/{version_id}"
        async for chunk in self._download(url, {"alt": "media"}, chunk_size):
            yield chunk

    async def restore_version(self, ref: DestRef, version_id: str) -> None:
        """Upload the revision's bytes as new current content (Drive has no restore call)."""
        rev = await self._json(
            "GET",
            f"{API_URL}/files/{ref.dest_id}/revisions/{version_id}",
            params={"fields": "id,mimeType"},
        )
        content_type = _content_type(rev.get("mimeType"))
        item = ItemMeta(ref.dest_id, "", ref.path, ItemType.FILE, mime_type=content_type)
        stream = self.read_version(item, version_id, self.upload_chunk_size)
        await self._upload(stream, {}, content_type, ref.dest_id, False)

    # ----- directory (Req 5.1) -----

    async def list_users(self) -> AsyncIterator[DirectoryEntry]:
        """Workspace users from the Admin SDK Directory API (``users.list``).

        Needs an administrator's token with ``admin.directory.user.readonly``
        (:data:`DIRECTORY_SCOPES`). Suspended and archived users are inactive.
        """
        self.require(Capability.DIRECTORY)
        params = {
            "customer": self.customer,
            "maxResults": "500",
            "fields": "nextPageToken,users(id,primaryEmail,name(fullName),suspended,archived)",
        }
        async for raw in self._pages(f"{DIRECTORY_URL}/users", params, "users"):
            principal_id = text_or_none(raw.get("id"))
            if principal_id is None:
                continue
            name = raw.get("name")
            yield DirectoryEntry(
                principal_id=principal_id,
                kind="user",
                email=text_or_none(raw.get("primaryEmail")),
                display_name=text_or_none(name.get("fullName")) if isinstance(name, dict) else None,
                active=not (raw.get("suspended") is True or raw.get("archived") is True),
            )

    async def list_groups(self) -> AsyncIterator[DirectoryEntry]:
        """Workspace groups (``groups.list``; ``admin.directory.group.readonly``)."""
        self.require(Capability.DIRECTORY)
        params = {
            "customer": self.customer,
            "maxResults": "200",
            "fields": "nextPageToken,groups(id,email,name)",
        }
        async for raw in self._pages(f"{DIRECTORY_URL}/groups", params, "groups"):
            principal_id = text_or_none(raw.get("id"))
            if principal_id is None:
                continue
            yield DirectoryEntry(
                principal_id=principal_id,
                kind="group",
                email=text_or_none(raw.get("email")),
                display_name=text_or_none(raw.get("name")),
            )

    # ----- changes -----

    async def start_cursor(self) -> str:
        """The current change-feed position (``changes.getStartPageToken``)."""
        params = dict(_ALL_DRIVES)
        if self.drive_id:
            params["driveId"] = self.drive_id
        body = await self._json("GET", f"{API_URL}/changes/startPageToken", params=params)
        return str(body["startPageToken"])

    async def changes(self, cursor: str | None) -> AsyncIterator[Change]:
        """Changes after ``cursor``; None starts at the beginning of the change log.

        A cursor is ``<pageToken>:<offset>`` (resume inside a page) or a bare page token.
        Drive does not say whether a change created the file; ``created`` is reported when
        ``createdTime == modifiedTime``.
        """
        token, skip = _parse_cursor(cursor or FULL_HISTORY_CURSOR)
        params = {
            **_ALL_DRIVES,
            "includeItemsFromAllDrives": "true",
            "includeRemoved": "true",
            "pageSize": str(self.page_size),
            "fields": CHANGE_FIELDS,
        }
        if self.drive_id:
            params["driveId"] = self.drive_id
        while True:
            page = await self._json(
                "GET", f"{API_URL}/changes", params={**params, "pageToken": token}
            )
            entries = [e for e in page.get("changes") or [] if isinstance(e, dict)]
            next_token = page.get("nextPageToken")
            after = next_token or page.get("newStartPageToken")
            for index in range(skip, len(entries)):
                at_end = index + 1 == len(entries)
                next_cursor = str(after) if at_end and after else f"{token}:{index + 1}"
                change = await self._change(entries[index], next_cursor)
                if change is not None:
                    yield change
            if not next_token:
                return
            token, skip = str(next_token), 0

    async def _change(self, entry: Json, cursor: str) -> Change | None:
        if entry.get("changeType") == "drive":
            return None
        file_id = entry.get("fileId")
        if not file_id:
            return None
        file = entry.get("file")
        if entry.get("removed") or not isinstance(file, dict) or file.get("trashed"):
            return Change("deleted", str(file_id), cursor, None)
        meta = self._meta(file, await self._path_of(file), await self._scope_parent(file))
        created = file.get("createdTime") is not None and (
            file.get("createdTime") == file.get("modifiedTime")
        )
        return Change("created" if created else "modified", meta.source_id, cursor, meta)

    # ----- shared drives -----

    async def list_shared_drives(self) -> list[tuple[str, str]]:
        """``(id, name)`` of every Shared Drive the user can see, for choosing ``drive_id``."""
        drives = []
        params = {"fields": "nextPageToken,drives(id,name)", "pageSize": "100"}
        async for drive in self._pages(f"{API_URL}/drives", params, "drives"):
            drives.append((str(drive["id"]), str(drive.get("name", ""))))
        return drives
