"""Egnyte Storage_Connector over the Egnyte Public API (Req 3.1).

Every call goes to the per-domain base URL ``https://{domain}.egnyte.com/pubapi``:

* ``v1/fs`` lists folders (``list_content`` with ``offset``/``count`` paging), reads file
  metadata and versions, creates folders, and deletes;
* ``v1/fs-content`` downloads and uploads; ``v1/fs-content-chunked`` uploads large files in
  chunks (``X-Egnyte-Upload-Id``, ``X-Egnyte-Chunk-Num``, ``X-Egnyte-Last-Chunk``,
  ``X-Egnyte-Chunk-Sha512-Checksum``);
* ``v2/perms`` reads and sets folder permissions (Viewer Only, Viewer, Editor, Full, Owner);
* ``v1/events`` is the change feed, with the event id as the cursor;
* ``v2/users`` (SCIM) translates usernames to email addresses and back.

Authentication is OAuth 2.0 at ``https://{domain}.egnyte.com/puboauth/token``: the
authorization code flow (public apps), the resource-owner password flow (internal apps),
and the refresh-token flow. Access tokens last 30 days.

Identifiers: a folder's ``source_id`` is its ``folder_id``; a file's is its ``group_id``
(stable across versions). A version is identified by its ``entry_id``. ``ItemMeta.path`` and
``DestRef.path`` are relative to ``root_path`` (default ``/Shared``); the full Egnyte path is
kept in ``ItemMeta.extra["egnyte_path"]``. The destination id ``"root"`` means ``root_path``.

Error mapping: 401 -> :class:`AuthExpiredError`; 429, 403 marked as a QPS or daily-quota
overage ("Developer Over Qps", "Developer Over Rate", ``X-Mashery-Error-Code``, or a
``Retry-After`` header), and 409 with ``Retry-After`` (token endpoint throttle) ->
:class:`RateLimitedError`; other 5xx and network errors -> :class:`TransientConnectorError`;
404 -> :class:`ItemNotFoundError`; other statuses -> :class:`ConnectorError` with a stable
code. All connections require TLS 1.2 or later.

API behaviors this module assumes (not fully specified by Egnyte's documentation):

* ``count`` pages over folders and files together; paging stops at ``total_count`` or at a
  short page. ``count`` is at most 1000.
* A simple upload takes the raw bytes as the body (as Egnyte's python-egnyte SDK sends it)
  and returns ``group_id``/``entry_id``/``checksum`` in JSON or ``X-Sha512-Checksum`` as a
  header; missing ids are read back with a metadata call.
* Uploading to an existing path adds a new version (Egnyte has no rename-on-conflict), so
  ``keep_both`` picks a free ``name (n).ext`` itself and ``skip`` checks before uploading.
* A chunked upload's final checksum may be Egnyte's composite form
  ``{version}-{chunks}-{chunk_size}-{sha512 of the chunk checksums}``; it is checked against
  the composite computed locally. A file uploaded in chunks may report that composite as its
  ``checksum``; such hashes are labelled ``egnyte-chunked-sha512`` so they are never compared
  with plain SHA-512 values. Abandoned chunked uploads expire on Egnyte's side after 24 h.
* Timestamps: only the file modified time can be set (``Last-Modified`` on upload); created
  times and folder times are read-only.
* ``v2/perms`` maps are treated as inherited when ``inheritsPermissions`` is true. Egnyte's
  folder permissions never send notifications.
* Version restore has no API: :meth:`EgnyteConnector.restore_version` re-uploads the old
  version as the newest one.
* Folder delete events carry no folder id; they are reported only for folders this instance
  has seen (from enumeration or earlier events).
"""

from __future__ import annotations

import hashlib
import re
import ssl
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime, parsedate_to_datetime
from typing import Any, ClassVar, Final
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

DEFAULT_SCOPES: Final = ("Egnyte.filesystem", "Egnyte.permission", "Egnyte.user")
HASH_ALGORITHM: Final = "sha512"
CHUNKED_HASH_ALGORITHM: Final = "egnyte-chunked-sha512"

KIB: Final = 1024
MIB: Final = 1024 * KIB
GIB: Final = 1024 * MIB
MIN_CHUNK: Final = 10 * MIB
"""Every chunk but the last must be at least 10 MiB."""
MAX_CHUNK: Final = GIB
DEFAULT_CHUNK: Final = 16 * MIB
SIMPLE_UPLOAD_LIMIT: Final = 100 * MIB
"""Egnyte recommends the chunked flow above 100 MB."""

EGNYTE_LIMITS: Final = ProviderLimits(
    max_path_length=5000,
    max_name_length=245,
    invalid_chars=frozenset('\\/":<>|*?'),
    reserved_names=frozenset(
        {".ds_store", ".metadata_never_index", ".thumbs.db", "desktop.ini", "powerpoint temp"}
        | {".data", ".tmp"}  # reserved folder names
    ),
    max_file_size=100 * GIB,  # Egnyte's default per-file cap; plans can lower it
    simple_upload_limit=SIMPLE_UPLOAD_LIMIT,
)

PERMISSION_LEVELS: Final = ("Viewer Only", "Viewer", "Editor", "Full", "Owner")
_LEVELS_BY_KEY: Final = {level.casefold(): level for level in PERMISSION_LEVELS}
_TEMP_SUFFIXES: Final = (".tmp", "~", "._attribs_", "._rights_", "._egn_", "_egnmeta")
_TEMP_PREFIXES: Final = ("._", ".~", "~$", "_egn_.")
_PROTECTED: Final = frozenset({"/", "/shared", "/private"})
_DOMAIN_RE: Final = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_SHA512_RE: Final = re.compile(r"^[0-9a-fA-F]{128}$")
_COMPOSITE_RE: Final = re.compile(r"^\d+-\d+-\d+-[0-9a-fA-F]{128}$")
_COMPOSITE_VERSION: Final = 2
_MAX_KEEP_BOTH: Final = 1000
_EVENT_PAGE: Final = 100
_STATUS_CODES: Final = {
    400: "INVALID_REQUEST",
    403: "FORBIDDEN",
    409: "CONFLICT",
    413: "FILE_TOO_LARGE",
    423: "LOCKED",
    507: "QUOTA_EXCEEDED",
}

type Json = dict[str, Any]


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
    """Short provider error text from JSON (``errorMessage``, ``message``, ``Errors``) or HTML."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:200].strip()
    parts: list[str] = []
    if isinstance(body, dict):
        for key in ("errorMessage", "message", "error", "error_description"):
            if isinstance(body.get(key), str):
                parts.append(body[key])
        errors = body.get("Errors") or body.get("errors")
        for err in errors if isinstance(errors, list) else []:
            if isinstance(err, dict) and isinstance(err.get("description"), str):
                parts.append(err["description"])
    return "; ".join(parts)[:200]


def _seconds_to_utc_midnight(now: datetime) -> float:
    tomorrow = (now.astimezone(UTC) + timedelta(days=1)).replace(
        hour=0, minute=0, second=0, microsecond=0
    )
    return (tomorrow - now).total_seconds()


def error_for_response(response: httpx.Response, now: datetime | None = None) -> ConnectorError:
    """Map a failed Egnyte API or token-endpoint response to a :class:`ConnectorError`."""
    status = response.status_code
    now = now or _utcnow()
    text = _error_text(response)
    message = f"Egnyte HTTP {status}" + (f" {text}" if text else "")
    retry_after = parse_retry_after(response.headers.get("Retry-After"), now)
    marker = f"{response.headers.get('X-Mashery-Error-Code', '')} {text}".lower()
    over_qps = "over qps" in marker or "over_qps" in marker
    over_quota = "over rate" in marker or "over_rate" in marker
    if status == 401:
        return AuthExpiredError(message)
    if (
        status == 429
        or (status == 403 and (over_qps or over_quota or retry_after is not None))
        or (status == 409 and retry_after is not None)
    ):
        if retry_after is None and over_quota:  # the daily quota resets at 00:00 UTC
            retry_after = _seconds_to_utc_midnight(now)
        elif retry_after is None and over_qps:
            retry_after = 1.0
        return RateLimitedError(message, retry_after=retry_after)
    if status == 404:
        return ItemNotFoundError(message)
    if status >= 500 and status != 507:
        return TransientConnectorError(message)
    return ConnectorError(message, code=_STATUS_CODES.get(status, f"HTTP_{status}"))


def encode_path(path: str) -> str:
    """URL-encode each segment of an absolute Egnyte path; the ``/`` separators stay."""
    segments = [s for s in path.split("/") if s]
    return "/" + "/".join(quote(s, safe="") for s in segments)


def classify_checksum(value: object) -> tuple[str | None, str | None]:
    """(hash, algorithm) for an Egnyte ``checksum``: plain SHA-512 hex or the chunked form."""
    if not isinstance(value, str):
        return None, None
    if _SHA512_RE.fullmatch(value):
        return value.lower(), HASH_ALGORITHM
    if _COMPOSITE_RE.fullmatch(value):
        return value.lower(), CHUNKED_HASH_ALGORITHM
    return None, None


def composite_checksum(chunk_digests: list[str], chunk_size: int) -> str:
    """Egnyte's whole-file checksum for a chunked upload."""
    combined = hashlib.sha512("".join(chunk_digests).encode("ascii")).hexdigest()
    return f"{_COMPOSITE_VERSION}-{len(chunk_digests)}-{chunk_size}-{combined}"


def _parse_time(value: object) -> datetime | None:
    """Epoch milliseconds, an RFC 1123 date (``last_modified``), or ISO 8601."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int | float):
        try:
            return datetime.fromtimestamp(value / 1000, UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = parsedate_to_datetime(value)
    except (TypeError, ValueError):
        try:
            parsed = datetime.fromisoformat(value)
        except ValueError:
            return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _dict(value: object) -> Json:
    return value if isinstance(value, dict) else {}


def _int(value: object) -> int:
    return value if isinstance(value, int) and not isinstance(value, bool) else 0


def _scim_id(value: object) -> str | None:
    """A SCIM ``id``: users have integer ids, groups string ids."""
    if isinstance(value, int) and not isinstance(value, bool):
        return str(value)
    return text_or_none(value)


def _str(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def _join(parent_path: str, name: str) -> str:
    return parent_path.rstrip("/") + "/" + name


def _name_of(path: str) -> str:
    return path.rstrip("/").rsplit("/", 1)[-1]


def _numbered(name: str, n: int) -> str:
    stem, dot, ext = name.rpartition(".")
    if not dot or not stem:
        return f"{name} ({n})"
    return f"{stem} ({n}).{ext}"


class EgnyteConnector(Connector):
    """Egnyte through the Egnyte Public API."""

    kind: ClassVar[ConnectorKind] = "storage"
    capabilities: frozenset[Capability] = frozenset(
        {
            Capability.HASH,
            Capability.VERSIONS,
            Capability.TIMESTAMPS,  # file modified time only (Last-Modified on upload)
            Capability.CHANGE_FEED,
            Capability.PERMISSIONS,
            Capability.RESUMABLE_UPLOAD,
            Capability.DIRECTORY,
        }
    )

    def __init__(
        self,
        *,
        domain: str,
        client_id: str,
        client_secret: str | None = None,
        tokens: TokenSet | None = None,
        root_path: str = "/Shared",
        act_as: str | None = None,
        owner: str | None = None,
        org_domains: Iterable[str] = (),
        resolve_emails: bool = True,
        scopes: Iterable[str] = DEFAULT_SCOPES,
        chunk_size: int = DEFAULT_CHUNK,
        page_size: int = 100,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
        clock: Callable[[], datetime] = _utcnow,
        base_url: str | None = None,
    ) -> None:
        if not MIN_CHUNK <= chunk_size <= MAX_CHUNK:
            raise ValueError("chunk_size must be between 10 MiB and 1 GiB")
        if not 1 <= page_size <= 1000:
            raise ValueError("page_size must be between 1 and 1000")
        self.domain = self._valid_domain(domain)
        base = (base_url or f"https://{self.domain}.egnyte.com").rstrip("/")
        if urlsplit(base).scheme != "https":
            raise ValueError(f"endpoint must use https: {base}")
        if not root_path.startswith("/"):
            raise ValueError("root_path must be absolute")
        self.client_id = client_id
        self._client_secret = client_secret
        self.tokens = tokens
        self.root_path = "/" + "/".join(s for s in root_path.split("/") if s)
        self.act_as = act_as
        self.owner = owner
        self.org_domains = frozenset(d.lower() for d in org_domains)
        self.resolve_emails = resolve_emails
        self.scopes = tuple(scopes)
        self._chunk = chunk_size
        self._page_size = page_size
        self._clock = clock
        self._base = base
        self._api = f"{base}/pubapi"
        self.tls_context = tls_context()
        self._http = httpx.AsyncClient(
            transport=transport,
            verify=self.tls_context,
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
        )
        self._folder_paths: dict[str, str] = {}  # folder_id -> full Egnyte path
        self._ids_by_path: dict[str, str] = {}  # casefolded full path -> folder_id/group_id
        self._emails: dict[str, str | None] = {}  # username -> email
        self._usernames: dict[str, str | None] = {}  # casefolded email -> username

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> EgnyteConnector:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    @staticmethod
    def _valid_domain(domain: str) -> str:
        domain = domain.strip().lower().removesuffix(".egnyte.com")
        if not _DOMAIN_RE.fullmatch(domain):
            raise ConnectorError("invalid Egnyte domain", code="INVALID_REQUEST")
        return domain

    # ----- OAuth ------------------------------------------------------------------------

    def authorization_url(self, redirect_uri: str, state: str) -> str:
        """URL that starts the authorization-code flow on the customer's domain."""
        params = {
            "client_id": self.client_id,
            "redirect_uri": redirect_uri,
            "scope": " ".join(self.scopes),
            "state": state,
            "response_type": "code",
        }
        return f"{self._base}/puboauth/token?{urlencode(params)}"

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        """Exchange an authorization code, or run the password flow for internal apps.

        ``ctx.params`` may carry ``grant_type=password`` with ``username`` and ``password``.
        The password is sent once to the token endpoint and never stored.
        """
        params = ctx.params
        if ctx.authorization_code:
            if not ctx.redirect_uri:
                raise ConnectorError("redirect_uri is required", code="INVALID_REQUEST")
            form = {
                "grant_type": "authorization_code",
                "code": ctx.authorization_code,
                "redirect_uri": ctx.redirect_uri,
            }
        elif params.get("grant_type") == "password":
            if not params.get("username") or not params.get("password"):
                raise ConnectorError("username and password are required", code="INVALID_REQUEST")
            form = {
                "grant_type": "password",
                "username": params["username"],
                "password": params["password"],
            }
        else:
            raise ConnectorError("no authorization code or password grant", code="INVALID_REQUEST")
        if self.scopes:
            form["scope"] = " ".join(self.scopes)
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
        form = {"client_id": self.client_id, **form}
        if self._client_secret:
            form["client_secret"] = self._client_secret
        try:
            response = await self._http.post(f"{self._base}/puboauth/token", data=form)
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
        expires_in = body.get("expires_in")
        expires_at = None
        if isinstance(expires_in, int | str) and str(expires_in).isdigit():  # -1: no expiry
            expires_at = self._clock() + timedelta(seconds=int(expires_in))
        scope = body.get("scope")
        scopes = tuple(scope.split()) if isinstance(scope, str) else self.scopes
        return TokenSet(access, _str(body.get("refresh_token")), expires_at, scopes)

    # ----- enumerate and read ---------------------------------------------------------

    def limits(self) -> ProviderLimits:
        return EGNYTE_LIMITS

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        # (full folder path, parent_id to give its children)
        queue: deque[tuple[str, str | None]] = deque()
        if not scope.root_ids:
            queue.append((self.root_path, None))
        for root_id in scope.root_ids:
            raw = await self._lookup(root_id)
            full = _str(raw.get("path")) or self.root_path
            if raw.get("is_folder") and full.casefold() == self.root_path.casefold():
                queue.append((full, None))
                continue
            meta = self._to_meta(raw, None)
            if self._in_scope(meta, scope):
                yield meta
            if meta.type is ItemType.FOLDER:
                queue.append((full, meta.source_id))
        while queue:
            folder_path, child_parent = queue.popleft()
            async for raw in self._children(folder_path):
                meta = self._to_meta(raw, child_parent, parent_path=folder_path)
                if self._in_scope(meta, scope):
                    yield meta
                if meta.type is ItemType.FOLDER:
                    queue.append((meta.extra["egnyte_path"], meta.source_id))

    @staticmethod
    def _in_scope(meta: ItemMeta, scope: Scope) -> bool:
        return (
            scope.modified_since is None
            or meta.type.is_container
            or meta.modified_at is None
            or meta.modified_at >= scope.modified_since
        )

    async def _children(self, folder_path: str) -> AsyncIterator[Json]:
        """Folders then files of one folder, paged with ``offset``/``count``."""
        offset = 0
        while True:
            params = {
                "list_content": "true",
                "offset": str(offset),
                "count": str(self._page_size),
            }
            page = await self._get_json(self._fs_url(folder_path), params=params)
            folders = page.get("folders")
            files = page.get("files")
            entries = [
                *(folders if isinstance(folders, list) else []),
                *(files if isinstance(files, list) else []),
            ]
            for raw in entries:
                yield _dict(raw)
            offset += len(entries)
            total = page.get("total_count")
            if (
                not entries
                or len(entries) < self._page_size
                or (isinstance(total, int) and offset >= total)
            ):
                return

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        async for chunk in self._download(self._content_url(item.source_id), chunk_size):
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
        parent_full = await self._folder_path(parent.dest_id)
        self._check_name(parent_full, meta.name)
        full = _join(parent_full, meta.name)
        existing = await self._stat(full)
        if meta.type.is_container:
            async for chunk in data:
                if chunk:
                    raise ConnectorError("containers have no Content", code="INVALID_REQUEST")
            return await self._write_folder(parent, parent_full, meta.name, existing, opts)
        if existing is not None and opts.conflict != "keep_both":
            if existing.get("is_folder"):
                raise ConnectorError(f"{meta.name!r} exists as a folder", code="CONFLICT")
            if opts.conflict == "skip":
                return self._result(parent, existing, "skipped")
        name = meta.name
        if existing is not None and opts.conflict == "keep_both":
            name = await self._free_name(parent_full, meta.name)
            full = _join(parent_full, name)
        prior = None
        if (
            existing is not None
            and opts.conflict == "overwrite"
            and self.supports(Capability.VERSIONS)
        ):
            prior = _str(existing.get("entry_id"))
        last_modified = self._last_modified(meta, opts)
        raw, size, digest = await self._upload(full, data, last_modified)
        action: WriteAction = (
            "overwritten" if existing is not None and opts.conflict == "overwrite" else "created"
        )
        return WriteResult(
            ref=DestRef(str(raw["group_id"]), _join(parent.path or "/", name)),
            action=action,
            size=size,
            hash=digest,
            hash_algorithm=HASH_ALGORITHM,
            prior_version_id=prior,
        )

    async def _write_folder(
        self,
        parent: DestRef,
        parent_full: str,
        name: str,
        existing: Json | None,
        opts: WriteOptions,
    ) -> WriteResult:
        keep_both = opts.conflict == "keep_both"
        if existing is not None and not keep_both:
            if not existing.get("is_folder"):
                raise ConnectorError(f"{name!r} exists as a file", code="CONFLICT")
            return self._result(parent, existing, "skipped")  # folders merge
        if existing is not None:
            name = await self._free_name(parent_full, name)
        full = _join(parent_full, name)
        try:
            raw = await self._json("POST", self._fs_url(full), json={"action": "add_folder"})
        except ConnectorError as exc:
            if exc.code != "CONFLICT" or keep_both:
                raise
            current = await self._stat(full)  # created concurrently
            if current is None or not current.get("is_folder"):
                raise
            return self._result(parent, current, "skipped")
        if not _str(raw.get("folder_id")):
            raw = await self._stat(full) or {}
        if not _str(raw.get("folder_id")):
            raise ConnectorError("folder create returned no folder_id", code="INVALID_RESPONSE")
        raw = {**raw, "is_folder": True, "path": _str(raw.get("path")) or full, "name": name}
        return self._result(parent, raw, "created")

    async def _upload(
        self, full: str, data: AsyncIterator[bytes], last_modified: str | None
    ) -> tuple[Json, int, str]:
        """Upload ``data`` to ``full``; return (file metadata, bytes sent, SHA-512 hex)."""
        head, exhausted = await self._read_head(data, self._chunk)
        if exhausted:
            raw, digest = await self._simple_upload(full, head, last_modified)
            size = len(head)
        else:
            raw, size, digest = await self._chunked_upload(full, head, data, last_modified)
        if not _str(raw.get("group_id")):
            raw = await self._stat(full) or {}
            if not _str(raw.get("group_id")):
                raise ConnectorError("upload returned no group_id", code="INVALID_RESPONSE")
        self._ids_by_path[full.casefold()] = str(raw["group_id"])
        return raw, size, digest

    async def _simple_upload(
        self, full: str, body: bytes, last_modified: str | None
    ) -> tuple[Json, str]:
        digest = hashlib.sha512(body).hexdigest()
        headers = {"Content-Type": "application/octet-stream", "X-Sha512-Checksum": digest}
        if last_modified:
            headers["Last-Modified"] = last_modified
        response = await self._send(
            "POST", f"{self._api}/v1/fs-content{encode_path(full)}", content=body, headers=headers
        )
        raw = self._body(response)
        reported = response.headers.get("X-Sha512-Checksum") or _str(raw.get("checksum"))
        if reported is not None and reported.lower() != digest:
            raise ConnectorError(
                "Egnyte checksum differs from sent bytes", code="CHECKSUM_MISMATCH"
            )
        return raw, digest

    async def _chunked_upload(
        self,
        full: str,
        head: bytes,
        data: AsyncIterator[bytes],
        last_modified: str | None,
    ) -> tuple[Json, int, str]:
        url = f"{self._api}/v1/fs-content-chunked{encode_path(full)}"
        buf = bytearray(head)
        exhausted = False
        upload_id: str | None = None
        whole = hashlib.sha512()
        digests: list[str] = []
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
            digest = hashlib.sha512(piece).hexdigest()
            headers = {
                "Content-Type": "application/octet-stream",
                "X-Egnyte-Chunk-Num": str(len(digests) + 1),
                "X-Egnyte-Chunk-Sha512-Checksum": digest,
            }
            if upload_id is not None:
                headers["X-Egnyte-Upload-Id"] = upload_id
            if last:
                headers["X-Egnyte-Last-Chunk"] = "true"
                if last_modified:
                    headers["Last-Modified"] = last_modified
            response = await self._send("POST", url, content=piece, headers=headers)
            echoed = response.headers.get("X-Egnyte-Chunk-Sha512-Checksum")
            if echoed and echoed.lower() != digest:
                raise ConnectorError("chunk checksum mismatch", code="CHECKSUM_MISMATCH")
            if upload_id is None:
                upload_id = response.headers.get("X-Egnyte-Upload-Id")
                if not upload_id:
                    raise ConnectorError("chunked upload has no upload id", code="INVALID_RESPONSE")
            whole.update(piece)
            digests.append(digest)
            sent += len(piece)
            if last:
                raw = self._body(response)
                reported = response.headers.get("X-Sha512-Checksum") or _str(raw.get("checksum"))
                expected = {whole.hexdigest(), composite_checksum(digests, self._chunk)}
                if reported is not None and reported.lower() not in expected:
                    raise ConnectorError(
                        "Egnyte checksum differs from sent bytes", code="CHECKSUM_MISMATCH"
                    )
                return raw, sent, whole.hexdigest()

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

    def _last_modified(self, meta: ItemMeta, opts: WriteOptions) -> str | None:
        when = meta.modified_at
        if not (opts.preserve_timestamps and self.supports(Capability.TIMESTAMPS)) or not when:
            return None
        if when.tzinfo is None:
            when = when.replace(tzinfo=UTC)
        if when > self._clock():  # Egnyte rejects files with future timestamps
            return None
        return format_datetime(when.astimezone(UTC), usegmt=True)

    async def _free_name(self, parent_full: str, name: str) -> str:
        for n in range(1, _MAX_KEEP_BOTH + 1):
            candidate = _numbered(name, n)
            if await self._stat(_join(parent_full, candidate)) is None:
                return candidate
        raise ConnectorError(f"no free name for {name!r}", code="CONFLICT")

    def _check_name(self, parent_full: str, name: str) -> None:
        lim = EGNYTE_LIMITS
        lower = name.lower()
        if (
            not name
            or name != name.strip(" ")
            or name.endswith(".")
            or any(ch in lim.invalid_chars for ch in name)
            or any(ord(ch) < 32 or ord(ch) == 127 or ord(ch) > 0xFFFF for ch in name)
            or lower in lim.reserved_names
            or lower.endswith(_TEMP_SUFFIXES)
            or lower.startswith(_TEMP_PREFIXES)
            or (lim.max_name_length is not None and len(name) > lim.max_name_length)
        ):
            raise ConnectorError(f"invalid name {name!r}", code="INVALID_NAME")
        path = _join(parent_full, name)
        if len(path) > lim.max_path_length:
            raise ConnectorError(f"path too long: {len(path)}", code="PATH_TOO_LONG")

    def _result(self, parent: DestRef, raw: Json, action: WriteAction) -> WriteResult:
        folder = bool(raw.get("is_folder"))
        item_id = _str(raw.get("folder_id" if folder else "group_id"))
        if item_id is None:
            raise ConnectorError("metadata has no id", code="INVALID_RESPONSE")
        name = _str(raw.get("name")) or _name_of(str(raw.get("path", "")))
        digest, algorithm = (None, None) if folder else classify_checksum(raw.get("checksum"))
        if folder and _str(raw.get("path")):
            self._remember_folder(item_id, str(raw["path"]))
        return WriteResult(
            ref=DestRef(item_id, _join(parent.path or "/", name)),
            action=action,
            size=0 if folder else _int(raw.get("size")),
            hash=digest,
            hash_algorithm=algorithm,
        )

    # ----- permissions ----------------------------------------------------------------

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        """Folder permissions from ``v2/perms``. Files inherit theirs, so they have none."""
        self.require(Capability.PERMISSIONS)
        if item.type is not ItemType.FOLDER:
            return []
        full = item.extra.get("egnyte_path") or await self._folder_path(item.source_id)
        raw = await self._get_json(f"{self._api}/v2/perms{encode_path(full)}")
        inherited = bool(raw.get("inheritsPermissions"))
        perms: list[Permission] = []
        for username, level in _dict(raw.get("userPerms")).items():
            role = _LEVELS_BY_KEY.get(str(level).casefold())
            if role is None:  # "None" or an unknown level
                continue
            principal = await self._email_for(str(username)) or str(username)
            perms.append(
                Permission(
                    principal,
                    role,
                    "user",
                    external=self._is_external(principal),
                    inherited=inherited,
                )
            )
        for group, level in _dict(raw.get("groupPerms")).items():
            role = _LEVELS_BY_KEY.get(str(level).casefold())
            if role is not None:
                perms.append(Permission(str(group), role, "group", inherited=inherited))
        return perms

    def _is_external(self, email: str) -> bool:
        if not self.org_domains or "@" not in email:
            return False
        return email.rsplit("@", 1)[1].lower() not in self.org_domains

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        """Set user and group levels on a folder with one ``v2/perms`` call.

        Roles must be Egnyte levels (Viewer Only, Viewer, Editor, Full, Owner). Users given
        by email are translated to usernames. ``anyone`` and ``domain`` principals, and
        files (whose permissions come from their folder), fail. Egnyte sends no
        notification, so ``notification_sent`` is always False. ``applied_id`` is
        ``user:<username>`` or ``group:<name>``.
        """
        self.require(Capability.PERMISSIONS)
        try:
            full = await self._folder_path(ref.dest_id)
        except ItemNotFoundError:
            await self._get_json(self._ids_url("file", ref.dest_id))  # raises if not a file
            return [PermissionResult(p.principal, p.role, "failed") for p in perms]
        results: list[PermissionResult | None] = [None] * len(perms)
        pending: list[tuple[int, str, str, str]] = []  # (index, kind, subject, level)
        for index, perm in enumerate(perms):
            level = _LEVELS_BY_KEY.get(perm.role.casefold())
            subject: str | None = None
            if level is not None and perm.principal_type == "group":
                subject = perm.principal
            elif level is not None and perm.principal_type == "user":
                subject = await self._username_for(perm.principal)
            if level is None or subject is None:
                results[index] = PermissionResult(perm.principal, perm.role, "failed")
                continue
            kind = "group" if perm.principal_type == "group" else "user"
            pending.append((index, kind, subject, level))
        url = f"{self._api}/v2/perms{encode_path(full)}"
        try:
            await self._set_perms(url, pending)
            batch_ok = True
        except ConnectorError as exc:
            if exc.retryable or isinstance(exc, AuthExpiredError | ItemNotFoundError):
                raise
            batch_ok = False
        for entry in pending:
            index, kind, subject, level = entry
            perm = perms[index]
            ok = batch_ok
            if not batch_ok:  # find which entries Egnyte rejects
                try:
                    await self._set_perms(url, [entry])
                    ok = True
                except ConnectorError as exc:
                    if exc.retryable or isinstance(exc, AuthExpiredError | ItemNotFoundError):
                        raise
            results[index] = (
                PermissionResult(perm.principal, level, "applied", f"{kind}:{subject}")
                if ok
                else PermissionResult(perm.principal, perm.role, "failed")
            )
        return [r for r in results if r is not None]

    async def _set_perms(self, url: str, entries: list[tuple[int, str, str, str]]) -> None:
        if not entries:
            return
        body: Json = {"userPerms": {}, "groupPerms": {}}
        for _, kind, subject, level in entries:
            body["userPerms" if kind == "user" else "groupPerms"][subject] = level
        response = await self._send("POST", url, json={k: v for k, v in body.items() if v})
        await response.aclose()

    async def _email_for(self, username: str) -> str | None:
        if not self.resolve_emails:
            return None
        if username not in self._emails:
            user = await self._find_user("userName", username)
            self._emails[username] = _str(user.get("email")) if user else None
        return self._emails[username]

    async def _username_for(self, principal: str) -> str | None:
        if "@" not in principal:
            return principal
        key = principal.casefold()
        if key not in self._usernames:
            user = await self._find_user("email", principal)
            self._usernames[key] = _str(user.get("userName")) if user else None
        return self._usernames[key]

    async def _find_user(self, attribute: str, value: str) -> Json | None:
        """First SCIM user whose ``attribute`` equals ``value`` (``v2/users`` filter)."""
        if '"' in value or "\\" in value:  # cannot be quoted safely in a SCIM filter
            return None
        params = {"filter": f'{attribute} eq "{value}"'}
        try:
            body = await self._get_json(f"{self._api}/v2/users", params=params)
        except ConnectorError as exc:
            if exc.retryable or isinstance(exc, AuthExpiredError):
                raise
            return None  # no Egnyte.user scope or no such user
        resources = body.get("resources")
        if isinstance(resources, list) and resources:
            return _dict(resources[0])
        return None

    # ----- directory (Req 5.1) ----------------------------------------------------------

    async def list_users(self) -> AsyncIterator[DirectoryEntry]:
        """Domain users (SCIM ``GET v2/users``; needs the ``Egnyte.user`` scope)."""
        self.require(Capability.DIRECTORY)
        async for raw in self._scim_pages(f"{self._api}/v2/users"):
            principal_id = _scim_id(raw.get("id"))
            if principal_id is None:
                continue
            name = _dict(raw.get("name"))
            username = text_or_none(raw.get("userName"))
            user_type = text_or_none(raw.get("userType"))
            extra = {"username": username} if username else {}
            if user_type:
                extra["user_type"] = user_type
            yield DirectoryEntry(
                principal_id=principal_id,
                kind="user",
                email=text_or_none(raw.get("email")),
                display_name=text_or_none(name.get("formatted")) or username,
                active=raw.get("active") is not False,
                extra=extra,
            )

    async def list_groups(self) -> AsyncIterator[DirectoryEntry]:
        """Domain groups (SCIM ``GET v2/groups``). Egnyte groups have no email."""
        self.require(Capability.DIRECTORY)
        async for raw in self._scim_pages(f"{self._api}/v2/groups"):
            principal_id = _scim_id(raw.get("id"))
            if principal_id is None:
                continue
            yield DirectoryEntry(
                principal_id=principal_id,
                kind="group",
                display_name=text_or_none(raw.get("displayName")),
            )

    async def _scim_pages(self, url: str) -> AsyncIterator[Json]:
        """SCIM list resources, paged with 1-based ``startIndex`` and ``count`` (max 100)."""
        start = 1
        while True:
            body = await self._get_json(url, params={"startIndex": str(start), "count": "100"})
            resources = body.get("resources")
            resources = resources if isinstance(resources, list) else []
            for raw in resources:
                yield _dict(raw)
            total = body.get("totalResults")
            start += len(resources)
            if not resources or not isinstance(total, int) or start > total:
                return

    # ----- delete and versions --------------------------------------------------------

    async def delete(self, ref: DestRef) -> None:
        """Delete a file (by group id) or folder (by folder id); Egnyte moves it to trash."""
        if ref.dest_id in ("root", "/", ""):
            raise ConnectorError("cannot delete the root", code="INVALID_REQUEST")
        try:
            response = await self._send("DELETE", self._ids_url("file", ref.dest_id))
        except ItemNotFoundError:
            full = await self._folder_path(ref.dest_id)
            if full.casefold() in _PROTECTED or full.casefold() == self.root_path.casefold():
                raise ConnectorError(f"refusing to delete {full}", code="INVALID_REQUEST") from None
            if full.casefold().startswith("/private/") and full.count("/") == 2:
                raise ConnectorError(f"refusing to delete {full}", code="INVALID_REQUEST") from None
            response = await self._send("DELETE", self._ids_url("folder", ref.dest_id))
            self._folder_paths.pop(ref.dest_id, None)
        await response.aclose()

    async def list_versions(self, item: ItemMeta) -> list[VersionMeta]:
        """Prior versions, oldest first. Egnyte lists them without the current version."""
        self.require(Capability.VERSIONS)
        raw = await self._get_json(
            self._ids_url("file", item.source_id), params={"list_content": "true"}
        )
        current = raw.get("entry_id")
        versions = raw.get("versions")
        prior = [
            _dict(v)
            for v in (versions if isinstance(versions, list) else [])
            if _str(_dict(v).get("entry_id")) and _dict(v).get("entry_id") != current
        ]
        floor = datetime.min.replace(tzinfo=UTC)
        prior.sort(
            key=lambda v: (
                _parse_time(v.get("uploaded")) or _parse_time(v.get("last_modified")) or floor
            )
        )
        result = []
        for v in prior:
            digest, algorithm = classify_checksum(v.get("checksum"))
            result.append(
                VersionMeta(
                    version_id=str(v["entry_id"]),
                    size=_int(v.get("size")),
                    hash=digest,
                    hash_algorithm=algorithm,
                    modified_at=_parse_time(v.get("last_modified")),
                )
            )
        return result

    async def read_version(
        self, item: ItemMeta, version_id: str, chunk_size: int
    ) -> AsyncIterator[bytes]:
        self.require(Capability.VERSIONS)
        url = self._content_url(item.source_id)
        async for chunk in self._download(url, chunk_size, {"entry_id": version_id}):
            yield chunk

    async def restore_version(self, ref: DestRef, version_id: str) -> None:
        """Re-upload ``version_id`` as the newest version (Egnyte has no restore call)."""
        self.require(Capability.VERSIONS)
        raw = await self._get_json(self._ids_url("file", ref.dest_id))
        full = _str(raw.get("path"))
        if full is None:
            raise ConnectorError("file metadata has no path", code="INVALID_RESPONSE")
        url = self._content_url(ref.dest_id)
        data = self._download(url, MIB, {"entry_id": version_id})
        try:
            await self._upload(full, data, None)
        finally:
            await data.aclose()

    # ----- events -----------------------------------------------------------------------

    async def changes(self, cursor: str | None) -> AsyncIterator[Change]:
        """File-system events after ``cursor`` (an Egnyte event id).

        Without a cursor, the current event id is read first, then every item under
        ``root_path`` is reported as ``created`` with that id as its cursor, then events
        that happened during the walk follow. A cursor older than Egnyte's retention
        (500,000 events, 30 days) raises ``INVALID_CURSOR``.
        """
        self.require(Capability.CHANGE_FEED)
        if cursor is None:
            head = await self._get_json(f"{self._api}/v1/events/cursor")
            start = head.get("latest_event_id")
            if not isinstance(start, int) or isinstance(start, bool):
                raise ConnectorError("events cursor missing", code="INVALID_RESPONSE")
            async for meta in self.enumerate(Scope()):
                yield Change("created", meta.source_id, str(start), meta)
        else:
            try:
                start = int(cursor)
            except ValueError:
                raise ConnectorError("invalid events cursor", code="INVALID_CURSOR") from None
            if start < 0:
                raise ConnectorError("invalid events cursor", code="INVALID_CURSOR")
        position = start
        while True:
            params = {"id": str(position), "type": "file_system", "count": str(_EVENT_PAGE)}
            if self.root_path != "/":
                params["folder"] = self.root_path
            try:
                response = await self._send("GET", f"{self._api}/v1/events", params=params)
            except ConnectorError as exc:
                if isinstance(exc, ItemNotFoundError) or exc.code == "INVALID_REQUEST":
                    raise ConnectorError(
                        "events cursor outside the retained range", code="INVALID_CURSOR"
                    ) from None
                raise
            if response.status_code == 204:
                return
            page = self._body(response)
            events = page.get("events")
            events = [_dict(e) for e in events] if isinstance(events, list) else []
            events.sort(key=lambda e: _int(e.get("id")))
            for event in events:
                event_id = _int(event.get("id"))
                if event_id <= position:
                    continue
                position = event_id
                change = await self._change(event, str(event_id))
                if change is not None:
                    yield change
            latest = page.get("latest_id")
            if isinstance(latest, int) and latest > position:
                position = latest
            if len(events) < _EVENT_PAGE:
                return

    async def _change(self, event: Json, cursor: str) -> Change | None:
        if event.get("type", "file_system") != "file_system":
            return None
        data = _dict(event.get("data"))
        action = event.get("action")
        target = _str(data.get("target_path"))
        source = _str(data.get("source_path"))
        if action == "delete":
            path = target or source
            if path is None or not self._under_root(path):
                return None
            return self._deleted(data, path, cursor)
        if target is None:
            return None
        if not self._under_root(target):  # moved out of scope
            if action == "move" and source is not None and self._under_root(source):
                return self._deleted(data, source, cursor, source_side=True)
            return None
        raw = await self._stat(target)
        if raw is None:  # gone again; a later delete event reports it
            return None
        meta = self._to_meta(raw, None)
        kind: ChangeKind = "created"
        if action == "move" and source is not None and self._under_root(source):
            kind = "modified"
        elif action == "create" and meta.version_count > 1:
            kind = "modified"  # a new version of an existing file
        return Change(kind, meta.source_id, cursor, meta)

    def _deleted(
        self, data: Json, path: str, cursor: str, *, source_side: bool = False
    ) -> Change | None:
        key = "source_group_id" if source_side else "target_group_id"
        item_id = _str(data.get(key)) or self._ids_by_path.get(path.casefold())
        if item_id is None:
            return None
        self._folder_paths.pop(item_id, None)
        self._ids_by_path.pop(path.casefold(), None)
        return Change("deleted", item_id, cursor)

    def _under_root(self, path: str) -> bool:
        root = self.root_path.casefold()
        folded = path.casefold()
        return root == "/" or folded == root or folded.startswith(root + "/")

    # ----- metadata -------------------------------------------------------------------

    def _rel(self, full: str) -> str:
        """Path relative to ``root_path``, or the full path when outside it."""
        if self.root_path == "/":
            return full
        root = self.root_path
        if full.casefold() == root.casefold():
            return "/"
        if full.casefold().startswith(root.casefold() + "/"):
            return full[len(root) :]
        return full

    def _remember_folder(self, folder_id: str, full: str) -> None:
        self._folder_paths[folder_id] = full
        self._ids_by_path[full.casefold()] = folder_id

    def _to_meta(
        self, raw: Json, parent_id: str | None, parent_path: str | None = None
    ) -> ItemMeta:
        folder = bool(raw.get("is_folder"))
        name = _str(raw.get("name")) or _name_of(str(raw.get("path", "")))
        full = _str(raw.get("path")) or _join(parent_path or self.root_path, name)
        item_id = _str(raw.get("folder_id" if folder else "group_id"))
        if item_id is None:
            raise ConnectorError("metadata has no id", code="INVALID_RESPONSE")
        extra = {"egnyte_path": full}
        if folder:
            self._remember_folder(item_id, full)
            return ItemMeta(
                source_id=item_id,
                name=name,
                path=self._rel(full),
                type=ItemType.FOLDER,
                parent_id=parent_id,
                created_at=_parse_time(raw.get("uploaded")),
                modified_at=_parse_time(raw.get("lastModified")),
                owner=self.owner,
                extra=extra,
            )
        self._ids_by_path[full.casefold()] = item_id
        digest, algorithm = classify_checksum(raw.get("checksum"))
        entry_id = _str(raw.get("entry_id"))
        if entry_id:
            extra["entry_id"] = entry_id
        if isinstance(raw.get("locked"), bool):
            extra["locked"] = str(raw["locked"]).lower()
        uploaded_by = _str(raw.get("uploaded_by"))
        return ItemMeta(
            source_id=item_id,
            name=name,
            path=self._rel(full),
            type=ItemType.FILE,
            parent_id=parent_id,
            size=_int(raw.get("size")),
            hash=digest,
            hash_algorithm=algorithm,
            modified_at=_parse_time(raw.get("last_modified")),
            version_count=max(_int(raw.get("num_versions")), 1),
            owner=self.owner or uploaded_by,
            extra=extra,
        )

    async def _stat(self, full: str) -> Json | None:
        try:
            return await self._get_json(self._fs_url(full))
        except ItemNotFoundError:
            return None

    async def _lookup(self, item_id: str) -> Json:
        """Folder or file metadata by id."""
        try:
            raw = await self._get_json(self._ids_url("folder", item_id))
        except ItemNotFoundError:
            raw = await self._get_json(self._ids_url("file", item_id))
            return {**raw, "is_folder": False}
        return {**raw, "is_folder": True}

    async def _folder_path(self, folder_id: str) -> str:
        if folder_id in ("root", "/", ""):
            return self.root_path
        if folder_id not in self._folder_paths:
            raw = await self._get_json(self._ids_url("folder", folder_id))
            full = _str(raw.get("path"))
            if full is None:
                raise ConnectorError("folder metadata has no path", code="INVALID_RESPONSE")
            self._remember_folder(folder_id, full)
        return self._folder_paths[folder_id]

    # ----- HTTP ---------------------------------------------------------------------------

    def _fs_url(self, full: str) -> str:
        return f"{self._api}/v1/fs{encode_path(full)}"

    def _ids_url(self, kind: str, item_id: str) -> str:
        return f"{self._api}/v1/fs/ids/{kind}/{quote(item_id, safe='')}"

    def _content_url(self, group_id: str) -> str:
        return f"{self._api}/v1/fs-content/ids/file/{quote(group_id, safe='')}"

    def _headers(self) -> dict[str, str]:
        if self.tokens is None or not self.tokens.access_token:
            raise AuthExpiredError("not authorized")
        headers = {"Authorization": f"Bearer {self.tokens.access_token}"}
        if self.act_as:
            headers["X-Egnyte-Act-As"] = self.act_as
        return headers

    async def _send(
        self,
        method: str,
        url: str,
        *,
        stream: bool = False,
        params: Mapping[str, str] | None = None,
        json: Json | None = None,
        content: bytes | None = None,
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """Send one request; return the response or raise the mapped error.

        Redirects are not followed. With ``stream=True`` the caller must close the response.
        """
        request = self._http.build_request(
            method,
            url,
            params=params,
            json=json,
            content=content,
            headers={**(headers or {}), **self._headers()},
        )
        try:
            response = await self._http.send(request, stream=True)
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"network error: {type(exc).__name__}") from None
        try:
            if response.is_error:
                await response.aread()
                raise error_for_response(response, self._clock())
            if response.is_redirect:
                raise ConnectorError("unexpected redirect", code="INVALID_RESPONSE")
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
    def _body(response: httpx.Response) -> Json:
        if not response.content:
            return {}
        try:
            return _dict(response.json())
        except ValueError:
            raise ConnectorError("invalid JSON from Egnyte", code="INVALID_RESPONSE") from None

    async def _json(self, method: str, url: str, **kwargs: Any) -> Json:
        return self._body(await self._send(method, url, **kwargs))

    async def _get_json(self, url: str, *, params: Mapping[str, str] | None = None) -> Json:
        return await self._json("GET", url, params=params)

    async def _download(
        self, url: str, chunk_size: int, params: Mapping[str, str] | None = None
    ) -> AsyncGenerator[bytes, None]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        response = await self._send("GET", url, stream=True, params=params)
        try:
            async for chunk in response.aiter_bytes(chunk_size):
                yield chunk
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"download interrupted: {type(exc).__name__}") from None
        finally:
            await response.aclose()
