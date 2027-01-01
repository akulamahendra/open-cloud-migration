"""Generic IMAP source Mail_Connector: IMAP4rev1 over TLS with UIDVALIDITY/UID tracking (Req 15.1).

The connector only reads. It connects with implicit TLS (``IMAP4_SSL``, port 993) or, when
``starttls=True``, upgrades a port-143 connection with ``STARTTLS`` before authenticating;
it never sends credentials over a plaintext connection. Every TLS context requires TLS 1.2
or later and verifies the server certificate.

Each message's ``source_id`` is ``imap:<folder>;UIDVALIDITY=<v>;UID=<u>`` (after RFC 5092),
where ``<folder>`` is the server's mailbox name. A UID is only meaningful together with its
folder's UIDVALIDITY: :meth:`ImapConnector.read` re-checks it and fails with
``UIDVALIDITY_CHANGED`` when the server has renumbered the folder, and
:meth:`ImapConnector.changes` takes a cursor recording ``(UIDVALIDITY, highest UID)`` per
folder, so a Delta_Pass fetches only UIDs above the last one seen, or the whole folder again
after a UIDVALIDITY change (the Message-ID index then skips what was already migrated).

Folders are opened read-only (``EXAMINE``) and bodies fetched with ``BODY.PEEK[]``, so
reading never sets ``\\Seen``. Folder names use IMAP modified UTF-7 on the wire and are
decoded for paths; ``INBOX`` appears as ``/Inbox``.

imaplib is blocking, so each IMAP conversation runs in a worker thread.
"""

from __future__ import annotations

import asyncio
import base64
import imaplib
import json
import re
import ssl
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime
from email.parser import BytesHeaderParser
from typing import ClassVar, Final

from ocm.mail.model import MessageInfo, addresses, header_time, message_extra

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
    ItemMeta,
    ItemNotFoundError,
    ItemType,
    Permission,
    PermissionResult,
    ProviderLimits,
    Scope,
    TokenSet,
    TransientConnectorError,
    WriteOptions,
    WriteResult,
)
from .onedrive import tls_context

__all__ = [
    "ImapConnector",
    "ImapRef",
    "decode_mutf7",
    "encode_mutf7",
    "format_source_id",
    "parse_source_id",
]

HEADER_FIELDS: Final = "MESSAGE-ID FROM TO CC DATE"
FETCH_ITEMS: Final = (
    f"(UID FLAGS INTERNALDATE RFC822.SIZE BODY.PEEK[HEADER.FIELDS ({HEADER_FIELDS})])"
)
PASSWORD_TOKEN: Final = "imap-password"  # noqa: S105 - marker, the password is held by the connector
IMAP_LIMITS: Final = ProviderLimits(max_path_length=1024, max_name_length=255)
_LIST_RE: Final = re.compile(rb'^\((?P<flags>[^)]*)\) (?P<delim>"[^"]*"|NIL) (?P<name>.+)$')
_UID_RE: Final = re.compile(rb"UID (\d+)")
_FLAGS_RE: Final = re.compile(rb"FLAGS \(([^)]*)\)")
_DATE_RE: Final = re.compile(rb'INTERNALDATE "([^"]+)"')
_SIZE_RE: Final = re.compile(rb"RFC822\.SIZE (\d+)")
_FETCH_BATCH: Final = 200


# ----- modified UTF-7 (RFC 3501 section 5.1.3) ------------------------------------------


def encode_mutf7(name: str) -> str:
    out: list[str] = []
    buffer: list[str] = []

    def flush() -> None:
        if buffer:
            raw = "".join(buffer).encode("utf-16-be")
            out.append("&" + base64.b64encode(raw).decode().rstrip("=").replace("/", ",") + "-")
            buffer.clear()

    for char in name:
        if 0x20 <= ord(char) <= 0x7E:
            flush()
            out.append("&-" if char == "&" else char)
        else:
            buffer.append(char)
    flush()
    return "".join(out)


def decode_mutf7(name: str) -> str:
    out: list[str] = []
    i = 0
    while i < len(name):
        char = name[i]
        if char != "&":
            out.append(char)
            i += 1
            continue
        end = name.find("-", i)
        if end < 0:
            out.append(name[i:])
            break
        chunk = name[i + 1 : end]
        if not chunk:
            out.append("&")
        else:
            data = chunk.replace(",", "/")
            data += "=" * (-len(data) % 4)
            out.append(base64.b64decode(data).decode("utf-16-be"))
        i = end + 1
    return "".join(out)


# ----- source ids and cursors -----------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ImapRef:
    folder: str  # server mailbox name (modified UTF-7)
    uidvalidity: int
    uid: int


def format_source_id(ref: ImapRef) -> str:
    return f"imap:{ref.folder};UIDVALIDITY={ref.uidvalidity};UID={ref.uid}"


def parse_source_id(source_id: str) -> ImapRef:
    match = re.fullmatch(r"imap:(?P<f>.*);UIDVALIDITY=(?P<v>\d+);UID=(?P<u>\d+)", source_id)
    if match is None:
        raise ItemNotFoundError(f"not an IMAP message id: {source_id!r}")
    return ImapRef(match["f"], int(match["v"]), int(match["u"]))


def _quote(name: str) -> str:
    return '"' + name.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _unquote(raw: bytes) -> str:
    text = raw.decode("ascii", "replace").strip()
    if text.startswith('"') and text.endswith('"'):
        text = text[1:-1].replace('\\"', '"').replace("\\\\", "\\")
    return text


def _folder_path(name: str, delimiter: str | None) -> str:
    decoded = decode_mutf7(name)
    parts = decoded.split(delimiter) if delimiter else [decoded]
    if parts and parts[0].upper() == "INBOX":
        parts[0] = "Inbox"
    return "/" + "/".join(p for p in parts if p)


def _internal_date(raw: bytes | None) -> datetime | None:
    if raw is None:
        return None
    try:
        return datetime.strptime(raw.decode().strip(), "%d-%b-%Y %H:%M:%S %z")
    except ValueError:
        return None


class ImapConnector(Connector):
    """Read-only IMAP mailbox."""

    kind: ClassVar[ConnectorKind] = "mail"
    capabilities: frozenset[Capability] = frozenset({Capability.CHANGE_FEED})

    def __init__(
        self,
        *,
        host: str,
        username: str,
        password: str | None = None,
        tokens: TokenSet | None = None,
        port: int | None = None,
        starttls: bool = False,
        ssl_context: ssl.SSLContext | None = None,
        timeout: float = 60.0,
        exclude_folders: tuple[str, ...] = (),
    ) -> None:
        if password is None and tokens is None:
            raise ValueError("password or an OAuth token (XOAUTH2) is required")
        self.host = host
        self.port = port or (143 if starttls else 993)
        self.username = username
        self._password = password
        self.tokens = tokens
        self.starttls = starttls
        self.ssl_context = ssl_context or tls_context()
        if self.ssl_context.minimum_version < ssl.TLSVersion.TLSv1_2:
            self.ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
        self.timeout = timeout
        self.exclude_folders = tuple(f.casefold() for f in exclude_folders)

    def limits(self) -> ProviderLimits:
        return IMAP_LIMITS

    # ----- connection -------------------------------------------------------------------

    def _connect(self) -> imaplib.IMAP4:
        try:
            if self.starttls:
                conn: imaplib.IMAP4 = imaplib.IMAP4(self.host, self.port, timeout=self.timeout)
                conn.starttls(ssl_context=self.ssl_context)
            else:
                conn = imaplib.IMAP4_SSL(
                    self.host, self.port, ssl_context=self.ssl_context, timeout=self.timeout
                )
        except (OSError, imaplib.IMAP4.abort) as exc:
            raise TransientConnectorError(f"IMAP connect failed: {type(exc).__name__}") from None
        except imaplib.IMAP4.error as exc:
            raise ConnectorError(f"IMAP connect refused: {exc}", code="TLS_REQUIRED") from None
        try:
            if self._password is not None:
                conn.login(self.username, self._password)
            else:
                assert self.tokens is not None  # noqa: S101 - checked in __init__
                token = self.tokens.access_token
                auth = f"user={self.username}\x01auth=Bearer {token}\x01\x01".encode()
                conn.authenticate("XOAUTH2", lambda _: auth)
        except imaplib.IMAP4.error:
            _close(conn)
            raise AuthExpiredError("IMAP authentication rejected") from None
        return conn

    async def _run[T](self, func: Callable[[imaplib.IMAP4], T]) -> T:
        def task() -> T:
            conn = self._connect()
            try:
                return func(conn)
            except imaplib.IMAP4.abort as exc:
                raise TransientConnectorError(f"IMAP connection lost: {exc}") from None
            except imaplib.IMAP4.error as exc:
                raise ConnectorError(f"IMAP error: {exc}", code="IMAP_ERROR") from None
            except OSError as exc:
                raise TransientConnectorError(f"IMAP network error: {type(exc).__name__}") from None
            finally:
                _close(conn)

        return await asyncio.to_thread(task)

    # ----- auth -------------------------------------------------------------------------

    async def authorize(self, ctx: AuthContext) -> TokenSet:
        """Check the credentials with a LOGIN (or XOAUTH2) round trip."""
        await self._run(lambda conn: conn.noop())
        return self.tokens or TokenSet(access_token=PASSWORD_TOKEN)

    async def refresh(self, tokens: TokenSet) -> TokenSet:
        if tokens.access_token == PASSWORD_TOKEN:
            return tokens
        raise AuthRefreshError("IMAP XOAUTH2 tokens are refreshed by the identity provider")

    # ----- folders ----------------------------------------------------------------------

    def _folders(self, conn: imaplib.IMAP4) -> list[tuple[str, str | None]]:
        status, lines = conn.list()
        if status != "OK":
            raise ConnectorError("LIST failed", code="IMAP_ERROR")
        out: list[tuple[str, str | None]] = []
        for line in lines:
            if not isinstance(line, bytes):
                continue
            match = _LIST_RE.match(line)
            if match is None:
                continue
            if b"\\noselect" in match["flags"].lower():
                continue
            delim_raw = match["delim"]
            delimiter = None if delim_raw == b"NIL" else _unquote(delim_raw)
            name = _unquote(match["name"])
            if _folder_path(name, delimiter).casefold().strip("/") in self.exclude_folders:
                continue
            out.append((name, delimiter or None))
        return out

    @staticmethod
    def _examine(conn: imaplib.IMAP4, folder: str) -> int:
        status, _ = conn.select(_quote(folder), readonly=True)
        if status != "OK":
            raise ItemNotFoundError(f"folder {folder!r} not found")
        _, values = conn.response("UIDVALIDITY")
        if not values or values[0] is None:
            raise ConnectorError("server sent no UIDVALIDITY", code="IMAP_ERROR")
        raw = values[0]
        return int(raw if isinstance(raw, bytes | str) else str(raw))

    # ----- enumerate --------------------------------------------------------------------

    def _list_folder(
        self,
        conn: imaplib.IMAP4,
        folder: str,
        delimiter: str | None,
        uidvalidity: int,
        since: datetime | None,
        min_uid: int | None,
    ) -> list[ItemMeta]:
        if min_uid is not None:
            criteria = f"UID {min_uid}:*"
        elif since is not None:
            criteria = f"SINCE {since.strftime('%d-%b-%Y')}"
        else:
            criteria = "ALL"
        status, data = conn.uid("SEARCH", criteria)
        if status != "OK":
            raise ConnectorError("UID SEARCH failed", code="IMAP_ERROR")
        uids = sorted({int(u) for u in (data[0] or b"").split()} if data else set())
        if min_uid is not None:
            uids = [u for u in uids if u >= min_uid]
        path = _folder_path(folder, delimiter)
        items: list[ItemMeta] = []
        for start in range(0, len(uids), _FETCH_BATCH):
            batch = ",".join(str(u) for u in uids[start : start + _FETCH_BATCH])
            status, rows = conn.uid("FETCH", batch, FETCH_ITEMS)
            if status != "OK":
                raise ConnectorError("UID FETCH failed", code="IMAP_ERROR")
            for row in rows:
                if isinstance(row, tuple) and len(row) == 2:
                    meta = self._message_meta(row[0], row[1], folder, uidvalidity, path)
                    if meta is not None and (
                        since is None
                        or min_uid is not None
                        or (meta.created_at is None or meta.created_at >= since)
                    ):
                        items.append(meta)
        return items

    def _message_meta(
        self, envelope: bytes, header_bytes: bytes, folder: str, uidvalidity: int, path: str
    ) -> ItemMeta | None:
        uid_match = _UID_RE.search(envelope)
        if uid_match is None:
            return None
        uid = int(uid_match.group(1))
        flags_match = _FLAGS_RE.search(envelope)
        flags = flags_match.group(1).lower().split() if flags_match else []
        date_match = _DATE_RE.search(envelope)
        size_match = _SIZE_RE.search(envelope)
        received = _internal_date(date_match.group(1) if date_match else None)
        headers = BytesHeaderParser().parsebytes(header_bytes)
        senders = addresses([headers.get("From")])
        info = MessageInfo(
            message_id=(headers.get("Message-ID") or "").strip() or None,
            sender=senders[0] if senders else None,
            recipients=addresses([headers.get("To")]),
            cc=addresses([headers.get("Cc")]),
            sent_at=header_time(headers.get("Date")),
            received_at=received,
            read=b"\\seen" in flags,
            folder=path,
        )
        source_id = format_source_id(ImapRef(folder, uidvalidity, uid))
        return ItemMeta(
            source_id=source_id,
            name=f"{uid}.eml",
            path=f"{path.rstrip('/')}/{uid}.eml",
            type=ItemType.MESSAGE,
            size=int(size_match.group(1)) if size_match else 0,
            mime_type="message/rfc822",
            created_at=received,
            modified_at=received,
            owner=self.username,
            extra=message_extra(info),
        )

    async def _collect(
        self, since: datetime | None, cursor: dict[str, list[int]] | None, roots: tuple[str, ...]
    ) -> tuple[list[ItemMeta], dict[str, list[int]]]:
        def run(conn: imaplib.IMAP4) -> tuple[list[ItemMeta], dict[str, list[int]]]:
            out: list[ItemMeta] = []
            state: dict[str, list[int]] = {}
            for folder, delimiter in self._folders(conn):
                if roots and folder not in roots:
                    continue
                path = _folder_path(folder, delimiter)
                out.append(
                    ItemMeta(
                        source_id=f"imap-folder:{folder}",
                        name=path.rsplit("/", 1)[-1],
                        path=path,
                        type=ItemType.FOLDER,
                        extra={"mail_kind": "folder"},
                    )
                )
                previous = (cursor or {}).get(folder)
                uidvalidity = self._examine(conn, folder)
                same = previous is not None and previous[0] == uidvalidity
                min_uid = previous[1] + 1 if same and previous is not None else None
                items = self._list_folder(conn, folder, delimiter, uidvalidity, since, min_uid)
                uids = [parse_source_id(m.source_id).uid for m in items]
                floor = previous[1] if same and previous is not None else 0
                state[folder] = [uidvalidity, max([floor, *uids])]
                out.extend(items)
            return out, state

        return await self._run(run)

    async def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]:
        items, _ = await self._collect(scope.modified_since, None, scope.root_ids)
        for item in items:
            yield item

    async def latest_cursor(self) -> str:
        """The cursor of the mailbox's current state (highest UID per folder)."""
        _, state = await self._collect(None, None, ())
        return json.dumps({"folders": state}, sort_keys=True)

    async def changes(self, cursor: str | None) -> AsyncIterator[Change]:
        previous: dict[str, list[int]] = {}
        if cursor:
            try:
                raw = json.loads(cursor)
                previous = {str(k): [int(v[0]), int(v[1])] for k, v in raw["folders"].items()}
            except (ValueError, KeyError, TypeError, IndexError):
                raise ConnectorError("invalid IMAP cursor", code="INVALID_CURSOR") from None
        items, state = await self._collect(None, previous, ())
        new_cursor = json.dumps({"folders": state}, sort_keys=True)
        for item in items:
            if item.type is ItemType.MESSAGE:
                yield Change(kind="created", source_id=item.source_id, cursor=new_cursor, item=item)

    # ----- read -------------------------------------------------------------------------

    async def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]:
        if chunk_size <= 0:
            raise ValueError("chunk_size must be positive")
        if item.type is not ItemType.MESSAGE:
            raise ConnectorError("folders have no Content", code="INVALID_REQUEST")
        ref = parse_source_id(item.source_id)

        def fetch(conn: imaplib.IMAP4) -> bytes:
            if self._examine(conn, ref.folder) != ref.uidvalidity:
                raise ConnectorError(
                    f"UIDVALIDITY of {ref.folder!r} changed", code="UIDVALIDITY_CHANGED"
                )
            status, rows = conn.uid("FETCH", str(ref.uid), "(BODY.PEEK[])")
            if status != "OK":
                raise ConnectorError("UID FETCH failed", code="IMAP_ERROR")
            for row in rows:
                if isinstance(row, tuple) and len(row) == 2:
                    return bytes(row[1])
            raise ItemNotFoundError(f"UID {ref.uid} not in {ref.folder!r}")

        data = await self._run(fetch)
        for start in range(0, len(data), chunk_size):
            yield data[start : start + chunk_size]

    # ----- source only ------------------------------------------------------------------

    async def write(
        self,
        parent: DestRef,
        meta: ItemMeta,
        data: AsyncIterator[bytes],
        opts: WriteOptions,
    ) -> WriteResult:
        raise ConnectorError("the IMAP connector is a source only", code="READ_ONLY")

    async def read_permissions(self, item: ItemMeta) -> list[Permission]:
        return []

    async def write_permissions(
        self, ref: DestRef, perms: list[Permission], notify: bool
    ) -> list[PermissionResult]:
        return []

    async def delete(self, ref: DestRef) -> None:
        raise ConnectorError("the IMAP connector is a source only", code="READ_ONLY")


def _close(conn: imaplib.IMAP4) -> None:
    try:
        conn.logout()
    except (imaplib.IMAP4.error, OSError):
        return
