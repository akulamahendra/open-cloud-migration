"""A small in-process IMAP4rev1 server over TLS for the IMAP connector tests.

It speaks just enough of RFC 3501 for :class:`ocm.connectors.imap.ImapConnector`:
CAPABILITY, LOGIN, AUTHENTICATE XOAUTH2, LIST, SELECT/EXAMINE (with UIDVALIDITY), UID
SEARCH (ALL, ``UID n:*``, SINCE), UID FETCH (UID, FLAGS, INTERNALDATE, RFC822.SIZE,
``BODY.PEEK[HEADER.FIELDS (...)]`` and ``BODY.PEEK[]``), NOOP and LOGOUT. The certificate
is self-signed for 127.0.0.1 and generated per test; :func:`client_context` trusts it.
"""

from __future__ import annotations

import base64
import datetime as dt
import ipaddress
import re
import socket
import socketserver
import ssl
import threading
from dataclasses import dataclass, field
from email.parser import BytesHeaderParser
from pathlib import Path
from typing import Any

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

__all__ = ["FakeImapServer", "Message", "make_certificate"]


@dataclass
class Message:
    uid: int
    raw: bytes
    flags: tuple[str, ...] = ()
    internal_date: str = "01-Jan-2025 10:00:00 +0000"


@dataclass
class Folder:
    uidvalidity: int
    messages: list[Message] = field(default_factory=list)


def make_certificate(directory: Path) -> tuple[Path, Path]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "ocm-test-imap")])
    now = dt.datetime.now(dt.UTC)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(hours=1))
        .add_extension(
            x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = directory / "imap.crt", directory / "imap.key"
    cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    return cert_path, key_path


def client_context(cert: Path) -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=str(cert))
    ctx.minimum_version = ssl.TLSVersion.TLSv1_2
    return ctx


_TOKEN_RE = re.compile(rb'"((?:[^"\\]|\\.)*)"|(\S+)')


def _args(line: bytes) -> list[str]:
    out = []
    for quoted, bare in _TOKEN_RE.findall(line):
        out.append((quoted.replace(b'\\"', b'"') if quoted or not bare else bare).decode())
    return out


def _uid_set(spec: str, uids: list[int]) -> list[int]:
    out: set[int] = set()
    top = max(uids, default=0)
    for part in spec.split(","):
        if ":" in part:
            lo_raw, hi_raw = part.split(":")
            lo = top if lo_raw == "*" else int(lo_raw)
            hi = top if hi_raw == "*" else int(hi_raw)
            lo, hi = min(lo, hi), max(lo, hi)
            out.update(u for u in uids if lo <= u <= hi)
            if hi_raw == "*" and uids and not any(lo <= u <= hi for u in uids):
                out.add(top)  # RFC 3501: n:* always includes the highest UID
        else:
            out.update(u for u in uids if u == int(part))
    return sorted(out)


class FakeImapServer:
    def __init__(
        self,
        cert: Path | None,
        key: Path | None,
        *,
        user: str = "ann",
        password: str = "pw",  # noqa: S107
    ) -> None:
        self.user, self.password = user, password
        self.token: str | None = None
        self.folders: dict[str, Folder] = {}
        self.commands: list[str] = []
        self.lock = threading.Lock()
        context: ssl.SSLContext | None = None
        if cert is not None and key is not None:
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            context.minimum_version = ssl.TLSVersion.TLSv1_2
            context.load_cert_chain(str(cert), str(key))
        self.context = context
        server = self

        class Handler(socketserver.StreamRequestHandler):
            def setup(self) -> None:
                if server.context is not None:
                    self.request = server.context.wrap_socket(self.request, server_side=True)
                super().setup()

            def handle(self) -> None:
                server._session(self.rfile, self.wfile)

        self._server = socketserver.ThreadingTCPServer(("127.0.0.1", 0), Handler)
        self._server.daemon_threads = True
        self.port = self._server.server_address[1]
        self._thread = threading.Thread(target=self._server.serve_forever, daemon=True)

    def __enter__(self) -> FakeImapServer:
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._server.shutdown()
        self._server.server_close()

    def add(self, folder: str, uidvalidity: int, *messages: Message) -> None:
        with self.lock:
            entry = self.folders.setdefault(folder, Folder(uidvalidity))
            entry.uidvalidity = uidvalidity
            entry.messages.extend(messages)

    # ----- protocol -----

    def _session(self, reader: Any, writer: Any) -> None:

        def send(data: bytes) -> None:
            writer.write(data)
            writer.flush()

        send(b"* OK [CAPABILITY IMAP4rev1 AUTH=XOAUTH2] ocm test server ready\r\n")
        authed = False
        selected: Folder | None = None
        while True:
            try:
                line = reader.readline()
            except (OSError, ssl.SSLError):
                return
            if not line:
                return
            tag, _, rest = line.rstrip(b"\r\n").partition(b" ")
            command, _, args = rest.partition(b" ")
            cmd = command.upper().decode()
            self.commands.append(cmd + (" " + args.decode() if cmd in ("UID", "EXAMINE") else ""))
            t = tag
            if cmd == "CAPABILITY":
                send(b"* CAPABILITY IMAP4rev1 AUTH=XOAUTH2\r\n" + t + b" OK done\r\n")
            elif cmd == "LOGIN":
                user, password = _args(args)[:2]
                authed = (user, password) == (self.user, self.password)
                send(
                    t + (b" OK logged in\r\n" if authed else b" NO [AUTHENTICATIONFAILED] bad\r\n")
                )
            elif cmd == "AUTHENTICATE":
                send(b"+ \r\n")
                response = base64.b64decode(reader.readline().strip())
                expected = f"user={self.user}\x01auth=Bearer {self.token}\x01\x01".encode()
                authed = self.token is not None and response == expected
                send(t + (b" OK authenticated\r\n" if authed else b" NO bad token\r\n"))
            elif cmd == "NOOP":
                send(t + b" OK noop\r\n")
            elif cmd == "LOGOUT":
                send(b"* BYE bye\r\n" + t + b" OK logout\r\n")
                return
            elif not authed:
                send(t + b" BAD not authenticated\r\n")
            elif cmd == "LIST":
                out = b"".join(
                    b'* LIST (\\HasNoChildren) "/" "' + name.encode() + b'"\r\n'
                    for name in self.folders
                )
                send(out + t + b" OK list\r\n")
            elif cmd in ("SELECT", "EXAMINE"):
                name = _args(args)[0]
                selected = self.folders.get(name)
                if selected is None:
                    send(t + b" NO no such folder\r\n")
                    continue
                send(
                    f"* {len(selected.messages)} EXISTS\r\n".encode()
                    + f"* OK [UIDVALIDITY {selected.uidvalidity}] ok\r\n".encode()
                    + t
                    + b" OK [READ-ONLY] done\r\n"
                )
            elif cmd == "UID" and selected is not None:
                send(self._uid(t, args, selected))
            else:
                send(t + b" BAD unsupported\r\n")

    def _uid(self, tag: bytes, args: bytes, folder: Folder) -> bytes:
        sub, _, rest = args.partition(b" ")
        uids = [m.uid for m in folder.messages]
        if sub.upper() == b"SEARCH":
            words = rest.decode().split()
            if words[0].upper() == "UID":
                found = _uid_set(words[1], uids)
            elif words[0].upper() == "SINCE":
                since = dt.datetime.strptime(words[1], "%d-%b-%Y").date()
                found = [
                    m.uid
                    for m in folder.messages
                    if dt.datetime.strptime(m.internal_date, "%d-%b-%Y %H:%M:%S %z").date() >= since
                ]
            else:
                found = uids
            return (
                b"* SEARCH "
                + " ".join(map(str, found)).encode()
                + b"\r\n"
                + tag
                + b" OK search\r\n"
            )
        if sub.upper() == b"FETCH":
            spec, _, items = rest.partition(b" ")
            wanted = set(_uid_set(spec.decode(), uids))
            out = b""
            for seq, message in enumerate(folder.messages, start=1):
                if message.uid not in wanted:
                    continue
                if b"HEADER.FIELDS" in items.upper():
                    headers = BytesHeaderParser().parsebytes(message.raw)
                    body = (
                        b"".join(
                            f"{k}: {headers[k]}\r\n".encode()
                            for k in ("Message-ID", "From", "To", "Cc", "Date")
                            if headers[k] is not None
                        )
                        + b"\r\n"
                    )
                    flags = " ".join(message.flags)
                    out += (
                        (
                            f"* {seq} FETCH (UID {message.uid} FLAGS ({flags}) INTERNALDATE "
                            f'"{message.internal_date}" RFC822.SIZE {len(message.raw)} '
                            f"BODY[HEADER.FIELDS (MESSAGE-ID FROM TO CC DATE)] {{{len(body)}}}\r\n"
                        ).encode()
                        + body
                        + b")\r\n"
                    )
                else:
                    out += (
                        f"* {seq} FETCH (UID {message.uid} BODY[] ".encode()
                        + f"{{{len(message.raw)}}}\r\n".encode()
                        + message.raw
                        + b")\r\n"
                    )
            return out + tag + b" OK fetch\r\n"
        return tag + b" BAD unsupported UID command\r\n"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
