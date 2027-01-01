"""OneDrive for Business Storage_Connector over Microsoft Graph v1.0 (Req 1.2, 2.1).

Authentication uses the Microsoft identity platform at ``login.microsoftonline.com``:

* delegated: OAuth 2.0 authorization code (optionally with PKCE) and refresh tokens;
* app-only: admin consent, then the client credentials grant (no refresh token, so
  :meth:`OneDriveConnector.refresh` requests a new app token).

The connector keeps its current :class:`TokenSet` and sends it as a bearer token to Graph
only. Pre-authenticated URLs (download redirects and upload sessions) are called without
the ``Authorization`` header, as Graph requires.

Each instance is bound to one drive: ``drive_id`` (``/drives/{id}``), else ``user_id``
(``/users/{id}/drive``, the user's OneDrive for Business), else ``/me/drive``.

Error mapping: 401 -> :class:`AuthExpiredError`; 429, 509, and 503 with ``Retry-After`` ->
:class:`RateLimitedError`; other 5xx and network errors -> :class:`TransientConnectorError`;
404 -> :class:`ItemNotFoundError`; other statuses -> :class:`ConnectorError` with a stable code.
All connections require TLS 1.2 or later.
"""

from __future__ import annotations

import contextlib
import re
import ssl
from collections import deque
from collections.abc import AsyncIterator, Callable, Iterable, Mapping
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any, ClassVar, Final
from urllib.parse import quote, unquote, urlencode, urlsplit

import httpx

from .directory_util import text_or_none
from .interface import (
    AuthContext,
    AuthExpiredError,
    AuthRefreshError,
    Capability,
    Change,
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

GRAPH_URL: Final = "https://graph.microsoft.com/v1.0"
LOGIN_URL: Final = "https://login.microsoftonline.com"
GRAPH_DEFAULT_SCOPE: Final = "https://graph.microsoft.com/.default"
DELEGATED_SCOPES: Final = ("offline_access", "Files.ReadWrite.All", "User.Read")
HASH_ALGORITHM: Final = "quickXorHash"

KIB: Final = 1024
MIB: Final = 1024 * KIB
GIB: Final = 1024 * MIB
UPLOAD_FRAGMENT_UNIT: Final = 320 * KIB
"""Upload session fragments must be a multiple of 320 KiB (except the last)."""
MAX_UPLOAD_FRAGMENT: Final = 60 * MIB
DEFAULT_UPLOAD_FRAGMENT: Final = 32 * UPLOAD_FRAGMENT_UNIT  # 10 MiB
SIMPLE_UPLOAD_LIMIT: Final = 4 * MIB
"""Simple ``PUT /content`` accepts files up to 4 MiB; larger files need an upload session."""

ONEDRIVE_LIMITS: Final = ProviderLimits(
    max_path_length=400,
    max_name_length=255,
    invalid_chars=frozenset('"*:<>?/\\|'),
    reserved_names=frozenset(
        {".LOCK", "CON", "PRN", "AUX", "NUL", "DESKTOP.INI"}
        | {f"COM{n}" for n in range(10)}
        | {f"LPT{n}" for n in range(10)}
    ),
    max_file_size=250 * GIB,
    simple_upload_limit=SIMPLE_UPLOAD_LIMIT,
)

_CONFLICT_BEHAVIOR: Final[Mapping[ConflictPolicy, str]] = {
    "overwrite": "replace",
    "keep_both": "rename",
    "skip": "fail",
}
_ROLE_RANK: Final = {"read": 1, "write": 2, "owner": 3}
_GRANTABLE_ROLES: Final = frozenset({"read", "write"})
_LINK_TYPE: Final = {"read": "view", "write": "edit"}
_TENANT_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,254}$")
_SKIP_MARK: Final = "#ocm-skip="
_REDIRECTS: Final = frozenset({301, 302, 303, 307, 308})
_MAX_REDIRECTS: Final = 3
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


def error_for_response(response: httpx.Response) -> ConnectorError:
    """Map a failed Graph or token-endpoint response to a :class:`ConnectorError`."""
    status = response.status_code
    detail = _graph_error_code(response)
    message = f"Graph HTTP {status}" + (f" {detail}" if detail else "")
    retry_after = parse_retry_after(response.headers.get("Retry-After"))
    if status == 401:
        return AuthExpiredError(message)
    if status in (429, 509) or (status == 503 and retry_after is not None):
        return RateLimitedError(message, retry_after=retry_after)
    if status == 404:
        return ItemNotFoundError(message)
    if status >= 500 and status != 507:
        return TransientConnectorError(message)
    return ConnectorError(message, code=_STATUS_CODES.get(status, f"HTTP_{status}"))


def _graph_error_code(response: httpx.Response) -> str | None:
    try:
        body = response.json()
    except ValueError:
        return None
    if not isinstance(body, dict):
        return None
    error = body.get("error")
    if isinstance(error, dict):
        code = error.get("code")
        return code if isinstance(code, str) else None
    return error if isinstance(error, str) else None  # token endpoint: {"error": "invalid_grant"}


def _parse_time(value: object) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


def _format_time(value: datetime) -> str:
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _dict(value: object) -> Json:
    return value if isinstance(value, dict) else {}


def _join(parent_path: str, name: str) -> str:
    return parent_path.rstrip("/") + "/" + name


def _path_from_reference(parent_ref: Json) -> str | None:
    """Drive-relative folder path from ``parentReference.path`` (``/drive/root:/A/B``)."""
    raw = parent_ref.get("path")
    if not isinstance(raw, str):
        return None
    marker = raw.find("root:")
    if marker < 0:
        return None
    rest = unquote(raw[marker + len("root:") :])
    return rest.rstrip("/") or "/"


def _is_folder(raw: Json) -> bool:
    return "folder" in raw or "package" in raw


def _role(roles: object) -> str | None:
    if not isinstance(roles, list):
        return None
    known = [r for r in roles if isinstance(r, str) and r in _ROLE_RANK]
    return max(known, key=_ROLE_RANK.__getitem__) if known else None


def _identity(identity_set: Json) -> tuple[str, str] | None:
    """(principal, principal_type) from an identitySet, or None when it has no address."""
    for key, principal_type in (("user", "user"), ("group", "group")):
        ident = _dict(identity_set.get(key))
        email = ident.get("email") or ident.get("loginName")
        if isinstance(email, str) and email:
            return email, principal_type
    return None


class OneDriveConnector(Connector):
    """OneDrive for Business through Microsoft Graph v1.0."""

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
        tenant: str = "organizations",
        user_id: str | None = None,
        drive_id: str | None = None,
        app_only: bool = False,
        tokens: TokenSet | None = None,
        owner: str | None = None,
        org_domains: Iterable[str] = (),
        scopes: Iterable[str] = DELEGATED_SCOPES,
        upload_fragment_size: int = DEFAULT_UPLOAD_FRAGMENT,
        page_size: int = 200,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout: float = 60.0,
        clock: Callable[[], datetime] = _utcnow,
        graph_url: str = GRAPH_URL,
        login_url: str = LOGIN_URL,
    ) -> None:
        if (
            upload_fragment_size <= 0
            or upload_fragment_size % UPLOAD_FRAGMENT_UNIT
            or upload_fragment_size > MAX_UPLOAD_FRAGMENT
        ):
            raise ValueError("upload_fragment_size must be a multiple of 320 KiB, at most 60 MiB")
        if not 1 <= page_size <= 999:
            raise ValueError("page_size must be between 1 and 999")
        for url in (graph_url, login_url):
            if urlsplit(url).scheme != "https":
                raise ValueError(f"endpoint must use https: {url}")
        self.client_id = client_id
        self._client_secret = client_secret
        self.tenant = self._valid_tenant(tenant)
        self.app_only = app_only
        self.owner = owner
        self.org_domains = frozenset(d.lower() for d in org_domains)
        self.scopes = tuple(scopes)
        self._fragment = upload_fragment_size
        self._page_size = page_size
        self._clock = clock
        self._graph = graph_url.rstrip("/")
        self._login = login_url.rstrip("/")
        self._graph_origin = self._origin(self._graph)
        if drive_id:
            base = f"/drives/{quote(drive_id, safe='!')}"
        elif user_id:
            base = f"/users/{quote(user_id, safe='@')}/drive"
        else:
            base = "/me/drive"
        self._drive_base = base
        self._drive = self._graph + base
        self.tokens = tokens
        self.tls_context = tls_context()
        self._http = httpx.AsyncClient(
            transport=transport,
            verify=self.tls_context,
            timeout=httpx.Timeout(timeout),
            follow_redirects=False,
        )
        self._root_id: str | None = None
        self._paths: dict[str, str] = {}

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> OneDriveConnector:
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    # ----- OAuth ------------------------------------------------------------------------

    def authorization_url(
        self, redirect_uri: str, state: str, *, code_challenge: str | None = None
    ) -> str:
        """URL that starts the delegated authorization-code flow."""
        params = {
            "client_id": self.client_id,
            "response_type": "code",
            "redirect_uri": redirect_uri,
            "response_mode": "query",
            "scope": " ".join(self.scopes),
            "state": state,
        }
        if code_challenge:
            params |= {"code_challenge": code_challenge, "code_challenge_method": "S256"}
        return f"{self._login}/{self.tenant}/oauth2/v2.0/authorize?{urlencode(params)}"

    def admin_consent_url(self, redirect_uri: str, state: str) -> str:
        """URL where a tenant administrator grants the app's application permissions."""
        params = {
            "client_id": self.client_id,
            "scope": GRAPH_DEFAULT_SCOPE,
            "redirect_uri": redirect_uri,
            "state": state,
        }
        return f"{self._login}/{self.tenant}/v2.0/adminconsent?{urlencode(params)}"

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        """Exchange an authorization code, or complete admin consent with an app token.

        ``ctx.params`` may carry ``code_verifier`` (PKCE), the admin-consent callback values
        ``admin_consent`` and ``tenant``, or ``grant_type=client_credentials``.
        """
        params = ctx.params
        if ctx.authorization_code:
            if not ctx.redirect_uri:
                raise ConnectorError("redirect_uri is required", code="INVALID_REQUEST")
            form = {
                "grant_type": "authorization_code",
                "code": ctx.authorization_code,
                "redirect_uri": ctx.redirect_uri,
                "scope": " ".join(self.scopes),
            }
            if params.get("code_verifier"):
                form["code_verifier"] = params["code_verifier"]
            self.tokens = await self._token_request(form, refreshing=False)
            return self.tokens
        if "admin_consent" in params:
            if params["admin_consent"].lower() != "true":
                raise ConnectorError("administrator declined consent", code="AUTH_DENIED")
            if params.get("tenant"):
                self.tenant = self._valid_tenant(params["tenant"])
        elif params.get("grant_type") != "client_credentials":
            raise ConnectorError("no authorization code or consent", code="INVALID_REQUEST")
        self.app_only = True
        self.tokens = await self._client_credentials(refreshing=False)
        return self.tokens

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        if tokens.refresh_token:
            form = {
                "grant_type": "refresh_token",
                "refresh_token": tokens.refresh_token,
                "scope": " ".join(self.scopes),
            }
            new = await self._token_request(form, refreshing=True)
            if new.refresh_token is None:  # the endpoint may keep the old refresh token valid
                new = TokenSet(new.access_token, tokens.refresh_token, new.expires_at, new.scopes)
        elif self.app_only or GRAPH_DEFAULT_SCOPE in tokens.scopes:
            new = await self._client_credentials(refreshing=True)
        else:
            raise AuthRefreshError("no refresh token")
        self.tokens = new
        return new

    async def _client_credentials(self, *, refreshing: bool) -> TokenSet:
        form = {"grant_type": "client_credentials", "scope": GRAPH_DEFAULT_SCOPE}
        return await self._token_request(form, refreshing=refreshing)

    async def _token_request(self, form: dict[str, str], *, refreshing: bool) -> TokenSet:
        form = {"client_id": self.client_id, **form}
        if self._client_secret:
            form["client_secret"] = self._client_secret
        url = f"{self._login}/{self.tenant}/oauth2/v2.0/token"
        try:
            response = await self._http.post(url, data=form)
        except httpx.TransportError as exc:
            raise TransientConnectorError(f"token endpoint: {type(exc).__name__}") from None
        if response.status_code in (400, 401, 403):
            reason = _graph_error_code(response) or f"HTTP {response.status_code}"
            if refreshing:
                raise AuthRefreshError(f"token refresh rejected: {reason}")
            raise ConnectorError(f"authorization rejected: {reason}", code="AUTH_FAILED")
        if response.is_error:
            raise error_for_response(response)
        body = _dict(response.json())
        access = body.get("access_token")
        if not isinstance(access, str) or not access:
            raise ConnectorError("token response has no access_token", code="AUTH_FAILED")
        expires_in = body.get("expires_in")
        expires_at = None
        if isinstance(expires_in, int | str) and str(expires_in).isdigit():
            expires_at = self._clock() + timedelta(seconds=int(expires_in))
        refresh = body.get("refresh_token")
        scope = body.get("scope")
        scopes = tuple(scope.split()) if isinstance(scope, str) else ()
        if form["grant_type"] == "client_credentials" and not scopes:
            scopes = (GRAPH_DEFAULT_SCOPE,)
        return TokenSet(access, refresh if isinstance(refresh, str) else None, expires_at, scopes)

    # ----- enumerate and read ---------------------------------------------------------

    def limits(self) -> ProviderLimits:
        return ONEDRIVE_LIMITS

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        # (folder id, folder path, parent_id to give its children)
        queue: deque[tuple[str, str, str | None]] = deque()
        if not scope.root_ids:
            queue.append(("root", "/", None))
        expand = self._expand_params()
        for root_id in scope.root_ids:
            raw = await self._get_json(self._item_url(root_id), params=expand or None)
            if "root" in raw:
                queue.append((str(raw["id"]), "/", None))
                continue
            meta = await self._resolved_meta(raw)
            if self._in_scope(meta, scope):
                yield meta
            if meta.type is ItemType.FOLDER:
                queue.append((meta.source_id, meta.path, meta.source_id))
        while queue:
            folder_id, folder_path, child_parent = queue.popleft()
            url = f"{self._item_url(folder_id)}/children"
            async for raw in self._paged(url, {"$top": str(self._page_size), **expand}):
                meta = self._to_meta(raw, _join(folder_path, str(raw["name"])), child_parent)
                if self._in_scope(meta, scope):
                    yield meta
                if meta.type is ItemType.FOLDER:
                    queue.append((meta.source_id, meta.path, meta.source_id))

    def _expand_params(self) -> dict[str, str]:
        """Extra query parameters for item lookups and listings (SharePoint adds $expand)."""
        return {}

    @staticmethod
    def _in_scope(meta: ItemMeta, scope: Scope) -> bool:
        return (
            scope.modified_since is None
            or meta.type.is_container
            or meta.modified_at is None
            or meta.modified_at >= scope.modified_since
        )

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        async for chunk in self._download(f"{self._item_url(item.source_id)}/content", chunk_size):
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
        existing = await self._child(parent.dest_id, meta.name)
        fs_info = self._file_system_info(meta, opts)
        if meta.type.is_container:
            async for chunk in data:
                if chunk:
                    raise ConnectorError("containers have no Content", code="INVALID_REQUEST")
            return await self._write_folder(parent, meta.name, existing, opts, fs_info)
        if existing is not None and opts.conflict != "keep_both":
            if _is_folder(existing):
                raise ConnectorError(f"{meta.name!r} exists as a folder", code="CONFLICT")
            if opts.conflict == "skip":
                return self._result(parent, existing, "skipped")
        prior = None
        if existing is not None and opts.conflict == "overwrite":
            prior = await self._current_version_id(str(existing["id"]))
        behavior = _CONFLICT_BEHAVIOR[opts.conflict]
        try:
            head, exhausted = await self._read_head(data, SIMPLE_UPLOAD_LIMIT)
            if exhausted and (not opts.resumable or not head):
                raw = await self._simple_upload(parent.dest_id, meta.name, head, behavior, fs_info)
            else:
                raw = await self._session_upload(
                    parent.dest_id, meta, head, exhausted, data, behavior, fs_info
                )
        except ConnectorError as exc:
            if exc.code == "CONFLICT" and opts.conflict == "skip":  # created concurrently
                current = await self._child(parent.dest_id, meta.name)
                if current is not None and not _is_folder(current):
                    return self._result(parent, current, "skipped")
            raise
        if existing is not None and opts.conflict == "overwrite":
            return self._result(parent, raw, "overwritten", prior)
        return self._result(parent, raw, "created")

    async def _write_folder(
        self,
        parent: DestRef,
        name: str,
        existing: Json | None,
        opts: WriteOptions,
        fs_info: Json | None,
    ) -> WriteResult:
        keep_both = opts.conflict == "keep_both"
        if existing is not None and not keep_both:
            if not _is_folder(existing):
                raise ConnectorError(f"{name!r} exists as a file", code="CONFLICT")
            return self._result(parent, existing, "skipped")  # folders merge
        body: Json = {
            "name": name,
            "folder": {},
            "@microsoft.graph.conflictBehavior": "rename" if keep_both else "fail",
        }
        if fs_info:
            body["fileSystemInfo"] = fs_info
        try:
            raw = await self._json("POST", f"{self._item_url(parent.dest_id)}/children", json=body)
        except ConnectorError as exc:
            if exc.code != "CONFLICT" or keep_both:
                raise
            current = await self._child(parent.dest_id, name)
            if current is None or not _is_folder(current):
                raise
            return self._result(parent, current, "skipped")
        return self._result(parent, raw, "created")

    async def _simple_upload(
        self, parent_id: str, name: str, body: bytes, behavior: str, fs_info: Json | None
    ) -> Json:
        url = f"{self._child_url(parent_id, name)}/content"
        raw = await self._json(
            "PUT",
            url,
            params={"@microsoft.graph.conflictBehavior": behavior},
            content=body,
            headers={"Content-Type": "application/octet-stream"},
        )
        if fs_info:
            raw = await self._json(
                "PATCH", self._item_url(str(raw["id"])), json={"fileSystemInfo": fs_info}
            )
        return raw

    async def _session_upload(
        self,
        parent_id: str,
        meta: ItemMeta,
        head: bytes,
        exhausted: bool,
        data: AsyncIterator[bytes],
        behavior: str,
        fs_info: Json | None,
    ) -> Json:
        item: Json = {"@microsoft.graph.conflictBehavior": behavior, "name": meta.name}
        if fs_info:
            item["fileSystemInfo"] = fs_info
        session = await self._json(
            "POST",
            f"{self._child_url(parent_id, meta.name)}/createUploadSession",
            json={"item": item},
        )
        upload_url = session.get("uploadUrl")
        if not isinstance(upload_url, str) or urlsplit(upload_url).scheme != "https":
            raise ConnectorError("upload session has no https uploadUrl", code="INVALID_RESPONSE")
        # The total is declared on every fragment; when unknown (size 0, e.g. an export)
        # non-final fragments send "*" and the final one the real total.
        declared = meta.size if meta.size > 0 else None
        buf = bytearray(head)
        offset = 0
        try:
            while True:
                # Keep at least one byte beyond a full fragment, so a fragment is sent as
                # non-final only when more data follows.
                while len(buf) <= self._fragment and not exhausted:
                    try:
                        buf += await anext(data)
                    except StopAsyncIteration:
                        exhausted = True
                if len(buf) > self._fragment:
                    piece = bytes(buf[: self._fragment])
                    del buf[: self._fragment]
                    end = offset + len(piece)
                    if declared is not None and end >= declared:
                        raise self._size_mismatch(declared, "more")
                    await self._put_fragment(upload_url, piece, offset, declared, final=False)
                    offset = end
                    continue
                total = offset + len(buf)
                if declared is not None and total != declared:
                    raise self._size_mismatch(declared, total)
                return await self._put_fragment(upload_url, bytes(buf), offset, total, final=True)
        except BaseException:
            with contextlib.suppress(Exception):
                await self._http.delete(upload_url)
            raise

    async def _put_fragment(
        self, upload_url: str, piece: bytes, offset: int, total: int | None, *, final: bool
    ) -> Json:
        size = "*" if total is None else str(total)
        headers = {"Content-Range": f"bytes {offset}-{offset + len(piece) - 1}/{size}"}
        # Upload URLs are pre-authenticated: no Authorization header.
        response = await self._send("PUT", upload_url, auth=False, content=piece, headers=headers)
        expected = (200, 201) if final else (202,)
        if response.status_code not in expected:
            raise ConnectorError(
                f"unexpected upload status {response.status_code}", code="INVALID_RESPONSE"
            )
        return _dict(response.json()) if final else {}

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

    def _file_system_info(self, meta: ItemMeta, opts: WriteOptions) -> Json | None:
        if not (opts.preserve_timestamps and self.supports(Capability.TIMESTAMPS)):
            return None
        info: Json = {}
        if meta.created_at is not None:
            info["createdDateTime"] = _format_time(meta.created_at)
        if meta.modified_at is not None:
            info["lastModifiedDateTime"] = _format_time(meta.modified_at)
        return info or None

    def _check_name(self, parent: DestRef, name: str) -> None:
        lim = self.limits()
        if (
            not name
            or name != name.strip()
            or name.endswith(".")
            or any(ch in lim.invalid_chars for ch in name)
            or name.upper() in lim.reserved_names
            or "_vti_" in name.lower()
            or (lim.max_name_length is not None and len(name) > lim.max_name_length)
        ):
            raise ConnectorError(f"invalid name {name!r}", code="INVALID_NAME")
        path = _join(parent.path or "/", name)
        if len(path) > lim.max_path_length:
            raise ConnectorError(f"path too long: {len(path)}", code="PATH_TOO_LONG")

    async def _child(self, parent_id: str, name: str) -> Json | None:
        try:
            return await self._get_json(self._child_url(parent_id, name))
        except ItemNotFoundError:
            return None

    async def _current_version_id(self, item_id: str) -> str | None:
        """Id of the current version, which an overwrite turns into a prior version."""
        if not self.supports(Capability.VERSIONS):
            return None
        try:
            body = await self._get_json(f"{self._item_url(item_id)}/versions")
        except ConnectorError as exc:
            if exc.retryable or isinstance(exc, AuthExpiredError):
                raise
            return None
        versions = body.get("value")
        if isinstance(versions, list) and versions:
            version_id = _dict(versions[0]).get("id")
            return version_id if isinstance(version_id, str) else None
        return None

    def _result(
        self,
        parent: DestRef,
        raw: Json,
        action: WriteAction,
        prior_version_id: str | None = None,
    ) -> WriteResult:
        hashes = _dict(_dict(raw.get("file")).get("hashes"))
        digest = hashes.get("quickXorHash")
        digest = digest if isinstance(digest, str) else None
        size = raw.get("size")
        return WriteResult(
            ref=DestRef(str(raw["id"]), _join(parent.path or "/", str(raw["name"]))),
            action=action,
            size=size if isinstance(size, int) and not _is_folder(raw) else 0,
            hash=digest,
            hash_algorithm=HASH_ALGORITHM if digest else None,
            prior_version_id=prior_version_id,
        )

    # ----- permissions ----------------------------------------------------------------

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        self.require(Capability.PERMISSIONS)
        perms: list[Permission] = []
        async for raw in self._paged(f"{self._item_url(item.source_id)}/permissions"):
            perms.extend(self._permissions_from(raw))
        return perms

    def _grant_role(self, roles: object) -> str | None:
        """Highest known role in a permission's ``roles`` list, or None."""
        return _role(roles)

    def _identity_of(self, identity_set: Json) -> tuple[str, str] | None:
        """(principal, principal_type) from an identitySet, or None."""
        return _identity(identity_set)

    def _permissions_from(self, raw: Json) -> list[Permission]:
        role = self._grant_role(raw.get("roles"))
        if role is None:
            return []
        inherited = bool(raw.get("inheritedFrom"))
        link = _dict(raw.get("link"))
        if link:
            link_scope = link.get("scope")
            if link_scope == "anonymous":
                return [Permission("anyone", role, "anyone", external=True, inherited=inherited)]
            if link_scope == "organization":
                domain = min(self.org_domains) if self.org_domains else "organization"
                return [Permission(domain, role, "domain", inherited=inherited)]
            identities = raw.get("grantedToIdentitiesV2") or raw.get("grantedToIdentities")
        else:
            identities = [raw.get("grantedToV2") or raw.get("grantedTo")]
        perms = []
        for ident in identities if isinstance(identities, list) else []:
            found = self._identity_of(_dict(ident))
            if found is not None:
                principal, principal_type = found
                perms.append(
                    Permission(
                        principal,
                        role,
                        "user" if principal_type == "user" else "group",
                        external=self._is_external(principal),
                        inherited=inherited,
                    )
                )
        return perms

    def _is_external(self, email: str) -> bool:
        if not self.org_domains or "@" not in email:
            return False
        return email.rsplit("@", 1)[1].lower() not in self.org_domains

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        """Grant each permission: ``invite`` for users and groups, ``createLink`` otherwise.

        ``notify=False`` sends ``sendInvitation=false`` (with ``requireSignIn=true``). Graph
        cannot grant ``owner`` by invitation, so it is downgraded to ``write``.
        """
        self.require(Capability.PERMISSIONS)
        results: list[PermissionResult] = []
        for perm in perms:
            downgraded = perm.role == "owner"
            role = "write" if downgraded else perm.role
            if role not in _GRANTABLE_ROLES:
                results.append(PermissionResult(perm.principal, perm.role, "failed"))
                continue
            try:
                if perm.principal_type in ("anyone", "domain"):
                    applied_id = await self._create_link(ref, perm, role)
                    sent = False
                else:
                    applied_id = await self._invite(ref, perm, role, notify)
                    sent = notify
            except ConnectorError as exc:
                if exc.retryable or isinstance(exc, AuthExpiredError | ItemNotFoundError):
                    raise
                results.append(PermissionResult(perm.principal, perm.role, "failed"))
                continue
            results.append(
                PermissionResult(
                    perm.principal,
                    role,
                    "downgraded" if downgraded else "applied",
                    applied_id,
                    sent,
                )
            )
        return results

    async def _invite(self, ref: DestRef, perm: Permission, role: str, notify: bool) -> str | None:
        body = {
            "recipients": [{"email": perm.principal}],
            "roles": [role],
            "requireSignIn": True,
            "sendInvitation": notify,
        }
        raw = await self._json("POST", f"{self._item_url(ref.dest_id)}/invite", json=body)
        granted = raw.get("value")
        if isinstance(granted, list) and granted:
            perm_id = _dict(granted[0]).get("id")
            return perm_id if isinstance(perm_id, str) else None
        return None

    async def _create_link(self, ref: DestRef, perm: Permission, role: str) -> str | None:
        scope = "anonymous" if perm.principal_type == "anyone" else "organization"
        body = {"type": _LINK_TYPE[role], "scope": scope}
        raw = await self._json("POST", f"{self._item_url(ref.dest_id)}/createLink", json=body)
        perm_id = raw.get("id")
        return perm_id if isinstance(perm_id, str) else None

    # ----- delete and versions --------------------------------------------------------

    async def delete(self, ref: DestRef) -> None:
        if ref.dest_id == "root" or ref.dest_id == self._root_id:
            raise ConnectorError("cannot delete the drive root", code="INVALID_REQUEST")
        response = await self._send("DELETE", self._item_url(ref.dest_id))
        await response.aclose()

    async def list_versions(self, item: ItemMeta) -> list[VersionMeta]:
        """Prior versions, oldest first. Graph lists newest first, current version included."""
        self.require(Capability.VERSIONS)
        raws = [raw async for raw in self._paged(f"{self._item_url(item.source_id)}/versions")]
        prior = raws[1:]
        prior.reverse()
        return [
            VersionMeta(
                version_id=str(raw["id"]),
                size=raw["size"] if isinstance(raw.get("size"), int) else 0,
                modified_at=_parse_time(raw.get("lastModifiedDateTime")),
            )
            for raw in prior
        ]

    async def read_version(
        self, item: ItemMeta, version_id: str, chunk_size: int
    ) -> AsyncIterator[bytes]:
        self.require(Capability.VERSIONS)
        url = f"{self._version_url(item.source_id, version_id)}/content"
        async for chunk in self._download(url, chunk_size):
            yield chunk

    async def restore_version(self, ref: DestRef, version_id: str) -> None:
        self.require(Capability.VERSIONS)
        url = f"{self._version_url(ref.dest_id, version_id)}/restoreVersion"
        response = await self._send("POST", url)
        await response.aclose()

    # ----- directory (Req 5.1) ----------------------------------------------------------

    async def list_users(self) -> AsyncIterator[DirectoryEntry]:
        """Entra ID users of the tenant (``GET /users``; needs ``User.Read.All``).

        The email is ``mail``, else ``userPrincipalName``; ``accountEnabled=false`` users
        are inactive. Guests are included with ``extra["user_type"]``.
        """
        self.require(Capability.DIRECTORY)
        params = {
            "$select": "id,mail,userPrincipalName,displayName,accountEnabled,userType",
            "$top": str(self._page_size),
        }
        async for raw in self._paged(f"{self._graph}/users", params):
            principal_id = raw.get("id")
            if not isinstance(principal_id, str) or not principal_id:
                continue
            user_type = raw.get("userType")
            yield DirectoryEntry(
                principal_id=principal_id,
                kind="user",
                email=text_or_none(raw.get("mail")) or text_or_none(raw.get("userPrincipalName")),
                display_name=text_or_none(raw.get("displayName")),
                active=raw.get("accountEnabled") is not False,
                extra={"user_type": user_type} if isinstance(user_type, str) else {},
            )

    async def list_groups(self) -> AsyncIterator[DirectoryEntry]:
        """Entra ID and Microsoft 365 groups (``GET /groups``; needs ``Group.Read.All``)."""
        self.require(Capability.DIRECTORY)
        params = {"$select": "id,mail,displayName", "$top": str(self._page_size)}
        async for raw in self._paged(f"{self._graph}/groups", params):
            principal_id = raw.get("id")
            if not isinstance(principal_id, str) or not principal_id:
                continue
            yield DirectoryEntry(
                principal_id=principal_id,
                kind="group",
                email=text_or_none(raw.get("mail")),
                display_name=text_or_none(raw.get("displayName")),
            )

    # ----- delta ------------------------------------------------------------------------

    async def changes(self, cursor: str | None) -> AsyncIterator[Change]:
        """Delta query over the drive. A cursor is a delta/next link, possibly with a skip.

        Each change's cursor resumes after it: the next page link (or the deltaLink) for a
        page's last entry, otherwise the current page with a ``#ocm-skip=n`` fragment.
        Without a cursor every item is reported as ``created``; later passes report
        ``modified`` or ``deleted``. An expired delta token raises ``INVALID_CURSOR``.
        """
        self.require(Capability.CHANGE_FEED)
        initial = cursor is None
        if cursor is None:
            url, skip = f"{self._drive}/root/delta", 0
        else:
            url, skip = self._decode_cursor(cursor)
        while True:
            try:
                page = await self._get_json(url)
            except ConnectorError as exc:
                if exc.code == "GONE":  # resyncRequired: the token expired
                    raise ConnectorError("delta token expired", code="INVALID_CURSOR") from None
                raise
            entries = page.get("value")
            entries = entries if isinstance(entries, list) else []
            next_link = page.get("@odata.nextLink")
            follow = next_link or page.get("@odata.deltaLink")
            if follow is not None:
                self._check_graph_url(follow)
            for index in range(skip, len(entries)):
                last = index == len(entries) - 1
                position = follow if last and follow else f"{url}{_SKIP_MARK}{index + 1}"
                change = await self._change(_dict(entries[index]), position, initial)
                if change is not None:
                    yield change
            if not next_link:
                return
            url, skip = next_link, 0

    def _decode_cursor(self, cursor: str) -> tuple[str, int]:
        url, mark, skip = cursor.partition(_SKIP_MARK)
        try:
            self._check_graph_url(url)
            count = int(skip) if mark else 0
        except (ConnectorError, ValueError):
            raise ConnectorError("invalid delta cursor", code="INVALID_CURSOR") from None
        if count < 0:
            raise ConnectorError("invalid delta cursor", code="INVALID_CURSOR")
        return url, count

    async def _change(self, raw: Json, cursor: str, initial: bool) -> Change | None:
        item_id = str(raw.get("id", ""))
        if "root" in raw:
            self._root_id = item_id
            self._paths[item_id] = "/"
            return None
        if "deleted" in raw:
            self._paths.pop(item_id, None)
            return Change("deleted", item_id, cursor)
        meta = await self._resolved_meta(raw)
        return Change("created" if initial else "modified", item_id, cursor, meta)

    # ----- metadata -------------------------------------------------------------------

    async def _resolved_meta(self, raw: Json) -> ItemMeta:
        """ItemMeta for an item fetched outside a tree walk (path from its parent)."""
        parent_ref = _dict(raw.get("parentReference"))
        parent_id = parent_ref.get("id")
        parent_path = _path_from_reference(parent_ref)
        if parent_path is None:
            parent_path = await self._path_of(str(parent_id)) if parent_id else "/"
        root_id = await self._root_item_id()
        meta = self._to_meta(
            raw,
            _join(parent_path, str(raw["name"])),
            None if not parent_id or parent_id == root_id else str(parent_id),
        )
        if meta.type is ItemType.FOLDER:
            self._paths[meta.source_id] = meta.path
        return meta

    async def _path_of(self, item_id: str) -> str:
        if item_id in self._paths:
            return self._paths[item_id]
        raw = await self._get_json(
            self._item_url(item_id), params={"$select": "id,name,root,parentReference"}
        )
        if "root" in raw:
            self._root_id = str(raw["id"])
            path = "/"
        else:
            parent_ref = _dict(raw.get("parentReference"))
            parent_path = _path_from_reference(parent_ref)
            if parent_path is None:
                parent_id = parent_ref.get("id")
                parent_path = await self._path_of(str(parent_id)) if parent_id else "/"
            path = _join(parent_path, str(raw["name"]))
        self._paths[item_id] = path
        return path

    async def _root_item_id(self) -> str:
        if self._root_id is None:
            raw = await self._get_json(f"{self._drive}/root", params={"$select": "id"})
            self._root_id = str(raw["id"])
            self._paths[self._root_id] = "/"
        return self._root_id

    def _to_meta(self, raw: Json, path: str, parent_id: str | None) -> ItemMeta:
        folder = _is_folder(raw)
        file_info = _dict(raw.get("file"))
        digest = _dict(file_info.get("hashes")).get("quickXorHash")
        digest = digest if isinstance(digest, str) and not folder else None
        fs_info = _dict(raw.get("fileSystemInfo"))
        created_by = _dict(_dict(raw.get("createdBy")).get("user")).get("email")
        size = raw.get("size")
        mime = file_info.get("mimeType")
        extra = {
            key: str(raw[src])
            for key, src in (("etag", "eTag"), ("ctag", "cTag"), ("web_url", "webUrl"))
            if isinstance(raw.get(src), str)
        }
        package = _dict(raw.get("package")).get("type")
        if isinstance(package, str):
            extra["package"] = package
        return ItemMeta(
            source_id=str(raw["id"]),
            name=str(raw["name"]),
            path=path,
            type=ItemType.FOLDER if folder else ItemType.FILE,
            parent_id=parent_id,
            size=size if isinstance(size, int) and not folder else 0,
            mime_type=mime if isinstance(mime, str) else None,
            hash=digest,
            hash_algorithm=HASH_ALGORITHM if digest else None,
            created_at=_parse_time(fs_info.get("createdDateTime") or raw.get("createdDateTime")),
            modified_at=_parse_time(
                fs_info.get("lastModifiedDateTime") or raw.get("lastModifiedDateTime")
            ),
            owner=self.owner or (created_by if isinstance(created_by, str) else None),
            extra=extra,
        )

    # ----- HTTP ---------------------------------------------------------------------------

    def _item_url(self, item_id: str) -> str:
        return f"{self._drive}/items/{quote(item_id, safe='!')}"

    def _child_url(self, parent_id: str, name: str) -> str:
        return f"{self._item_url(parent_id)}:/{quote(name, safe='')}:"

    def _version_url(self, item_id: str, version_id: str) -> str:
        return f"{self._item_url(item_id)}/versions/{quote(version_id, safe='')}"

    @staticmethod
    def _origin(url: str) -> tuple[str, str]:
        parts = urlsplit(url)
        return parts.scheme, parts.netloc.lower()

    def _check_graph_url(self, url: object) -> None:
        """Only Graph URLs receive the bearer token (guards nextLink, deltaLink, cursors)."""
        if not isinstance(url, str) or self._origin(url) != self._graph_origin:
            raise ConnectorError("link outside Microsoft Graph", code="INVALID_RESPONSE")

    @staticmethod
    def _valid_tenant(tenant: str) -> str:
        if not _TENANT_RE.fullmatch(tenant):
            raise ConnectorError("invalid tenant identifier", code="INVALID_REQUEST")
        return tenant

    def _auth_headers(self) -> dict[str, str]:
        if self.tokens is None or not self.tokens.access_token:
            raise AuthExpiredError("not authorized")
        return {"Authorization": f"Bearer {self.tokens.access_token}"}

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
        headers: Mapping[str, str] | None = None,
    ) -> httpx.Response:
        """Send one request; return the response or raise the mapped error.

        Redirects are not followed. With ``stream=True`` the caller must close the response.
        """
        all_headers = dict(headers or {})
        if auth:
            all_headers |= self._auth_headers()
        request = self._http.build_request(
            method, url, params=params, json=json, content=content, headers=all_headers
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
            raise ConnectorError("invalid JSON from Graph", code="INVALID_RESPONSE") from None

    async def _get_json(self, url: str, *, params: Mapping[str, str] | None = None) -> Json:
        return await self._json("GET", url, params=params)

    async def _paged(
        self, url: str, params: Mapping[str, str] | None = None
    ) -> AsyncIterator[Json]:
        next_url: str | None = url
        while next_url is not None:
            page = await self._get_json(next_url, params=params)
            values = page.get("value")
            for raw in values if isinstance(values, list) else []:
                yield _dict(raw)
            link = page.get("@odata.nextLink")
            if link is None:
                return
            self._check_graph_url(link)
            next_url, params = str(link), None  # nextLink already carries the query

    async def _download(self, url: str, chunk_size: int) -> AsyncIterator[bytes]:
        """Stream ``url``, following the redirect to the pre-authenticated download URL."""
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        auth = True
        for _ in range(_MAX_REDIRECTS + 1):
            response = await self._send("GET", url, auth=auth, stream=True)
            try:
                if response.status_code in _REDIRECTS:
                    location = response.headers.get("Location")
                    if not location:
                        raise ConnectorError("redirect without Location", code="INVALID_RESPONSE")
                    target = str(response.url.join(location))
                    if urlsplit(target).scheme != "https":
                        raise ConnectorError("refusing non-https redirect", code="INVALID_RESPONSE")
                    # Graph's download URL is pre-authenticated; the bearer token stays on Graph.
                    auth = auth and self._origin(target) == self._graph_origin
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
