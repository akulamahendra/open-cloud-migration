"""Chunked, authenticated AES-256-GCM encryption of backup streams (Req 14.4).

File layout (all integers big-endian)::

    header  = MAGIC (8) | salt (32) | chunk_size (4) | id_len (1) | backup_id (ascii)
    record  = final (1) | length (4) | AES-GCM(ciphertext of `length` bytes + 16-byte tag)

* The key is ``HKDF-SHA256(KEK, salt, info="ocm/backup/v1" | 0x00 | backup_id)``. The salt
  is random per backup, so every backup has its own key and the per-key record counter
  is a safe GCM nonce (``0x00000000 | counter (8)``).
* Each record's AAD is ``header | counter (8) | final (1)``. Changing the header, swapping
  records between backups, reordering, or dropping records fails authentication, and a
  stream that ends without a ``final`` record is reported as truncated.
* Plaintext is processed ``chunk_size`` bytes at a time and never written anywhere but
  the caller's sink.
"""

from __future__ import annotations

import os
import struct
from typing import Final, Protocol

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

MAGIC: Final = b"OCMBAK\x00\x01"
SALT_SIZE: Final = 32
KEY_SIZE: Final = 32
TAG_SIZE: Final = 16
DEFAULT_CHUNK_SIZE: Final = 1 << 20  # 1 MiB
MAX_CHUNK_SIZE: Final = 16 << 20
MAX_ID_LEN: Final = 64
_HKDF_INFO: Final = b"ocm/backup/v1\x00"
_RECORD_HEADER: Final = struct.Struct(">BI")
_FIXED_HEADER: Final = struct.Struct(">8s32sIB")
_MAX_COUNTER: Final = (1 << 64) - 1


class BackupFormatError(Exception):
    """The encrypted stream is malformed, truncated, tampered with, or uses another key."""


class Readable(Protocol):
    def read(self, size: int = -1, /) -> bytes: ...


class Writable(Protocol):
    def write(self, data: bytes, /) -> int: ...


def derive_backup_key(kek: bytes, salt: bytes, backup_id: str) -> bytes:
    """Derive the per-backup AES-256 key from the KEK (HKDF-SHA256)."""
    if len(kek) != KEY_SIZE:
        raise ValueError(f"KEK must be {KEY_SIZE} bytes")
    hkdf = HKDF(
        algorithm=hashes.SHA256(),
        length=KEY_SIZE,
        salt=salt,
        info=_HKDF_INFO + backup_id.encode("ascii"),
    )
    return hkdf.derive(kek)


def _encode_header(salt: bytes, chunk_size: int, backup_id: str) -> bytes:
    raw_id = backup_id.encode("ascii")
    if not 0 < len(raw_id) <= MAX_ID_LEN:
        raise ValueError("backup id must be 1-64 ASCII characters")
    return _FIXED_HEADER.pack(MAGIC, salt, chunk_size, len(raw_id)) + raw_id


def _nonce(counter: int) -> bytes:
    return b"\x00\x00\x00\x00" + counter.to_bytes(8, "big")


def _aad(header: bytes, counter: int, final: bool) -> bytes:
    return header + counter.to_bytes(8, "big") + (b"\x01" if final else b"\x00")


def _read_exactly(source: Readable, size: int) -> bytes:
    """Read up to ``size`` bytes, looping over short reads (pipes); short only at EOF."""
    parts: list[bytes] = []
    remaining = size
    while remaining > 0:
        data = source.read(remaining)
        if not data:
            break
        parts.append(data)
        remaining -= len(data)
    return b"".join(parts)


def encrypt_stream(
    kek: bytes,
    backup_id: str,
    source: Readable,
    sink: Writable,
    *,
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> int:
    """Encrypt ``source`` until EOF into ``sink``; return the plaintext byte count."""
    if not 0 < chunk_size <= MAX_CHUNK_SIZE:
        raise ValueError(f"chunk_size must be 1..{MAX_CHUNK_SIZE}")
    salt = os.urandom(SALT_SIZE)
    header = _encode_header(salt, chunk_size, backup_id)
    aead = AESGCM(derive_backup_key(kek, salt, backup_id))
    sink.write(header)

    total = 0
    counter = 0
    chunk = _read_exactly(source, chunk_size)
    while True:
        # Look ahead one chunk so the last record carries the final flag.
        following = _read_exactly(source, chunk_size) if len(chunk) == chunk_size else b""
        final = not following
        sealed = aead.encrypt(_nonce(counter), chunk, _aad(header, counter, final))
        sink.write(_RECORD_HEADER.pack(1 if final else 0, len(chunk)))
        sink.write(sealed)
        total += len(chunk)
        if final:
            return total
        if counter == _MAX_COUNTER:  # unreachable in practice (16 EiB at 1 MiB chunks)
            raise ValueError("backup too large")
        counter += 1
        chunk = following


def read_header(source: Readable) -> tuple[bytes, bytes, int, str]:
    """Read and validate the header; return ``(header, salt, chunk_size, backup_id)``."""
    fixed = _read_exactly(source, _FIXED_HEADER.size)
    if len(fixed) != _FIXED_HEADER.size:
        raise BackupFormatError("backup file is too short")
    magic, salt, chunk_size, id_len = _FIXED_HEADER.unpack(fixed)
    if magic != MAGIC:
        raise BackupFormatError("not an OCM backup file or unsupported version")
    if not 0 < chunk_size <= MAX_CHUNK_SIZE or not 0 < id_len <= MAX_ID_LEN:
        raise BackupFormatError("backup header is malformed")
    raw_id = _read_exactly(source, id_len)
    if len(raw_id) != id_len:
        raise BackupFormatError("backup file is too short")
    try:
        backup_id = raw_id.decode("ascii")
    except UnicodeDecodeError:
        raise BackupFormatError("backup header is malformed") from None
    return fixed + raw_id, salt, chunk_size, backup_id


def decrypt_stream(
    kek: bytes,
    source: Readable,
    sink: Writable | None,
    *,
    expected_id: str | None = None,
) -> int:
    """Authenticate and decrypt ``source`` into ``sink``; return the plaintext byte count.

    With ``sink=None`` the stream is only verified. Each record is authenticated before
    its plaintext is written, but a failure in a later record happens after earlier
    records were written, so callers that must not act on partial data verify first.
    """
    header, salt, chunk_size, backup_id = read_header(source)
    if expected_id is not None and backup_id != expected_id:
        raise BackupFormatError("backup file belongs to a different backup id")
    aead = AESGCM(derive_backup_key(kek, salt, backup_id))

    total = 0
    counter = 0
    while True:
        record = _read_exactly(source, _RECORD_HEADER.size)
        if len(record) != _RECORD_HEADER.size:
            raise BackupFormatError("backup file is truncated")
        flag, length = _RECORD_HEADER.unpack(record)
        if flag not in (0, 1) or length > chunk_size or (flag == 0 and length != chunk_size):
            raise BackupFormatError("backup record is malformed")
        final = flag == 1
        sealed = _read_exactly(source, length + TAG_SIZE)
        if len(sealed) != length + TAG_SIZE:
            raise BackupFormatError("backup file is truncated")
        try:
            chunk = aead.decrypt(_nonce(counter), sealed, _aad(header, counter, final))
        except InvalidTag:
            raise BackupFormatError(
                "backup failed authentication (wrong KEK or modified file)"
            ) from None
        if sink is not None and chunk:
            sink.write(chunk)
        total += len(chunk)
        if final:
            if source.read(1):
                raise BackupFormatError("backup file has data after the final record")
            return total
        counter += 1
