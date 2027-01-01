"""Citrix ShareFile Storage_Connector over the ShareFile REST API v3 (Req 3.1).

Every API call goes to ``https://{subdomain}.{apicp}/sf/v3`` (``apicp`` is normally
``sf-api.com``), an OData service:

* ``Items({id})`` reads an item; ``Items({id})/Children`` lists a folder with ``$top``/
  ``$skip`` paging and ``$select``; ``Items({id})/Folder`` creates a folder;
* ``Items({id})/Download`` downloads (a redirect to a storage zone);
* ``Items({id})/Upload2`` returns an UploadSpecification whose ``ChunkUri`` receives the
  bytes: ``Method=Standard`` for files that fit in one chunk, ``Method=Streamed`` (chunked,
  with ``index``, ``byteOffset`` and an MD5 ``hash`` per chunk, and ``finish=true`` plus the
  whole-file ``filehash`` on the last) for larger ones;
* ``Items({id})/Versions`` lists versions; ``Items({id})/AccessControls`` reads folder
  permissions and ``AccessControls/BulkSet`` writes them;
* ``Groups`` resolves group names to ids.

Special folder ids: ``home`` (the user's My Files & Folders), ``allshared`` (Shared
Folders), ``top`` (the virtual top level), ``favorites``, and ``root`` (the account root,
administrators only). ``root_id`` (default ``home``) is enumerated when the scope names no
roots. A special root is never yielded itself; its children get ``parent_id=None`` and paths
``/name``.

Authentication is OAuth 2.0. The authorization-code redirect carries ``code``,
``subdomain``, ``apicp`` and ``appcp``; pass the last three in ``AuthContext.params``. The
code and refresh token are exchanged at ``https://{subdomain}.{appcp}/oauth/token``. The
token response repeats ``subdomain``/``apicp``/``appcp``, and the API base URL is derived
from it. Control-plane domains must be on an allowlist so the bearer token never goes to a
host a response picked. Access tokens last 8 hours.

Error mapping: 401 -> :class:`AuthExpiredError`; 429 -> :class:`RateLimitedError` with
``Retry-After``; other 5xx (except 507) and network errors -> :class:`TransientConnectorError`;
404 -> :class:`ItemNotFoundError`; other statuses -> :class:`ConnectorError` with a stable
code. All connections require TLS 1.2 or later.

Hash: ShareFile reports a file's MD5 (``Hash``); writes compute MD5 locally and compare it
with the MD5 the upload reply reports.

ShareFile has no change feed in API v3, so ``Capability.CHANGE_FEED`` is not declared and
delta passes fall back to ``modified_at`` comparison.

API behaviors this module assumes (not fully specified by ShareFile's documentation):

* ``$select`` accepts the derived-type properties ``Hash`` (File) and ``FileCount`` (Folder)
  next to base Item properties, and ``odata.type`` is always returned. An item without
  ``odata.type`` is a folder when it has ``FileCount``, else a file. Other item types (Link,
  Note, SymbolicLink) are skipped by enumeration.
* ``Children`` paging ends at a page shorter than ``$top``; ``$top`` is at most 1000.
* ``Download`` answers 302 with the storage-zone URL. That URL, and the ``ChunkUri`` of an
  upload, are pre-authenticated, so the bearer token is sent only to the API host.
* ``Upload2`` takes a JSON UploadRequestParams body (``Method``, ``Raw``, ``FileName``,
  ``FileLength``, ``Overwrite``, ``Unzip``, ``Notify``, ``ClientCreatedDate``,
  ``ClientModifiedDate``). With ``Raw=true`` each POST to ``ChunkUri`` carries raw bytes.
  Adding ``fmt=json`` to the final POST returns ``{"error": false, "value": [{"id", "md5",
  "size", "filename", ...}]}``; a reply with ``"error": true`` (even on HTTP 200) or a text
  reply starting with ``ERROR`` is a failed upload. When the reply has no id, the file is
  looked up by name in the parent folder.
* ``Overwrite=true`` adds a new version (with a new item id) when the account keeps versions;
  the previous item id stays readable as a version and is returned as
  ``prior_version_id``. ``keep_both`` picks a free ``name (n).ext`` itself and uploads with
  ``Overwrite=false``; ``skip`` checks before uploading. Name checks list the parent folder,
  because API v3 has no documented lookup by name under a parent id.
* Only file timestamps can be set (``ClientCreatedDate``/``ClientModifiedDate``); folder
  times are server-set.
* ``Versions`` lists every version, including the current one, which is excluded by id. Each
  version is an item, so ``Items({versionId})/Download`` reads it. ShareFile has no restore
  call: :meth:`ShareFileConnector.restore_version` re-uploads the old version over the
  current one.
* ``DELETE Items({id})?singleversion=false`` removes every version of a file, or a folder
  with its contents, into the recycle bin.
* Permissions exist on folders only; files report none. ``AccessControls?$expand=Principal``
  returns one feed without paging, and gives no inherited flag, so ``inherited`` is False.
  ``BulkSet`` (``NotifyUser`` at the top level and per entry, ``Recursive=false``) has no
  per-entry result, so entries are verified by reading the access controls back. Users are
  addressed by email, groups by id. ``applied_id`` is the principal id, which with the
  folder id identifies the access control (``AccessControls(principalid=,itemid=)``).
* Limits: 100 GB per file (ShareFile's documented cap). Names of at most 255 characters
  without ``\\ / : * ? " < > |`` or control characters, and paths of at most 4096
  characters, are assumed; ShareFile does not document either limit.
"""

from __future__ import annotations

import dataclasses
import hashlib
import re
import ssl
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar, Final, Literal
from urllib.parse import urlencode, urlsplit

import httpx

from .directory_util import text_or_none
from .interface import (
    AuthContext,
    AuthExpiredError,
    AuthRefreshError,
    Capability,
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

HASH_ALGORITHM: Final = "md5"

KIB: Final = 1024
MIB: Final = 1024 * KIB
GIB: Final = 1024 * MIB
MIN_CHUNK: Final = MIB
MAX_CHUNK: Final = 256 * MIB
DEFAULT_CHUNK: Final = 8 * MIB
"""Files up to one chunk use ``Method=Standard``; larger files are streamed in chunks."""

SHAREFILE_LIMITS: Final = ProviderLimits(
    max_path_length=4096,  # assumed; ShareFile documents no path limit
    max_name_length=255,  # assumed
    invalid_chars=frozenset('\\/:*?"<>|'),
    max_file_size=100 * 1000**3,  # "100GB" per file for uploads and downloads
    simple_upload_limit=DEFAULT_CHUNK,
)

SPECIAL_ROOTS: Final = frozenset({"home", "allshared", "top", "favorites", "root"})
API_CONTROL_PLANES: Final = frozenset({"sf-api.com", "sf-api.eu", "securevdr.com"})
APP_CONTROL_PLANES: Final = frozenset({"sharefile.com", "sharefile.eu", "securevdr.com"})
CHILD_SELECT: Final = (
    "Id,Name,FileName,FileSizeBytes,Hash,CreationDate,ClientCreatedDate,"
    "ClientModifiedDate,ProgenyEditDate,StreamID,FileCount"
)

FLAGS: Final = ("CanView", "CanDownload", "CanUpload", "CanDelete", "CanManagePermissions")
ROLE_FLAGS: Final[dict[str, frozenset[str]]] = {
    "viewer": frozenset({"CanView"}),
    "downloader": frozenset({"CanView", "CanDownload"}),
    "uploader": frozenset({"CanView", "CanUpload"}),
    "contributor": frozenset({"CanView", "CanDownload", "CanUpload"}),
    "editor": frozenset({"CanView", "CanDownload", "CanUpload", "CanDelete"}),
    "manager": frozenset(FLAGS),
}
"""ShareFile roles, lowest first. ``owner`` (``IsOwner``) is read-only: writing it downgrades
to ``manager``."""
OWNER_ROLE: Final = "owner"

_SUBDOMAIN_RE: Final = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_ID_RE: Final = re.compile(r"^[A-Za-z0-9_-]{1,128}$")
_MD5_RE: Final = re.compile(r"^[0-9a-fA-F]{32}$")
_FRACTION_RE: Final = re.compile(r"(\.\d{6})\d+")
_REDIRECTS: Final = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS: Final = 3
_MAX_KEEP_BOTH: Final = 1000
_STATUS_CODES: Final = {
    400: "INVALID_REQUEST",
    403: "FORBIDDEN",
    409: "CONFLICT",
    413: "FILE_TOO_LARGE",
    423: "LOCKED",
    507: "QUOTA_EXCEEDED",
}

type Json = dict[str, Any]
type ItemKind = Literal["file", "folder"]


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


def _error_text(response: httpx.Response) -> str:
    """Short provider error text: OData ``message.value``, ``message``, or OAuth fields."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:200].strip()
    parts: list[str] = []
    if isinstance(body, dict):
        message = body.get("message")
        if isinstance(message, dict) and isinstance(message.get("value"), str):
            parts.append(message["value"])
        for key in ("message", "errorMessage", "error", "error_description", "reason"):
            if isinstance(body.get(key), str):
                parts.append(body[key])
    return "; ".join(parts)[:200]


def error_for_response(response: httpx.Response, now: datetime | None = None) -> ConnectorError:
    """Map a failed ShareFile API, storage-zone or token-endpoint response."""
    status = response.status_code
    text = _error_text(response)
    message = f"ShareFile HTTP {status}" + (f" {text}" if text else "")
    if status == 401:
        return AuthExpiredError(message)
    if status == 429:
        retry_after = parse_retry_after(response.headers.get("Retry-After"), now)
        return RateLimitedError(message, retry_after=retry_after)
    if status == 404:
        return ItemNotFoundError(message)
    if status >= 500 and status != 507:
        return TransientConnectorError(message)
    return ConnectorError(message, code=_STATUS_CODES.get(status, f"HTTP_{status}"))


def role_for_flags(flags: Iterable[str]) -> str | None:
    """The ShareFile role for a set of ``Can*`` flags.

    An exact match wins; otherwise the highest role whose flags are all granted. Any
    granted flag implies ``CanView``. None when nothing is granted.
    """
    granted = frozenset(flags) & frozenset(FLAGS)
    if not granted:
        return None
    granted |= {"CanView"}
    for role, role_flags in ROLE_FLAGS.items():
        if role_flags == granted:
            return role
    best: str | None = None
    for role, role_flags in ROLE_FLAGS.items():
        if role_flags <= granted and (best is None or len(role_flags) >= len(ROLE_FLAGS[best])):
            best = role
    return best


def _parse_time(value: object) -> datetime | None:
    """ISO 8601 (ShareFile sends up to 7 fractional digits and a ``Z``)."""
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(_FRACTION_RE.sub(r"\1", value))
    except ValueError:
        return None
    if parsed.year <= 1:  # .NET DateTime.MinValue means "not set"
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _format_time(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _dict(value: object) -> Json:
    return value if isinstance(value, dict) else {}


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _md5(value: object) -> str | None:
    return value.lower() if isinstance(value, str) and _MD5_RE.fullmatch(value) else None


def _join(parent_path: str, name: str) -> str:
    return parent_path.rstrip("/") + "/" + name


def _numbered(name: str, n: int) -> str:
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        return f"{name} ({n})"
    return f"{stem} ({n}).{ext}"


def _kind(raw: Json) -> ItemKind | None:
    """``folder``, ``file``, or None for other item types (links, notes, symbolic links)."""
    odata_type = _str(raw.get("odata.type"))
    if odata_type is None:
        return "folder" if "FileCount" in raw else "file"
    if odata_type.endswith(".Folder"):
        return "folder"
    if odata_type.endswith(".File"):
        return "file"
    return None


def _origin(url: str) -> tuple[str, str, int | None]:
    parts = urlsplit(url)
    return parts.scheme, (parts.hostname or "").lower(), parts.port


class ShareFileConnector(Connector):
    """Citrix ShareFile through the ShareFile REST API v3."""

    kind: ClassVar[ConnectorKind] = "storage"
    capabilities: frozenset[Capability] = frozenset(
        {
            Capability.HASH,
            Capability.VERSIONS,
            Capability.TIMESTAMPS,  # file ClientCreatedDate/ClientModifiedDate on upload
            Capability.PERMISSIONS,
            Capability.RESUMABLE_UPLOAD,  # Method=Streamed chunked uploads
            Capability.DIRECTORY,
        }
    )

    def __init__(
        self,
        *,
        client_id: str,
        client_secret: str | None = None,
        subdomain: str | None = None,
        apicp: str = "sf-api.com",
        appcp: str = "sharefile.com",
        tokens: TokenSet | None = None,
        root_id: str = "home",
        owner: str | None = None,
        org_domains: Iterable[str] = (),
        chunk_size: int = DEFAULT_CHUNK,
        page_size: int = 500,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
        clock: Callable[[], datetime] = _utcnow,
    ) -> None:
        if not MIN_CHUNK <= chunk_size <= MAX_CHUNK:
            raise ValueError("chunk_size must be between 1 MiB and 256 MiB")
        if not 1 <= page_size <= 1000:
            raise ValueError("page_size must be between 1 and 1000")
        self.client_id = client_id
        self._client_secret = client_secret
        self.subdomain: str | None = None
        self.apicp = self._valid_plane(apicp, API_CONTROL_PLANES)
        self.appcp = self._valid_plane(appcp, APP_CONTROL_PLANES)
        if subdomain is not None:
            self.subdomain = self._valid_subdomain(subdomain)
        self.tokens = tokens
        self.root_id = self._valid_id(root_id)
        self.owner = owner
        self.org_domains = frozenset(d.lower() for d in org_domains)
        self._chunk = chunk_size
        self._page_size = page_size
        self._clock = clock
        self.tls_context = tls_context()
        self._http = httpx.AsyncClient(
            transport=transport,
            verify=self.tls_context,
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
        )
        self._groups: dict[str, str] | None = None  # casefolded name and id -> group id

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> ShareFileConnector:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    @staticmethod
    def _valid_subdomain(subdomain: str) -> str:
        subdomain = subdomain.strip().lower()
        if not _SUBDOMAIN_RE.fullmatch(subdomain):
            raise ConnectorError("invalid ShareFile subdomain", code="INVALID_REQUEST")
        return subdomain

    @staticmethod
    def _valid_plane(plane: str, allowed: frozenset[str]) -> str:
        plane = plane.strip().lower()
        if plane not in allowed:
            raise ConnectorError(
                f"unknown ShareFile control plane {plane!r}", code="INVALID_REQUEST"
            )
        return plane

    @staticmethod
    def _valid_id(item_id: str) -> str:
        if item_id.lower() in SPECIAL_ROOTS:
            return item_id.lower()
        if not _ID_RE.fullmatch(item_id):
            raise ConnectorError(f"invalid ShareFile item id {item_id!r}", code="INVALID_REQUEST")
        return item_id

    @property
    def api_base(self) -> str:
        """``https://{subdomain}.{apicp}/sf/v3``."""
        if self.subdomain is None:
            raise AuthExpiredError("not authorized: no ShareFile subdomain")
        return f"https://{self.subdomain}.{self.apicp}/sf/v3"

    # ----- OAuth ------------------------------------------------------------------------

    def authorization_url(self, redirect_uri: str, state: str) -> str:
        """URL that starts the authorization-code flow.

        ShareFile redirects back with ``code``, ``state``, ``subdomain``, ``apicp`` and
        ``appcp``; pass the last three to :meth:`authorize` in ``AuthContext.params``.
        """
        params = {
            "response_type": "code",
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "state": state,
        }
        host = f"{self.subdomain or 'secure'}.{self.appcp}"
        return f"https://{host}/oauth/authorize?{urlencode(params)}"

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        """Exchange the authorization code at the account's token endpoint."""
        if not ctx.authorization_code:
            raise ConnectorError("no authorization code", code="INVALID_REQUEST")
        params = ctx.params
        if params.get("subdomain"):
            self.subdomain = self._valid_subdomain(params["subdomain"])
        if params.get("apicp"):
            self.apicp = self._valid_plane(params["apicp"], API_CONTROL_PLANES)
        if params.get("appcp"):
            self.appcp = self._valid_plane(params["appcp"], APP_CONTROL_PLANES)
        form = {"grant_type": "authorization_code", "code": ctx.authorization_code}
        if ctx.redirect_uri:
            form["redirect_uri"] = ctx.redirect_uri
        self.tokens = await self._token_request(form, refreshing=False)
        return self.tokens

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        if not tokens.refresh_token:
            raise AuthRefreshError("no refresh token")
        form = {"grant_type": "refresh_token", "refresh_token": tokens.refresh_token}
        new = await self._token_request(form, refreshing=True)
        if new.refresh_token is None:
            new = TokenSet(new.access_token, tokens.refresh_token, new.expires_at, new.scopes)
        self.tokens = new
        return new

    async def _token_request(self, form: dict[str, str], *, refreshing: bool) -> TokenSet:
        if self.subdomain is None:
            failure = "no ShareFile subdomain for the token endpoint"
            if refreshing:
                raise AuthRefreshError(failure)
            raise ConnectorError(failure, code="INVALID_REQUEST")
        form = {**form, "client_id": self.client_id}
        if self._client_secret:
            form["client_secret"] = self._client_secret
        url = f"https://{self.subdomain}.{self.appcp}/oauth/token"
        try:
            response = await self._http.post(url, data=form)
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"token endpoint: {type(exc).__name__}") from None
        if response.is_error:
            error = error_for_response(response, self._clock())
            if not error.retryable and response.status_code in (400, 401, 403):
                reason = _error_text(response) or f"HTTP {response.status_code}"
                if refreshing:
                    raise AuthRefreshError(f"token refresh rejected: {reason}")
                raise ConnectorError(f"authorization rejected: {reason}", code="AUTH_FAILED")
            raise error
        try:
            body = _dict(response.json())
        except ValueError:
            raise ConnectorError("invalid token response", code="AUTH_FAILED") from None
        access = _str(body.get("access_token"))
        if access is None:
            raise ConnectorError("token response has no access_token", code="AUTH_FAILED")
        try:
            if _str(body.get("subdomain")):
                self.subdomain = self._valid_subdomain(body["subdomain"])
            if _str(body.get("apicp")):
                self.apicp = self._valid_plane(body["apicp"], API_CONTROL_PLANES)
            if _str(body.get("appcp")):
                self.appcp = self._valid_plane(body["appcp"], APP_CONTROL_PLANES)
        except ConnectorError as exc:
            raise ConnectorError(f"token response: {exc}", code="AUTH_FAILED") from None
        expires_in = body.get("expires_in")
        expires_at = None
        if isinstance(expires_in, int | str) and str(expires_in).isdigit():
            expires_at = self._clock() + timedelta(seconds=int(expires_in))
        return TokenSet(access, _str(body.get("refresh_token")), expires_at, ())

    # ----- enumerate and read ---------------------------------------------------------

    def limits(self) -> ProviderLimits:
        if self._chunk == DEFAULT_CHUNK:
            return SHAREFILE_LIMITS
        return dataclasses.replace(SHAREFILE_LIMITS, simple_upload_limit=self._chunk)

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        seen: set[str] = set()
        # (folder id, folder path, parent_id to give its children)
        queue: deque[tuple[str, str, str | None]] = deque()
        for root in scope.root_ids or (self.root_id,):
            root_id = self._valid_id(root)
            if root_id in SPECIAL_ROOTS:
                queue.append((root_id, "/", None))
                continue
            raw = await self._get_json(self._item_url(root_id))
            if _kind(raw) is None:
                continue
            meta = self._to_meta(raw, None, "/")
            if meta.source_id in seen:
                continue
            seen.add(meta.source_id)
            if self._in_scope(meta, scope):
                yield meta
            if meta.type is ItemType.FOLDER:
                queue.append((meta.source_id, meta.path, meta.source_id))
        while queue:
            folder_id, folder_path, child_parent = queue.popleft()
            async for raw in self._children(folder_id):
                if _kind(raw) is None:
                    continue
                meta = self._to_meta(raw, child_parent, folder_path)
                if meta.source_id in seen:  # favorites and top repeat folders seen elsewhere
                    continue
                seen.add(meta.source_id)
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

    async def _children(self, folder_id: str) -> AsyncIterator[Json]:
        """Every child of a folder, paged with ``$top``/``$skip``."""
        url = f"{self._item_url(folder_id)}/Children"
        skip = 0
        while True:
            params = {"$top": str(self._page_size), "$skip": str(skip), "$select": CHILD_SELECT}
            page = await self._get_json(url, params=params)
            values = page.get("value")
            entries = [_dict(v) for v in values] if isinstance(values, list) else []
            for raw in entries:
                yield raw
            skip += len(entries)
            if len(entries) < self._page_size:
                return

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        async for chunk in self._download(self._valid_id(item.source_id), chunk_size):
            yield chunk

    # ----- write ------------------------------------------------------------------------

    async def write(
        self,
        parent: DestRef,
        meta: ItemMeta,
        data: AsyncIterator[bytes],
        opts: WriteOptions,
    ) -> WriteResult:
        if opts.resumable:
            self.require(Capability.RESUMABLE_UPLOAD)
        parent_id = self._valid_id(parent.dest_id)
        self._check_name(parent.path or "/", meta.name)
        listing = await self._listing(parent_id)
        existing = listing.get(meta.name.casefold())
        if meta.type.is_container:
            async for chunk in data:
                if chunk:
                    raise ConnectorError("containers have no Content", code="INVALID_REQUEST")
            return await self._write_folder(parent, parent_id, meta.name, listing, opts)
        if existing is not None and opts.conflict != "keep_both":
            if _kind(existing) != "file":
                raise ConnectorError(f"{meta.name!r} exists and is not a file", code="CONFLICT")
            if opts.conflict == "skip":
                return self._result(parent, existing, "skipped")
        name = meta.name
        if existing is not None and opts.conflict == "keep_both":
            name = self._free_name(listing, meta.name)
        overwrite = existing is not None and opts.conflict == "overwrite"
        prior = None
        if overwrite and existing is not None and self.supports(Capability.VERSIONS):
            prior = _str(existing.get("Id"))
        keep_times = opts.preserve_timestamps and self.supports(Capability.TIMESTAMPS)
        item_id, size, digest = await self._upload(
            parent_id,
            name,
            data,
            overwrite=overwrite,
            resumable=opts.resumable,
            size_hint=meta.size,
            created=meta.created_at if keep_times else None,
            modified=meta.modified_at if keep_times else None,
        )
        action: WriteAction = "overwritten" if overwrite else "created"
        return WriteResult(
            ref=DestRef(item_id, _join(parent.path or "/", name)),
            action=action,
            size=size,
            hash=digest,
            hash_algorithm=HASH_ALGORITHM,
            prior_version_id=prior,
        )

    async def _write_folder(
        self,
        parent: DestRef,
        parent_id: str,
        name: str,
        listing: Mapping[str, Json],
        opts: WriteOptions,
    ) -> WriteResult:
        keep_both = opts.conflict == "keep_both"
        existing = listing.get(name.casefold())
        if existing is not None and not keep_both:
            if _kind(existing) != "folder":
                raise ConnectorError(f"{name!r} exists and is not a folder", code="CONFLICT")
            return self._result(parent, existing, "skipped")  # folders merge
        if existing is not None:
            name = self._free_name(listing, name)
        url = f"{self._item_url(parent_id)}/Folder"
        params = {"overwrite": "false", "passthrough": "false"}
        try:
            raw = await self._json("POST", url, params=params, json={"Name": name})
        except ConnectorError as exc:
            if exc.code != "CONFLICT" or keep_both:
                raise
            current = (await self._listing(parent_id)).get(name.casefold())
            if current is None or _kind(current) != "folder":  # not created concurrently
                raise
            return self._result(parent, current, "skipped")
        if not _str(raw.get("Id")):
            raise ConnectorError("folder create returned no Id", code="INVALID_RESPONSE")
        return self._result(parent, {**raw, "FileCount": 0, "Name": name}, "created")

    async def _upload(
        self,
        parent_id: str,
        name: str,
        data: AsyncIterator[bytes],
        *,
        overwrite: bool,
        resumable: bool = False,
        size_hint: int = 0,
        created: datetime | None = None,
        modified: datetime | None = None,
    ) -> tuple[str, int, str]:
        """Upload ``data`` as ``name`` into ``parent_id``; return (item id, bytes, MD5 hex)."""
        head, exhausted = await self._read_head(data, self._chunk)
        standard = exhausted and not (resumable and head)
        spec_body: Json = {
            "Method": "Standard" if standard else "Streamed",
            "Raw": True,
            "FileName": name,
            "Overwrite": overwrite,
            "Unzip": False,
            "Notify": False,
            "Tool": "open-cloud-migration",
        }
        if standard:
            spec_body["FileLength"] = len(head)
        elif size_hint > 0:
            spec_body["FileLength"] = size_hint
        if created is not None:
            spec_body["ClientCreatedDate"] = _format_time(created)
        if modified is not None:
            spec_body["ClientModifiedDate"] = _format_time(modified)
        spec = await self._json("POST", f"{self._item_url(parent_id)}/Upload2", json=spec_body)
        chunk_uri = _str(spec.get("ChunkUri"))
        if chunk_uri is None or urlsplit(chunk_uri).scheme != "https":
            raise ConnectorError(
                "upload specification has no https ChunkUri", code="INVALID_RESPONSE"
            )
        if standard:
            digest = hashlib.md5(head, usedforsecurity=False).hexdigest()
            response = await self._send(
                "POST", chunk_uri, params={"fmt": "json"}, content=head, upload=True
            )
            reply, size = self._upload_reply(response), len(head)
        else:
            reply, size, digest = await self._streamed(chunk_uri, head, data)
        reported = _str(reply.get("md5"))
        if reported is not None and reported.lower() != digest:
            raise ConnectorError("ShareFile MD5 differs from sent bytes", code="CHECKSUM_MISMATCH")
        item_id = _str(reply.get("id"))
        if item_id is None:
            found = (await self._listing(parent_id)).get(name.casefold())
            item_id = _str((found or {}).get("Id"))
            if item_id is None:
                raise ConnectorError("upload returned no item id", code="INVALID_RESPONSE")
        return item_id, size, digest

    async def _streamed(
        self, chunk_uri: str, head: bytes, data: AsyncIterator[bytes]
    ) -> tuple[Json, int, str]:
        buf = bytearray(head)
        exhausted = False
        whole = hashlib.md5(usedforsecurity=False)
        index = 0
        sent = 0
        while True:
            # Keep at least one byte beyond a full chunk, so a chunk is sent as non-final
            # only when more data follows.
            while len(buf) <= self._chunk and not exhausted:
                try:
                    buf += await anext(data)
                except StopAsyncIteration:
                    exhausted = True
            last = len(buf) <= self._chunk
            piece = bytes(buf) if last else bytes(buf[: self._chunk])
            del buf[: len(piece)]
            whole.update(piece)
            params = {
                "index": str(index),
                "byteOffset": str(sent),
                "hash": hashlib.md5(piece, usedforsecurity=False).hexdigest(),
            }
            if last:
                params |= {"finish": "true", "filehash": whole.hexdigest(), "fmt": "json"}
            response = await self._send(
                "POST", chunk_uri, params=params, content=piece, upload=True
            )
            reply = self._upload_reply(response)
            sent += len(piece)
            index += 1
            if last:
                return reply, sent, whole.hexdigest()

    @staticmethod
    def _upload_reply(response: httpx.Response) -> Json:
        """The uploaded file from a storage-zone reply; raise if the reply reports an error."""
        text = response.text.strip()
        if not text:
            return {}
        try:
            body = response.json()
        except ValueError:
            if text.upper().startswith("ERROR"):
                raise ConnectorError(
                    f"ShareFile upload failed: {text[:200]}", code="UPLOAD_FAILED"
                ) from None
            return {}  # plain "OK"
        body = _dict(body)
        if body.get("error") is True:
            reason = _str(body.get("errorMessage")) or "unknown error"
            raise ConnectorError(f"ShareFile upload failed: {reason[:200]}", code="UPLOAD_FAILED")
        values = body.get("value")
        if isinstance(values, list) and values:
            return _dict(values[0])
        return {}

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

    @staticmethod
    def _free_name(listing: Mapping[str, Json], name: str) -> str:
        for n in range(1, _MAX_KEEP_BOTH + 1):
            candidate = _numbered(name, n)
            if candidate.casefold() not in listing:
                return candidate
        raise ConnectorError(f"no free name for {name!r}", code="CONFLICT")

    def _check_name(self, parent_path: str, name: str) -> None:
        lim = SHAREFILE_LIMITS
        if (
            not name
            or name in (".", "..")
            or any(ch in lim.invalid_chars for ch in name)
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in name)
            or (lim.max_name_length is not None and len(name) > lim.max_name_length)
        ):
            raise ConnectorError(f"invalid name {name!r}", code="INVALID_NAME")
        path = _join(parent_path, name)
        if len(path) > lim.max_path_length:
            raise ConnectorError(f"path too long: {len(path)}", code="PATH_TOO_LONG")

    def _result(self, parent: DestRef, raw: Json, action: WriteAction) -> WriteResult:
        item_id = _str(raw.get("Id"))
        if item_id is None:
            raise ConnectorError("item has no Id", code="INVALID_RESPONSE")
        name = _str(raw.get("FileName")) or _str(raw.get("Name")) or item_id
        folder = _kind(raw) == "folder"
        return WriteResult(
            ref=DestRef(item_id, _join(parent.path or "/", name)),
            action=action,
            size=0 if folder else _int(raw.get("FileSizeBytes")),
            hash=None if folder else _md5(raw.get("Hash")),
            hash_algorithm=None if folder or not _md5(raw.get("Hash")) else HASH_ALGORITHM,
        )

    async def _listing(self, folder_id: str) -> dict[str, Json]:
        """Children of a folder by casefolded name."""
        listing: dict[str, Json] = {}
        async for raw in self._children(folder_id):
            name = _str(raw.get("FileName")) or _str(raw.get("Name"))
            if name is not None:
                listing.setdefault(name.casefold(), raw)
        return listing

    # ----- permissions ----------------------------------------------------------------

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        """Folder access controls. Files take theirs from the folder, so they have none."""
        self.require(Capability.PERMISSIONS)
        if item.type is not ItemType.FOLDER:
            return []
        perms: list[Permission] = []
        for raw in await self._access_controls(self._valid_id(item.source_id)):
            principal = _dict(raw.get("Principal"))
            if raw.get("IsOwner") is True:
                role: str | None = OWNER_ROLE
            else:
                role = role_for_flags(f for f in FLAGS if raw.get(f) is True)
            if role is None:
                continue
            if self._is_group(principal):
                name = _str(principal.get("Name")) or _str(principal.get("Id"))
                if name is not None:
                    perms.append(Permission(name, role, "group"))
                continue
            email = _str(principal.get("Email")) or _str(principal.get("Id"))
            if email is not None:
                perms.append(Permission(email, role, "user", external=self._is_external(email)))
        return perms

    def _is_external(self, email: str) -> bool:
        if not self.org_domains or "@" not in email:
            return False
        return email.rsplit("@", 1)[1].lower() not in self.org_domains

    @staticmethod
    def _is_group(principal: Json) -> bool:
        return "group" in (_str(principal.get("odata.type")) or "").lower()

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        """Grant folder access with one ``AccessControls/BulkSet`` call.

        Roles are viewer, downloader, uploader, contributor, editor and manager; ``owner``
        is downgraded to manager. Users are addressed by email, groups by id or name.
        ``anyone`` and ``domain`` principals, and files, fail. ``NotifyUser`` carries
        ``notify``. Each entry is checked by reading the access controls back.
        """
        self.require(Capability.PERMISSIONS)
        item_id = self._valid_id(ref.dest_id)
        raw = await self._get_json(self._item_url(item_id))
        if _kind(raw) != "folder":
            return [PermissionResult(p.principal, p.role, "failed") for p in perms]
        folder_id = _str(raw.get("Id")) or item_id
        results: list[PermissionResult | None] = [None] * len(perms)
        # (index, BulkSet entry, (kind, key) to find it again, role, downgraded)
        pending: list[tuple[int, Json, tuple[str, str], str, bool]] = []
        for index, perm in enumerate(perms):
            role = perm.role.casefold()
            downgraded = role == OWNER_ROLE
            if downgraded:
                role = "manager"
            flags = ROLE_FLAGS.get(role)
            principal: Json | None = None
            key: tuple[str, str] | None = None
            if flags is not None and perm.principal_type == "user" and "@" in perm.principal:
                principal = {"Email": perm.principal}
                key = ("user", perm.principal.casefold())
            elif flags is not None and perm.principal_type == "group":
                group_id = await self._group_id(perm.principal)
                if group_id is not None:
                    principal, key = {"Id": group_id}, ("group", group_id)
            if flags is None or principal is None or key is None:
                results[index] = PermissionResult(perm.principal, perm.role, "failed")
                continue
            control = {"Principal": principal, **{f: f in flags for f in FLAGS}}
            entry = {"AccessControl": control, "NotifyUser": notify, "Recursive": False}
            pending.append((index, entry, key, role, downgraded))
        granted: dict[tuple[str, str], str] = {}
        if pending:
            url = f"{self._item_url(folder_id)}/AccessControls/BulkSet"
            try:
                await self._bulk_set(url, [p[1] for p in pending], notify)
            except ConnectorError as exc:
                if exc.retryable or isinstance(exc, AuthExpiredError | ItemNotFoundError):
                    raise
                for item in pending:  # find which entries ShareFile rejects
                    try:
                        await self._bulk_set(url, [item[1]], notify)
                    except ConnectorError as one:
                        if one.retryable or isinstance(one, AuthExpiredError | ItemNotFoundError):
                            raise
            granted = self._principal_ids(await self._access_controls(folder_id))
        for index, _entry, key, role, downgraded in pending:
            perm = perms[index]
            principal_id = granted.get(key)
            if principal_id is None:
                results[index] = PermissionResult(perm.principal, perm.role, "failed")
                continue
            outcome: PermissionOutcome = "downgraded" if downgraded else "applied"
            results[index] = PermissionResult(perm.principal, role, outcome, principal_id, notify)
        return [r for r in results if r is not None]

    async def _bulk_set(self, url: str, entries: list[Json], notify: bool) -> None:
        body = {"NotifyUser": notify, "NotifyMessage": "", "AccessControlParams": entries}
        await self._send("POST", url, json=body)

    async def _access_controls(self, folder_id: str) -> list[Json]:
        url = f"{self._item_url(folder_id)}/AccessControls"
        page = await self._get_json(url, params={"$expand": "Principal"})
        values = page.get("value")
        return [_dict(v) for v in values] if isinstance(values, list) else []

    def _principal_ids(self, controls: list[Json]) -> dict[tuple[str, str], str]:
        """(kind, email or group id) -> principal id for each access control."""
        found: dict[tuple[str, str], str] = {}
        for raw in controls:
            principal = _dict(raw.get("Principal"))
            principal_id = _str(principal.get("Id"))
            if principal_id is None:
                continue
            if self._is_group(principal):
                found[("group", principal_id)] = principal_id
            elif email := _str(principal.get("Email")):
                found[("user", email.casefold())] = principal_id
        return found

    async def _group_id(self, principal: str) -> str | None:
        if self._groups is None:
            groups: dict[str, str] = {}
            page = await self._get_json(f"{self.api_base}/Groups", params={"$select": "Id,Name"})
            values = page.get("value")
            for raw in values if isinstance(values, list) else []:
                group_id = _str(_dict(raw).get("Id"))
                if group_id is None:
                    continue
                groups[group_id.casefold()] = group_id
                if name := _str(_dict(raw).get("Name")):
                    groups.setdefault(name.casefold(), group_id)
            self._groups = groups
        return self._groups.get(principal.casefold())

    # ----- directory (Req 5.1) ----------------------------------------------------------

    async def list_users(self) -> AsyncIterator[DirectoryEntry]:
        """Employee users of the account (``GET Accounts/Employees``; needs an admin).

        Client (external) users are not listed. ``IsDisabled`` users are inactive.
        """
        self.require(Capability.DIRECTORY)
        url = f"{self.api_base}/Accounts/Employees"
        async for raw in self._odata_pages(url, None):  # full Contact: IsDisabled varies
            principal_id = text_or_none(raw.get("Id"))
            if principal_id is None:
                continue
            full = " ".join(
                part for part in (_str(raw.get("FirstName")), _str(raw.get("LastName"))) if part
            )
            yield DirectoryEntry(
                principal_id=principal_id,
                kind="user",
                email=text_or_none(raw.get("Email")),
                display_name=text_or_none(raw.get("FullName")) or text_or_none(full),
                active=raw.get("IsDisabled") is not True,
            )

    async def list_groups(self) -> AsyncIterator[DirectoryEntry]:
        """Distribution groups of the account (``GET Groups``). Groups have no email."""
        self.require(Capability.DIRECTORY)
        async for raw in self._odata_pages(f"{self.api_base}/Groups", "Id,Name"):
            principal_id = text_or_none(raw.get("Id"))
            if principal_id is None:
                continue
            yield DirectoryEntry(
                principal_id=principal_id, kind="group", display_name=text_or_none(raw.get("Name"))
            )

    async def _odata_pages(self, url: str, select: str | None) -> AsyncIterator[Json]:
        """Entries of an OData collection, paged with ``$top``/``$skip``."""
        skip = 0
        while True:
            params = {"$top": str(self._page_size), "$skip": str(skip)}
            if select is not None:
                params["$select"] = select
            page = await self._get_json(url, params=params)
            values = page.get("value")
            entries = [_dict(v) for v in values] if isinstance(values, list) else []
            for raw in entries:
                yield raw
            skip += len(entries)
            if len(entries) < self._page_size:
                return

    # ----- delete and versions --------------------------------------------------------

    async def delete(self, ref: DestRef) -> None:
        """Delete a file (every version) or a folder into the ShareFile recycle bin."""
        item_id = self._valid_id(ref.dest_id)
        if item_id in SPECIAL_ROOTS:
            raise ConnectorError(f"refusing to delete {item_id}", code="INVALID_REQUEST")
        params = {"singleversion": "false", "forceSync": "false"}
        await self._send("DELETE", self._item_url(item_id), params=params)

    async def list_versions(self, item: ItemMeta) -> list[VersionMeta]:
        """Prior versions, oldest first, without the current one."""
        self.require(Capability.VERSIONS)
        url = f"{self._item_url(self._valid_id(item.source_id))}/Versions"
        page = await self._get_json(url)
        values = page.get("value")
        floor = datetime.min.replace(tzinfo=UTC)
        prior = [
            raw
            for raw in (_dict(v) for v in (values if isinstance(values, list) else []))
            if _str(raw.get("Id")) and raw.get("Id") != item.source_id
        ]
        prior.sort(key=lambda raw: _parse_time(raw.get("CreationDate")) or floor)
        result = []
        for raw in prior:
            digest = _md5(raw.get("Hash"))
            result.append(
                VersionMeta(
                    version_id=str(raw["Id"]),
                    size=_int(raw.get("FileSizeBytes")),
                    hash=digest,
                    hash_algorithm=HASH_ALGORITHM if digest else None,
                    modified_at=_parse_time(raw.get("ClientModifiedDate"))
                    or _parse_time(raw.get("CreationDate")),
                )
            )
        return result

    async def read_version(
        self, item: ItemMeta, version_id: str, chunk_size: int
    ) -> AsyncIterator[bytes]:
        self.require(Capability.VERSIONS)
        async for chunk in self._download(self._valid_id(version_id), chunk_size):
            yield chunk

    async def restore_version(self, ref: DestRef, version_id: str) -> None:
        """Re-upload ``version_id`` over the current file (ShareFile has no restore call)."""
        self.require(Capability.VERSIONS)
        version_id = self._valid_id(version_id)
        raw = await self._get_json(
            self._item_url(self._valid_id(ref.dest_id)), params={"$expand": "Parent"}
        )
        parent_id = _str(_dict(raw.get("Parent")).get("Id"))
        name = _str(raw.get("FileName")) or _str(raw.get("Name"))
        if parent_id is None or name is None:
            raise ConnectorError("file metadata has no Parent or name", code="INVALID_RESPONSE")
        data = self._download(version_id, MIB)
        try:
            await self._upload(self._valid_id(parent_id), name, data, overwrite=True)
        finally:
            await data.aclose()

    # ----- metadata -------------------------------------------------------------------

    def _to_meta(self, raw: Json, parent_id: str | None, parent_path: str) -> ItemMeta:
        item_id = _str(raw.get("Id"))
        if item_id is None:
            raise ConnectorError("item has no Id", code="INVALID_RESPONSE")
        name = _str(raw.get("FileName")) or _str(raw.get("Name")) or item_id
        path = _join(parent_path, name)
        if _kind(raw) == "folder":
            return ItemMeta(
                source_id=item_id,
                name=name,
                path=path,
                type=ItemType.FOLDER,
                parent_id=parent_id,
                created_at=_parse_time(raw.get("CreationDate")),
                modified_at=_parse_time(raw.get("ProgenyEditDate")),
                owner=self.owner,
            )
        digest = _md5(raw.get("Hash"))
        extra = {"stream_id": stream} if (stream := _str(raw.get("StreamID"))) else {}
        return ItemMeta(
            source_id=item_id,
            name=name,
            path=path,
            type=ItemType.FILE,
            parent_id=parent_id,
            size=_int(raw.get("FileSizeBytes")),
            hash=digest,
            hash_algorithm=HASH_ALGORITHM if digest else None,
            created_at=_parse_time(raw.get("ClientCreatedDate"))
            or _parse_time(raw.get("CreationDate")),
            modified_at=_parse_time(raw.get("ClientModifiedDate"))
            or _parse_time(raw.get("CreationDate")),
            owner=self.owner,
            extra=extra,
        )

    # ----- HTTP ---------------------------------------------------------------------------

    def _item_url(self, item_id: str) -> str:
        return f"{self.api_base}/Items({item_id})"

    def _auth_headers(self) -> dict[str, str]:
        if self.tokens is None or not self.tokens.access_token:
            raise AuthExpiredError("not authorized")
        return {"Authorization": f"Bearer {self.tokens.access_token}"}

    def _is_api_host(self, url: str) -> bool:
        return _origin(url) == _origin(self.api_base)

    async def _send(
        self,
        method: str,
        url: str,
        *,
        upload: bool = False,
        stream: bool = False,
        params: Mapping[str, str] | None = None,
        json: Json | None = None,
        content: bytes | None = None,
    ) -> httpx.Response:
        """Send one request; return the response or raise the mapped error.

        Redirects are not followed. The bearer token goes to the API host only. With
        ``stream=True`` the caller must close the response.
        """
        headers: dict[str, str] = {}
        if upload:
            headers["Content-Type"] = "application/octet-stream"
        if self._is_api_host(url):
            headers |= self._auth_headers()
        # Merge, so the query a ChunkUri already carries (its uploadid) is kept.
        full_url = httpx.URL(url).copy_merge_params(params) if params else httpx.URL(url)
        request = self._http.build_request(
            method, full_url, json=json, content=content, headers=headers
        )
        try:
            response = await self._http.send(request, stream=True)
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"network error: {type(exc).__name__}") from None
        try:
            if response.is_error:
                await response.aread()
                raise error_for_response(response, self._clock())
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
            raise ConnectorError("invalid JSON from ShareFile", code="INVALID_RESPONSE") from None

    async def _get_json(self, url: str, *, params: Mapping[str, str] | None = None) -> Json:
        return await self._json("GET", url, params=params)

    async def _download(self, item_id: str, chunk_size: int) -> AsyncGenerator[bytes, None]:
        """Stream ``Items({id})/Download``, following the redirect to the storage zone."""
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        url = f"{self._item_url(item_id)}/Download"
        params: Mapping[str, str] | None = {"redirect": "true"}
        for _ in range(_MAX_REDIRECTS + 1):
            response = await self._send("GET", url, stream=True, params=params)
            try:
                if response.status_code in _REDIRECTS:
                    location = response.headers.get("Location")
                    if not location:
                        raise ConnectorError("redirect without Location", code="INVALID_RESPONSE")
                    target = str(response.url.join(location))
                    if urlsplit(target).scheme != "https":
                        raise ConnectorError("refusing non-https redirect", code="INVALID_RESPONSE")
                    url, params = target, None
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
