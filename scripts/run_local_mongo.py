"""Run the change-stream integration test on a disposable loopback-only TLS replica set."""

from __future__ import annotations

import datetime as dt
import ipaddress
import os
import socket
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from pymongo import MongoClient


def run(exe: Path, root: Path) -> int:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
    now = dt.datetime.now(dt.UTC)
    issuer = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "OCM local test CA")])
    authority = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(issuer)
        .issuer_name(issuer)
        .public_key(authority.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(hours=2))
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(authority, hashes.SHA256())
    )
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(issuer)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=1))
        .not_valid_after(now + dt.timedelta(hours=1))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.SubjectAlternativeName(
                [x509.DNSName("localhost"), x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]
            ),
            critical=False,
        )
        .sign(authority, hashes.SHA256())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM)
    ca = root / "ca.pem"
    ca.write_bytes(ca_cert.public_bytes(serialization.Encoding.PEM))
    server = root / "server.pem"
    server.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
        + pem
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    args = [
        str(exe),
        "--dbpath",
        str(root),
        "--port",
        str(port),
        "--bind_ip",
        "127.0.0.1",
        "--replSet",
        "test",
        "--tlsMode",
        "requireTLS",
        "--tlsCAFile",
        str(ca),
        "--tlsCertificateKeyFile",
        str(server),
        "--tlsAllowConnectionsWithoutCertificates",
        "--logpath",
        str(root / "mongo.log"),
    ]
    proc = subprocess.Popen(args, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    try:
        url = f"mongodb://127.0.0.1:{port}/?" + urlencode(
            {"tls": "true", "tlsCAFile": str(ca), "directConnection": "true"}
        )
        with MongoClient[dict[str, Any]](url, serverSelectionTimeoutMS=10000) as client:
            client.admin.command(
                "replSetInitiate",
                {"_id": "test", "members": [{"_id": 0, "host": f"localhost:{port}"}]},
            )
            for _ in range(100):
                if client.admin.command("hello").get("isWritablePrimary"):
                    break
                time.sleep(0.2)
            return subprocess.call(
                [sys.executable, "-m", "pytest", "-q", "tests/test_live_mongo.py", "--tb=short"],
                cwd=Path(__file__).resolve().parents[1] / "backend",
                env={**os.environ, "OCM_TEST_MONGO_LOCAL": url},
            )
    finally:
        if proc.poll() is not None and (root / "mongo.log").exists():
            print((root / "mongo.log").read_text()[-2000:])
        proc.terminate()
        proc.wait(timeout=20)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as directory:
        sys.exit(run(Path(sys.argv[1]).resolve(strict=True), Path(directory)))
