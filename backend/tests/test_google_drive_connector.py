# Fake OAuth tokens and client secrets are test data, not credentials.
# ruff: noqa: S105, S106
"""Unit tests for the Google Drive connector (Req 1.2, 2.1).

Drive API v3 is simulated in process by :class:`FakeDriveApi` behind ``httpx.MockTransport``;
no network is used. Recorded-fixture (VCR) integration tests are a separate task.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import ssl
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from ocm.connectors import (
    AuthContext,
    AuthExpiredError,
    AuthRefreshError,
    Capability,
    ConnectorError,
    DestRef,
    ItemMeta,
    ItemNotFoundError,
    ItemType,
    Permission,
    RateLimitedError,
    Scope,
    TokenSet,
    TransientConnectorError,
    WriteOptions,
)
from ocm.connectors.client import ConnectorClient, ConnectorRef
from ocm.connectors.google_drive import (
    FOLDER_MIME,
    UPLOAD_GRANULARITY,
    GoogleDriveConnector,
    parse_retry_after,
    tls_context,
)

T0 = datetime(2024, 1, 2, 3, 4, 5, tzinfo=UTC)
DOC = "application/vnd.google-apps.document"
DOCX = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
ROOT = "root-id"
Json = dict[str, Any]


def run[T](fn: Callable[[], Awaitable[T]]) -> T:
    async def main() -> T:
        return await fn()

    return asyncio.run(main())


async def collect[T](it: AsyncIterator[T]) -> list[T]:
    return [x async for x in it]


async def chunks(*parts: bytes) -> AsyncIterator[bytes]:
    for part in parts:
        yield part


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


class FakeDriveApi:
    """A small in-memory Drive API v3: enough of files, uploads, permissions, revisions and
    changes to exercise the connector's requests and parse its responses."""

    def __init__(self) -> None:
        self.files: dict[str, Json] = {
            ROOT: {"id": ROOT, "name": "My Drive", "mimeType": FOLDER_MIME, "parents": []}
        }
        self.content: dict[str, bytes] = {}
        self.revisions: dict[str, list[Json]] = {}
        self.permissions: dict[str, list[Json]] = {}
        self.sessions: dict[str, Json] = {}
        self.changes: list[Json] = []
        self.requests: list[httpx.Request] = []
        self.chunk_ranges: list[str] = []
        self.kept_forever: list[str] = []
        self.export_limit: int | None = None
        self.partial_first_chunk = False
        self.token_form: list[dict[str, str]] = []
        self.token_status = 200
        self.faults: list[httpx.Response] = []  # returned, in order, before routing
        self._seq = 0

    # ----- helpers for tests -----

    def add(
        self,
        name: str,
        parent: str = ROOT,
        *,
        data: bytes | None = None,
        mime: str = "text/plain",
        drive_id: str | None = None,
    ) -> str:
        file_id = self._next("f")
        folder = data is None and mime == FOLDER_MIME
        entry: Json = {
            "id": file_id,
            "name": name,
            "mimeType": mime,
            "parents": [parent],
            "createdTime": _iso(T0),
            "modifiedTime": _iso(T0),
            "owners": [{"emailAddress": "alice@example.com"}],
        }
        if drive_id:
            entry["driveId"] = drive_id
            del entry["owners"]
        self.files[file_id] = entry
        if not folder:
            self._set_content(file_id, data or b"")
        return file_id

    def folder(self, name: str, parent: str = ROOT, drive_id: str | None = None) -> str:
        return self.add(name, parent, mime=FOLDER_MIME, drive_id=drive_id)

    def public(self, file_id: str) -> Json:
        entry = dict(self.files[file_id])
        if file_id in self.content and not entry["mimeType"].startswith(
            "application/vnd.google-apps."
        ):
            data = self.content[file_id]
            entry["size"] = str(len(data))
            entry["md5Checksum"] = hashlib.md5(data).hexdigest()  # noqa: S324
            entry["headRevisionId"] = self.revisions[file_id][-1]["id"]
        return entry

    def _next(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}{self._seq}"

    def _set_content(self, file_id: str, data: bytes, modified: str | None = None) -> None:
        self.content[file_id] = data
        rev = {
            "id": self._next("r"),
            "size": str(len(data)),
            "md5Checksum": hashlib.md5(data).hexdigest(),  # noqa: S324
            "modifiedTime": modified or _iso(T0),
            "mimeType": self.files[file_id]["mimeType"],
            "data": data,
        }
        self.revisions.setdefault(file_id, []).append(rev)

    def resolve(self, file_id: str) -> str:
        return ROOT if file_id == "root" else file_id

    # ----- transport -----

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        url = request.url
        if url.host == "oauth2.googleapis.com":
            return self._token(request)
        if self.faults:
            return self.faults.pop(0)
        path = url.path
        q = {k: v[0] for k, v in parse_qs(url.query.decode()).items()}
        if url.host == "docs.google.com":
            file_id = path.rsplit("/", 1)[-1]
            return httpx.Response(200, content=b"LINK:" + self.content[file_id])
        if path.startswith("/upload/drive/v3/files"):
            return self._upload(request, path, q)
        m = re.fullmatch(r"/drive/v3/files/([^/]+)/revisions(?:/([^/]+))?", path)
        if m:
            return self._revisions(request, self.resolve(m.group(1)), m.group(2), q)
        m = re.fullmatch(r"/drive/v3/files/([^/]+)/permissions", path)
        if m:
            return self._permissions(request, m.group(1), q)
        m = re.fullmatch(r"/drive/v3/files/([^/]+)/export", path)
        if m:
            data = self.content[m.group(1)]
            if self.export_limit is not None and len(data) > self.export_limit:
                return _error(403, "exportSizeLimitExceeded")
            return httpx.Response(200, content=q["mimeType"].encode() + b":" + data)
        m = re.fullmatch(r"/drive/v3/files/([^/]+)", path)
        if m:
            return self._file(request, self.resolve(m.group(1)), q)
        if path == "/drive/v3/files":
            if request.method == "POST":
                body = json.loads(request.content)
                file_id = self._next("f")
                body["parents"] = [self.resolve(p) for p in body.get("parents", [])]
                self.files[file_id] = {"id": file_id, **body}
                return httpx.Response(200, json=self.public(file_id))
            return self._list(q)
        if path == "/drive/v3/changes/startPageToken":
            return httpx.Response(200, json={"startPageToken": "42"})
        if path == "/drive/v3/changes":
            return self._changes(q)
        return httpx.Response(404, json={"error": {"code": 404, "message": "no route"}})

    def _token(self, request: httpx.Request) -> httpx.Response:
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        self.token_form.append(form)
        if self.token_status != 200:
            return httpx.Response(self.token_status, json={"error": "invalid_grant"})
        body: Json = {"access_token": f"at-{len(self.token_form)}", "expires_in": 3600}
        if form["grant_type"] == "authorization_code":
            body["refresh_token"] = "rt-1"
            body["scope"] = "https://www.googleapis.com/auth/drive"
        return httpx.Response(200, json=body)

    def _list(self, q: Json) -> httpx.Response:
        query = q["q"]
        parent = re.search(r"'([^']+)' in parents", query)
        name = re.search(r"name = '((?:[^'\\]|\\.)*)'", query)
        matches = []
        for file_id, entry in self.files.items():
            if parent and self.resolve(parent.group(1)) not in entry.get("parents", []):
                continue
            if name and entry["name"] != re.sub(r"\\(.)", r"\1", name.group(1)):
                continue
            if entry.get("trashed"):
                continue
            matches.append(self.public(file_id))
        matches.sort(key=lambda f: (f["mimeType"] != FOLDER_MIME, f["name"]))
        start = int(q.get("pageToken", "0"))
        size = int(q["pageSize"])
        body: Json = {"files": matches[start : start + size]}
        if start + size < len(matches):
            body["nextPageToken"] = str(start + size)
        return httpx.Response(200, json=body)

    def _file(self, request: httpx.Request, file_id: str, q: Json) -> httpx.Response:
        if file_id not in self.files:
            return _error(404, "notFound")
        if request.method == "PATCH":
            self.files[file_id].update(json.loads(request.content))
            return httpx.Response(200, json={"id": file_id})
        if request.method == "DELETE":
            del self.files[file_id]
            return httpx.Response(204)
        if q.get("alt") == "media":
            return httpx.Response(200, content=self.content[file_id])
        if q.get("fields") == "exportLinks":
            links = {DOCX: f"https://docs.google.com/export/{file_id}"}
            return httpx.Response(200, json={"exportLinks": links})
        return httpx.Response(200, json=self.public(file_id))

    def _permissions(self, request: httpx.Request, file_id: str, q: Json) -> httpx.Response:
        perms = self.permissions.setdefault(file_id, [])
        if request.method == "POST":
            body = json.loads(request.content)
            if body.get("emailAddress", "").startswith("bad@"):
                return _error(400, "invalid")
            perm = {"id": self._next("p"), **body, "notify": q.get("sendNotificationEmail")}
            perms.append(perm)
            return httpx.Response(200, json={"id": perm["id"]})
        return httpx.Response(200, json={"permissions": perms})

    def _revisions(
        self, request: httpx.Request, file_id: str, rev_id: str | None, q: Json
    ) -> httpx.Response:
        revs = self.revisions[file_id]
        if rev_id is None:
            return httpx.Response(
                200, json={"revisions": [{k: v for k, v in r.items() if k != "data"} for r in revs]}
            )
        rev = next(r for r in revs if r["id"] == rev_id)
        if request.method == "PATCH":
            self.kept_forever.append(rev_id)
            return httpx.Response(200, json={"id": rev_id})
        if q.get("alt") == "media":
            return httpx.Response(200, content=rev["data"])
        return httpx.Response(200, json={"id": rev_id, "mimeType": rev["mimeType"]})

    def _changes(self, q: Json) -> httpx.Response:
        token = int(q["pageToken"])
        size = int(q["pageSize"])
        page = self.changes[token - 1 : token - 1 + size]
        body: Json = {"changes": page}
        if token - 1 + size < len(self.changes):
            body["nextPageToken"] = str(token + size)
        else:
            body["newStartPageToken"] = str(len(self.changes) + 1)
        return httpx.Response(200, json=body)

    def _upload(self, request: httpx.Request, path: str, q: Json) -> httpx.Response:
        if request.method == "PUT":
            return self._put(request, q["upload_id"])
        m = re.fullmatch(r"/upload/drive/v3/files(?:/([^/]+))?", path)
        assert m is not None
        file_id = m.group(1)
        if q["uploadType"] == "multipart":
            boundary = request.headers["Content-Type"].split("boundary=")[1]
            parts = request.content.split(f"--{boundary}".encode())
            meta_part, media_part = parts[1], parts[2]
            metadata = json.loads(meta_part.split(b"\r\n\r\n", 1)[1])
            media_headers, media = media_part.split(b"\r\n\r\n", 1)
            content_type = media_headers.split(b"Content-Type: ")[1].decode()
            return self._store(file_id, metadata, media[: -len(b"\r\n")], content_type)
        upload_id = self._next("u")
        self.sessions[upload_id] = {
            "file_id": file_id,
            "metadata": json.loads(request.content),
            "data": bytearray(),
            "content_type": request.headers["X-Upload-Content-Type"],
        }
        location = f"https://www.googleapis.com/upload/drive/v3/files?upload_id={upload_id}"
        return httpx.Response(200, headers={"Location": location})

    def _put(self, request: httpx.Request, upload_id: str) -> httpx.Response:
        session = self.sessions[upload_id]
        header = request.headers["Content-Range"]
        self.chunk_ranges.append(header)
        stored: bytearray = session["data"]
        m = re.fullmatch(r"bytes (?:(\d+)-(\d+)|\*)/(\d+|\*)", header)
        assert m is not None, header
        total = None if m.group(3) == "*" else int(m.group(3))
        if m.group(1) is not None:
            start = int(m.group(1))
            assert start == len(stored), (start, len(stored))
            data = request.content
            if total is None:
                assert len(data) % UPLOAD_GRANULARITY == 0
            if self.partial_first_chunk and len(stored) == 0 and len(data) > UPLOAD_GRANULARITY:
                data = data[:UPLOAD_GRANULARITY]  # the server stored only part of the chunk
            stored += data
        if total is not None and len(stored) == total:
            return self._store(
                session["file_id"], session["metadata"], bytes(stored), session["content_type"]
            )
        headers = {"Range": f"bytes=0-{len(stored) - 1}"} if stored else {}
        return httpx.Response(308, headers=headers)

    def _store(
        self, file_id: str | None, metadata: Json, data: bytes, content_type: str
    ) -> httpx.Response:
        if file_id is None:
            file_id = self._next("f")
            self.files[file_id] = {
                "id": file_id,
                "createdTime": _iso(T0),
                "modifiedTime": _iso(T0),
                **metadata,
                "parents": [self.resolve(p) for p in metadata.get("parents", [])],
                "mimeType": metadata.get("mimeType", content_type),
                "upload_content_type": content_type,
            }
        else:
            self.files[file_id].update(metadata)
        self._set_content(file_id, data, metadata.get("modifiedTime"))
        return httpx.Response(200, json=self.public(file_id))


def _error(status: int, reason: str, headers: dict[str, str] | None = None) -> httpx.Response:
    body = {"error": {"code": status, "message": reason, "errors": [{"reason": reason}]}}
    return httpx.Response(status, json=body, headers=headers)


def make(
    api: FakeDriveApi | None = None, **kwargs: Any
) -> tuple[GoogleDriveConnector, FakeDriveApi]:
    api = api or FakeDriveApi()
    http = httpx.AsyncClient(transport=httpx.MockTransport(api.handler))
    kwargs.setdefault("tokens", TokenSet("at-0", "rt-0", T0 + timedelta(hours=1)))
    conn = GoogleDriveConnector(
        client_id="cid", client_secret="csecret", http=http, clock=lambda: T0, **kwargs
    )
    return conn, api


def params_of(request: httpx.Request) -> dict[str, str]:
    return {k: v[0] for k, v in parse_qs(urlsplit(str(request.url)).query).items()}


# ----- OAuth -----


def test_authorization_url_requests_offline_access() -> None:
    conn, _ = make(redirect_uri="https://ocm.test/cb")
    url = conn.authorization_url("state-1", code_challenge="chal")
    query = parse_qs(urlsplit(url).query)
    assert url.startswith("https://accounts.google.com/o/oauth2/v2/auth?")
    assert query["access_type"] == ["offline"]
    assert query["redirect_uri"] == ["https://ocm.test/cb"]
    assert query["code_challenge_method"] == ["S256"]
    assert query["state"] == ["state-1"]


def test_authorize_exchanges_code_and_refresh_keeps_refresh_token() -> None:
    conn, api = make(tokens=None)
    ctx = AuthContext(
        "t1",
        "c1",
        redirect_uri="https://ocm.test/cb",
        authorization_code="code-1",
        params={"code_verifier": "ver"},
    )
    tokens = run(lambda: conn.authorize(ctx))
    assert api.token_form[0] == {
        "grant_type": "authorization_code",
        "code": "code-1",
        "redirect_uri": "https://ocm.test/cb",
        "client_id": "cid",
        "client_secret": "csecret",
        "code_verifier": "ver",
    }
    assert tokens.access_token == "at-1"
    assert tokens.refresh_token == "rt-1"
    assert tokens.expires_at == T0 + timedelta(hours=1)
    assert tokens.scopes == ("https://www.googleapis.com/auth/drive",)

    refreshed = run(lambda: conn.refresh(tokens))
    assert api.token_form[1]["grant_type"] == "refresh_token"
    assert refreshed.access_token == "at-2"
    assert refreshed.refresh_token == "rt-1"
    run(lambda: collect(conn.enumerate(Scope())))
    assert api.requests[-1].headers["Authorization"] == "Bearer at-2"


def test_refresh_failures_map_to_auth_refresh_or_transient() -> None:
    conn, api = make()
    tokens = TokenSet("at", "rt")
    api.token_status = 400
    with pytest.raises(AuthRefreshError):
        run(lambda: conn.refresh(tokens))
    api.token_status = 503
    with pytest.raises(TransientConnectorError):
        run(lambda: conn.refresh(tokens))
    with pytest.raises(AuthRefreshError):
        run(lambda: conn.refresh(TokenSet("at")))


def test_requests_without_tokens_raise_auth_expired() -> None:
    conn, _ = make(tokens=None)
    with pytest.raises(AuthExpiredError):
        run(lambda: collect(conn.enumerate(Scope())))


# ----- enumerate -----


def test_enumerate_my_drive_parent_first_with_pagination() -> None:
    conn, api = make(page_size=1)
    docs = api.folder("Docs")
    sub = api.folder("Sub", docs)
    a = api.add("a.txt", docs, data=b"hello")
    b = api.add("b.txt", sub, data=b"world")
    top = api.add("top.txt", data=b"x")

    items = run(lambda: collect(conn.enumerate(Scope())))

    assert [m.path for m in items] == [
        "/Docs",
        "/top.txt",
        "/Docs/Sub",
        "/Docs/a.txt",
        "/Docs/Sub/b.txt",
    ]
    by_id = {m.source_id: m for m in items}
    assert by_id[docs].type is ItemType.FOLDER and by_id[docs].parent_id is None
    assert by_id[sub].parent_id == docs
    assert by_id[b].parent_id == sub
    assert by_id[top].parent_id is None
    assert by_id[a].hash == hashlib.md5(b"hello").hexdigest()  # noqa: S324
    assert by_id[a].hash_algorithm == "md5"
    assert by_id[a].size == 5
    assert by_id[a].modified_at == T0
    assert by_id[a].owner == "alice@example.com"
    first = params_of(api.requests[0])
    assert first["supportsAllDrives"] == "true"
    assert first["includeItemsFromAllDrives"] == "true"
    assert first["corpora"] == "allDrives"
    assert "nextPageToken" in first["fields"] and "md5Checksum" in first["fields"]
    assert any("pageToken" in params_of(r) for r in api.requests)


def test_enumerate_shared_drive_uses_drive_corpora() -> None:
    conn, api = make(drive_id="sd1")
    api.files["sd1"] = {"id": "sd1", "name": "Team", "mimeType": FOLDER_MIME, "driveId": "sd1"}
    api.add("plan.txt", "sd1", data=b"p", drive_id="sd1")

    items = run(lambda: collect(conn.enumerate(Scope())))

    assert [(m.path, m.extra.get("drive_id")) for m in items] == [("/plan.txt", "sd1")]
    params = params_of(api.requests[0])
    assert params["corpora"] == "drive" and params["driveId"] == "sd1"
    assert conn.root == DestRef("sd1", "/")


def test_enumerate_root_ids_resolve_full_paths_and_filter_by_time() -> None:
    conn, api = make()
    docs = api.folder("Docs")
    sub = api.folder("Sub", docs)
    api.add("old.txt", sub, data=b"o")
    new = api.add("new.txt", sub, data=b"n")
    api.files[new]["modifiedTime"] = _iso(T0 + timedelta(days=2))

    items = run(lambda: collect(conn.enumerate(Scope((sub,), T0 + timedelta(days=1)))))

    assert [(m.path, m.parent_id) for m in items] == [
        ("/Docs/Sub", docs),
        ("/Docs/Sub/new.txt", sub),
    ]
    assert "modifiedTime >= '2024-01-03T03:04:05.000Z'" in params_of(api.requests[-1])["q"]


# ----- read and export -----


def test_read_streams_media_in_bounded_chunks() -> None:
    conn, api = make()
    data = bytes(range(256)) * 10
    file_id = api.add("f.bin", data=data)
    meta = run(lambda: collect(conn.enumerate(Scope())))[0]

    parts = run(lambda: collect(conn.read(meta, 100)))

    assert b"".join(parts) == data
    assert all(len(p) <= 100 for p in parts)
    request = api.requests[-1]
    assert request.url.path == f"/drive/v3/files/{file_id}"
    assert params_of(request)["alt"] == "media"


def test_read_refuses_native_documents() -> None:
    conn, _ = make()
    meta = ItemMeta("d1", "Doc", "/Doc", ItemType.FILE, mime_type=DOC)
    with pytest.raises(ConnectorError) as info:
        run(lambda: collect(conn.read(meta, 10)))
    assert info.value.code == "EXPORT_REQUIRED"


def test_export_uses_files_export_then_export_links_when_too_large() -> None:
    conn, api = make()
    doc = api.add("Doc", data=b"body", mime=DOC)
    meta = ItemMeta(doc, "Doc", "/Doc", ItemType.FILE, mime_type=DOC)

    assert b"".join(run(lambda: collect(conn.export(meta, DOCX, 4)))) == DOCX.encode() + b":body"

    api.export_limit = 2
    assert b"".join(run(lambda: collect(conn.export(meta, DOCX, 4)))) == b"LINK:body"
    assert api.requests[-1].url.host == "docs.google.com"


# ----- write -----


def file_meta(name: str, size: int = 0, mime: str | None = "text/plain") -> ItemMeta:
    return ItemMeta(
        "src-1",
        name,
        f"/{name}",
        ItemType.FILE,
        size=size,
        mime_type=mime,
        created_at=T0 - timedelta(days=3),
        modified_at=T0 - timedelta(days=1),
    )


def test_write_small_file_uses_multipart_and_sets_timestamps() -> None:
    conn, api = make()
    result = run(
        lambda: conn.write(conn.root, file_meta("a.txt"), chunks(b"he", b"llo"), WriteOptions())
    )

    upload = next(r for r in api.requests if r.url.path.startswith("/upload"))
    assert params_of(upload)["uploadType"] == "multipart"
    assert params_of(upload)["supportsAllDrives"] == "true"
    stored = api.files[result.ref.dest_id]
    assert stored["parents"] == [ROOT]
    assert stored["createdTime"] == "2023-12-30T03:04:05.000Z"
    assert stored["modifiedTime"] == "2024-01-01T03:04:05.000Z"
    assert api.content[result.ref.dest_id] == b"hello"
    assert result.action == "created"
    assert result.ref.path == "/a.txt"
    assert result.size == 5
    assert (result.hash, result.hash_algorithm) == (hashlib.md5(b"hello").hexdigest(), "md5")  # noqa: S324


def test_large_write_uses_resumable_chunks_and_resends_unpersisted_bytes() -> None:
    conn, api = make(upload_chunk_size=2 * UPLOAD_GRANULARITY, simple_upload_limit=1024)
    api.partial_first_chunk = True
    data = bytes(i % 251 for i in range(5 * UPLOAD_GRANULARITY + 100))
    pieces = [data[i : i + 70_000] for i in range(0, len(data), 70_000)]

    result = run(
        lambda: conn.write(conn.root, file_meta("big.bin"), chunks(*pieces), WriteOptions())
    )

    assert api.content[result.ref.dest_id] == data
    assert result.size == len(data)
    g = UPLOAD_GRANULARITY
    assert api.chunk_ranges == [
        f"bytes 0-{2 * g - 1}/*",  # server keeps only the first 256 KiB
        f"bytes {g}-{2 * g - 1}/*",  # the rest is resent
        f"bytes {2 * g}-{4 * g - 1}/*",
        f"bytes {4 * g}-{len(data) - 1}/{len(data)}",
    ]


def test_resumable_option_forces_a_session_even_for_empty_files() -> None:
    conn, api = make()
    result = run(
        lambda: conn.write(conn.root, file_meta("e.txt"), chunks(), WriteOptions(resumable=True))
    )
    assert api.chunk_ranges == ["bytes */0"]
    assert result.size == 0 and api.content[result.ref.dest_id] == b""


def test_conflict_policies() -> None:
    conn, api = make()
    existing = api.add("a.txt", data=b"old")
    prior_rev = api.revisions[existing][-1]["id"]

    skipped = run(
        lambda: conn.write(
            conn.root, file_meta("a.txt"), chunks(b"new"), WriteOptions(conflict="skip")
        )
    )
    assert (skipped.action, skipped.ref.dest_id, api.content[existing]) == (
        "skipped",
        existing,
        b"old",
    )

    over = run(lambda: conn.write(conn.root, file_meta("a.txt"), chunks(b"new"), WriteOptions()))
    assert over.action == "overwritten" and over.ref.dest_id == existing
    assert over.prior_version_id == prior_rev and api.kept_forever == [prior_rev]
    assert api.content[existing] == b"new"
    assert api.files[existing]["modifiedTime"] == "2024-01-01T03:04:05.000Z"

    both = run(
        lambda: conn.write(
            conn.root, file_meta("a.txt"), chunks(b"3rd"), WriteOptions(conflict="keep_both")
        )
    )
    assert both.action == "created" and both.ref.path == "/a (1).txt"
    assert api.content[existing] == b"new"


def test_folder_writes_merge_and_reject_content() -> None:
    conn, api = make()
    meta = ItemMeta("s", "Docs", "/Docs", ItemType.FOLDER, created_at=T0)
    created = run(lambda: conn.write(conn.root, meta, chunks(), WriteOptions()))
    assert created.action == "created"
    assert api.files[created.ref.dest_id]["mimeType"] == FOLDER_MIME
    again = run(lambda: conn.write(conn.root, meta, chunks(), WriteOptions()))
    assert (again.action, again.ref.dest_id) == ("skipped", created.ref.dest_id)
    with pytest.raises(ConnectorError) as info:
        run(lambda: conn.write(conn.root, meta, chunks(b"x"), WriteOptions()))
    assert info.value.code == "INVALID_REQUEST"


def test_native_import_uploads_office_bytes_as_google_type() -> None:
    conn, api = make()
    result = run(
        lambda: conn.write(
            conn.root, file_meta("Report", mime=DOC), chunks(b"docx-bytes"), WriteOptions()
        )
    )
    stored = api.files[result.ref.dest_id]
    assert stored["mimeType"] == DOC
    assert stored["upload_content_type"] == DOCX
    assert result.size == len(b"docx-bytes") and result.hash is None
    assert conn.supports(Capability.NATIVE_IMPORT)


# ----- permissions -----


def test_read_permissions_maps_types_inheritance_and_external() -> None:
    conn, api = make(org_domains=["example.com"])
    api.permissions["f1"] = [
        {"id": "1", "type": "user", "role": "owner", "emailAddress": "alice@example.com"},
        {
            "id": "2",
            "type": "group",
            "role": "reader",
            "emailAddress": "team@partner.org",
            "permissionDetails": [{"inherited": True}],
        },
        {"id": "3", "type": "domain", "role": "commenter", "domain": "example.com"},
        {"id": "4", "type": "anyone", "role": "reader"},
        {"id": "5", "type": "user", "role": "writer", "emailAddress": "x@y.z", "deleted": True},
    ]
    meta = ItemMeta("f1", "f", "/f", ItemType.FILE)
    assert run(lambda: conn.read_permissions(meta)) == [
        Permission("alice@example.com", "owner", "user"),
        Permission("team@partner.org", "reader", "group", external=True, inherited=True),
        Permission("example.com", "commenter", "domain"),
        Permission("anyone", "reader", "anyone"),
    ]


def test_write_permissions_suppresses_notifications_and_downgrades_owner() -> None:
    conn, api = make()
    perms = [
        Permission("bob@example.com", "writer"),
        Permission("carol@example.com", "owner"),
        Permission("example.com", "reader", "domain"),
        Permission("bad@example.com", "reader"),
    ]
    results = run(lambda: conn.write_permissions(DestRef("f1", "/f"), perms, notify=False))

    assert [(r.principal, r.role, r.outcome) for r in results] == [
        ("bob@example.com", "writer", "applied"),
        ("carol@example.com", "writer", "downgraded"),
        ("example.com", "reader", "applied"),
        ("bad@example.com", "reader", "failed"),
    ]
    assert all(r.applied_id for r in results[:3]) and not any(r.notification_sent for r in results)
    stored = api.permissions["f1"]
    assert [p["notify"] for p in stored] == ["false", "false", None]
    assert stored[2] == {
        "id": stored[2]["id"],
        "type": "domain",
        "role": "reader",
        "domain": "example.com",
        "notify": None,
    }


# ----- versions -----


def test_versions_list_prior_revisions_read_and_restore() -> None:
    conn, api = make()
    file_id = api.add("v.txt", data=b"v1")
    api._set_content(file_id, b"v2")
    api._set_content(file_id, b"v3")
    meta = next(m for m in run(lambda: collect(conn.enumerate(Scope()))) if m.source_id == file_id)

    versions = run(lambda: conn.list_versions(meta))
    assert [v.size for v in versions] == [2, 2]
    assert versions[0].hash == hashlib.md5(b"v1").hexdigest()  # noqa: S324
    assert (
        b"".join(run(lambda: collect(conn.read_version(meta, versions[0].version_id, 1)))) == b"v1"
    )

    run(lambda: conn.restore_version(DestRef(file_id, "/v.txt"), versions[0].version_id))
    assert api.content[file_id] == b"v1"
    native = ItemMeta("d", "Doc", "/Doc", ItemType.FILE, mime_type=DOC)
    assert run(lambda: conn.list_versions(native)) == []


# ----- changes -----


def test_changes_yield_entries_with_resumable_cursors() -> None:
    conn, api = make(page_size=2)
    docs = api.folder("Docs")
    a = api.add("a.txt", docs, data=b"a")
    api.files[a]["modifiedTime"] = _iso(T0 + timedelta(hours=1))
    api.changes = [
        {"changeType": "file", "fileId": docs, "file": api.public(docs)},
        {"changeType": "drive", "driveId": "sd1"},
        {"changeType": "file", "fileId": a, "file": api.public(a)},
        {"changeType": "file", "fileId": "gone", "removed": True},
    ]

    changes = run(lambda: collect(conn.changes(None)))

    assert [(c.kind, c.source_id) for c in changes] == [
        ("created", docs),
        ("modified", a),
        ("deleted", "gone"),
    ]
    assert changes[1].item is not None and changes[1].item.path == "/Docs/a.txt"
    assert changes[1].item.parent_id == docs
    assert changes[-1].cursor == "5"  # newStartPageToken
    resumed = run(lambda: collect(conn.changes(changes[1].cursor)))
    assert [c.source_id for c in resumed] == ["gone"]
    assert run(lambda: conn.start_cursor()) == "42"
    with pytest.raises(ConnectorError):
        run(lambda: collect(conn.changes("x:y")))


# ----- delete -----


def test_delete_trashes_by_default_and_refuses_the_root() -> None:
    conn, api = make()
    file_id = api.add("a.txt", data=b"a")
    run(lambda: conn.delete(DestRef(file_id, "/a.txt")))
    assert api.files[file_id]["trashed"] is True
    with pytest.raises(ConnectorError):
        run(lambda: conn.delete(conn.root))

    permanent, api2 = make(permanent_delete=True)
    other = api2.add("b.txt", data=b"b")
    run(lambda: permanent.delete(DestRef(other, "/b.txt")))
    assert other not in api2.files
    with pytest.raises(ItemNotFoundError):
        run(lambda: permanent.delete(DestRef(other, "/b.txt")))


# ----- errors, retries, TLS -----


@pytest.mark.parametrize(
    ("response", "error", "retry_after"),
    [
        (httpx.Response(429, headers={"Retry-After": "7"}), RateLimitedError, 7.0),
        (_error(403, "userRateLimitExceeded"), RateLimitedError, None),
        (_error(403, "rateLimitExceeded", {"Retry-After": "2"}), RateLimitedError, 2.0),
        (_error(500, "backendError"), TransientConnectorError, None),
        (httpx.Response(503), TransientConnectorError, None),
        (_error(401, "authError"), AuthExpiredError, None),
        (_error(404, "notFound"), ItemNotFoundError, None),
        (_error(403, "insufficientFilePermissions"), ConnectorError, None),
    ],
)
def test_http_errors_map_to_connector_errors(
    response: httpx.Response, error: type[ConnectorError], retry_after: float | None
) -> None:
    conn, api = make()
    api.faults.append(response)
    with pytest.raises(error) as info:
        run(lambda: collect(conn.enumerate(Scope())))
    assert type(info.value) is error
    if isinstance(info.value, RateLimitedError):
        assert info.value.retry_after == retry_after
    if type(info.value) is ConnectorError:
        assert info.value.code == "FORBIDDEN" and not info.value.retryable


def test_network_errors_are_transient() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("timeout", request=request)

    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    conn = GoogleDriveConnector(client_id="cid", tokens=TokenSet("at"), http=http)
    with pytest.raises(TransientConnectorError):
        run(lambda: collect(conn.enumerate(Scope())))


def test_parse_retry_after_accepts_seconds_and_http_dates() -> None:
    assert parse_retry_after("3", T0) == 3.0
    assert parse_retry_after("Tue, 02 Jan 2024 03:04:15 GMT", T0) == 10.0
    assert parse_retry_after("Tue, 02 Jan 2024 03:00:00 GMT", T0) == 0.0
    assert parse_retry_after("soon", T0) is None
    assert parse_retry_after(None, T0) is None


def test_client_refreshes_on_401_and_retries_rate_limits() -> None:
    conn, api = make()
    api.folder("Docs")
    api.faults += [_error(401, "authError"), httpx.Response(429, headers={"Retry-After": "4"})]
    slept: list[float] = []

    async def sleep(seconds: float) -> None:
        slept.append(seconds)

    client = ConnectorClient(
        conn,
        TokenSet("at-0", "rt-0", T0 + timedelta(hours=1)),
        ConnectorRef(uuid.uuid4(), uuid.uuid4()),
        clock=lambda: T0,
        sleep=sleep,
    )
    items = run(lambda: collect(client.enumerate(Scope())))
    assert [m.name for m in items] == ["Docs"]
    assert slept == [4.0]
    assert api.token_form[0]["grant_type"] == "refresh_token"
    assert api.requests[-1].headers["Authorization"] == "Bearer at-1"


def test_tls_minimum_is_1_2_and_limits_are_drive_limits() -> None:
    ctx = tls_context()
    assert ctx.minimum_version is ssl.TLSVersion.TLSv1_2
    assert ctx.verify_mode is ssl.CERT_REQUIRED and ctx.check_hostname
    conn, _ = make()
    limits = conn.limits()
    assert limits.simple_upload_limit == 5 * 1024 * 1024
    assert limits.max_file_size == 5 * 1024**4
    assert "/" in limits.invalid_chars


def test_upload_chunk_size_must_be_a_multiple_of_256_kib() -> None:
    with pytest.raises(ValueError, match="256 KiB"):
        GoogleDriveConnector(client_id="c", upload_chunk_size=1000)
