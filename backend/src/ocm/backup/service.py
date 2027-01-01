"""Create, list, prune, and restore encrypted PostgreSQL backups (Req 14.4, 27.7, 27.8).

``create_backup`` streams ``pg_dump --format=custom`` through
:func:`~ocm.backup.stream.encrypt_stream` into a hidden ``.partial`` file in the backup
directory, then renames it into place and writes its JSON manifest the same way. The
plaintext dump only ever exists in the pipe and in memory, one chunk at a time.

``restore_backup`` checks the manifest digest, authenticates the whole file, and only then
decrypts it again into ``pg_restore --single-transaction``, so a damaged backup never
reaches the database and a failed restore rolls back.

The process runner is injectable (:class:`ProcessRunner`) so tests replace ``pg_dump`` and
``pg_restore``. Child processes get libpq ``PG*`` variables for the connection, including
``PGPASSWORD``; the password is never on a command line, and ``OCM_*`` variables (which
can hold the KEK) are not passed on.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import IO, Any, Final, Protocol

import structlog
from sqlalchemy.engine import make_url

from ocm.backup.retention import plan_retention
from ocm.backup.stream import (
    DEFAULT_CHUNK_SIZE,
    BackupFormatError,
    decrypt_stream,
    encrypt_stream,
)

log = structlog.get_logger(__name__)

MANIFEST_FORMAT: Final = "ocm-backup/1"
DATA_SUFFIX: Final = ".ocmbak"
MANIFEST_SUFFIX: Final = ".json"
PARTIAL_SUFFIX: Final = ".partial"
BACKUP_ID_RE: Final = re.compile(r"^\d{8}T\d{6}Z-[0-9a-f]{6}$")
_STDERR_LIMIT: Final = 4096
_PG_QUERY_ENV: Final = {
    "sslmode": "PGSSLMODE",
    "sslrootcert": "PGSSLROOTCERT",
    "sslcert": "PGSSLCERT",
    "sslkey": "PGSSLKEY",
    "connect_timeout": "PGCONNECT_TIMEOUT",
    "host": "PGHOST",
}


class BackupError(Exception):
    """A backup or restore failed. Messages never contain secrets or dump contents."""


class BackupNotFoundError(BackupError):
    pass


class Process(Protocol):
    """The part of :class:`subprocess.Popen` the backup code uses."""

    @property
    def stdin(self) -> IO[bytes] | None: ...

    @property
    def stdout(self) -> IO[bytes] | None: ...

    @property
    def stderr(self) -> IO[bytes] | None: ...

    def wait(self, timeout: float | None = None) -> int: ...

    def kill(self) -> None: ...


class ProcessRunner(Protocol):
    def __call__(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str],
        stdin: int | None,
        stdout: int | None,
        stderr: int | None,
    ) -> Process: ...


def popen_runner(
    args: Sequence[str],
    *,
    env: Mapping[str, str],
    stdin: int | None,
    stdout: int | None,
    stderr: int | None,
) -> Process:
    """Default runner: a real child process (no shell)."""
    return subprocess.Popen(  # noqa: S603 - fixed argv, no shell
        list(args), env=dict(env), stdin=stdin, stdout=stdout, stderr=stderr
    )


@dataclass(frozen=True, slots=True)
class BackupInfo:
    id: str
    created_at: datetime
    size: int  # encrypted file size in bytes
    sha256: str  # of the encrypted file
    data_file: str

    def to_manifest(self) -> dict[str, Any]:
        return {
            "format": MANIFEST_FORMAT,
            "id": self.id,
            "created_at": self.created_at.isoformat(),
            "data_file": self.data_file,
            "size": self.size,
            "sha256": self.sha256,
            "cipher": "AES-256-GCM, chunked",
            "kdf": "HKDF-SHA256 from the Credential_Store KEK",
            "dump": "pg_dump --format=custom",
        }

    @classmethod
    def from_manifest(cls, data: Mapping[str, Any]) -> BackupInfo:
        if data.get("format") != MANIFEST_FORMAT:
            raise ValueError("unsupported manifest format")
        backup_id = str(data["id"])
        if not BACKUP_ID_RE.fullmatch(backup_id):
            raise ValueError("invalid backup id")
        created_at = datetime.fromisoformat(str(data["created_at"]))
        if created_at.tzinfo is None:
            raise ValueError("created_at has no time zone")
        data_file = str(data["data_file"])
        if data_file != backup_id + DATA_SUFFIX:
            raise ValueError("unexpected data file name")
        return cls(
            id=backup_id,
            created_at=created_at,
            size=int(data["size"]),
            sha256=str(data["sha256"]),
            data_file=data_file,
        )


def new_backup_id(now: datetime) -> str:
    """Sortable id: UTC timestamp plus a random suffix, e.g. ``20260101T030000Z-1a2b3c``."""
    return now.astimezone(UTC).strftime("%Y%m%dT%H%M%SZ") + "-" + secrets.token_hex(3)


def pg_environment(database_url: str, base: Mapping[str, str] | None = None) -> dict[str, str]:
    """libpq environment for ``database_url``; drops ``OCM_*`` and inherited ``PG*``."""
    source = os.environ if base is None else base
    env = {
        key: value for key, value in source.items() if not key.upper().startswith(("OCM_", "PG"))
    }
    url = make_url(database_url)
    if url.host:
        env["PGHOST"] = url.host
    if url.port:
        env["PGPORT"] = str(url.port)
    if url.username:
        env["PGUSER"] = url.username
    if url.password is not None:
        env["PGPASSWORD"] = str(url.password)
    if url.database:
        env["PGDATABASE"] = url.database
    for key, name in _PG_QUERY_ENV.items():
        value = url.query.get(key)
        if isinstance(value, str):
            env[name] = value
    return env


class _StderrDrain:
    """Read a child's stderr on a thread (so the pipe never fills); keep the tail."""

    def __init__(self, stream: IO[bytes] | None) -> None:
        self._tail = b""
        self._thread: threading.Thread | None = None
        if stream is not None:
            self._thread = threading.Thread(target=self._run, args=(stream,), daemon=True)
            self._thread.start()

    def _run(self, stream: IO[bytes]) -> None:
        with contextlib.suppress(OSError, ValueError):
            for line in iter(lambda: stream.read(4096), b""):
                self._tail = (self._tail + line)[-_STDERR_LIMIT:]

    def text(self) -> str:
        if self._thread is not None:
            self._thread.join(timeout=10)
        return self._tail.decode("utf-8", "replace").strip()


class _HashingWriter:
    def __init__(self, file: IO[bytes]) -> None:
        self._file = file
        self.sha256 = hashlib.sha256()
        self.size = 0

    def write(self, data: bytes) -> int:
        self._file.write(data)
        self.sha256.update(data)
        self.size += len(data)
        return len(data)


class _HashingReader:
    def __init__(self, file: IO[bytes]) -> None:
        self._file = file
        self.sha256 = hashlib.sha256()
        self.size = 0

    def read(self, size: int = -1) -> bytes:
        data = self._file.read(size)
        self.sha256.update(data)
        self.size += len(data)
        return data


def _ensure_dir(path: Path) -> None:
    path.mkdir(mode=0o700, parents=True, exist_ok=True)


def _fsync_dir(path: Path) -> None:
    if sys.platform == "win32":  # directories cannot be opened for fsync on Windows
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _open_exclusive(path: Path) -> IO[bytes]:
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    return os.fdopen(os.open(path, flags, 0o600), "wb")


def _write_atomic(path: Path, data: bytes) -> None:
    partial = path.with_name(f".{path.name}{PARTIAL_SUFFIX}")
    try:
        with _open_exclusive(partial) as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(partial, path)
    except BaseException:
        partial.unlink(missing_ok=True)
        raise


def _stop(process: Process) -> None:
    with contextlib.suppress(OSError):
        process.kill()
    with contextlib.suppress(OSError, subprocess.TimeoutExpired):
        process.wait(timeout=30)


def create_backup(
    backup_dir: Path,
    kek: bytes,
    database_url: str,
    *,
    runner: ProcessRunner = popen_runner,
    pg_dump: str = "pg_dump",
    now: Callable[[], datetime] = lambda: datetime.now(UTC),
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> BackupInfo:
    """Dump the database, encrypt it, and store it with a manifest; return its info."""
    _ensure_dir(backup_dir)
    created_at = now().astimezone(UTC)
    backup_id = new_backup_id(created_at)
    data_name = backup_id + DATA_SUFFIX
    partial = backup_dir / f".{data_name}{PARTIAL_SUFFIX}"
    args = [pg_dump, "--format=custom", "--no-password"]

    process = runner(
        args,
        env=pg_environment(database_url),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    stderr = _StderrDrain(process.stderr)
    finished = False
    try:
        if process.stdout is None:
            raise BackupError("pg_dump has no stdout pipe")
        with _open_exclusive(partial) as handle:
            writer = _HashingWriter(handle)
            encrypt_stream(kek, backup_id, process.stdout, writer, chunk_size=chunk_size)
            returncode = process.wait()
            finished = True
            if returncode != 0:
                raise BackupError(f"pg_dump exited with {returncode}: {stderr.text()}")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(partial, backup_dir / data_name)
        info = BackupInfo(
            id=backup_id,
            created_at=created_at,
            size=writer.size,
            sha256=writer.sha256.hexdigest(),
            data_file=data_name,
        )
        manifest = json.dumps(info.to_manifest(), indent=2).encode("utf-8")
        _write_atomic(backup_dir / (backup_id + MANIFEST_SUFFIX), manifest)
        _fsync_dir(backup_dir)
    except BaseException:
        if not finished:
            _stop(process)
        partial.unlink(missing_ok=True)
        (backup_dir / data_name).unlink(missing_ok=True)
        raise
    log.info("backup_created", backup_id=backup_id, size=info.size)
    return info


def list_backups(backup_dir: Path) -> list[BackupInfo]:
    """Backups with a valid manifest, newest first. Unreadable manifests are skipped."""
    if not backup_dir.is_dir():
        return []
    found: list[BackupInfo] = []
    for path in backup_dir.glob("*" + MANIFEST_SUFFIX):
        try:
            info = BackupInfo.from_manifest(json.loads(path.read_text(encoding="utf-8")))
        except (OSError, ValueError, KeyError, TypeError):
            log.warning("backup_manifest_invalid", file=path.name)
            continue
        if path.name == info.id + MANIFEST_SUFFIX:
            found.append(info)
    return list(plan_retention(found, len(found)).kept)


def prune_backups(backup_dir: Path, keep: int) -> list[BackupInfo]:
    """Delete all but the newest ``keep`` backups; return the deleted ones."""
    plan = plan_retention(list_backups(backup_dir), keep)
    for info in plan.pruned:
        # Manifest first: a backup without a manifest is no longer listed or restorable.
        (backup_dir / (info.id + MANIFEST_SUFFIX)).unlink(missing_ok=True)
        (backup_dir / info.data_file).unlink(missing_ok=True)
        log.info("backup_pruned", backup_id=info.id)
    return list(plan.pruned)


def get_backup(backup_dir: Path, backup_id: str) -> BackupInfo:
    if not BACKUP_ID_RE.fullmatch(backup_id):
        raise BackupNotFoundError(f"invalid backup id {backup_id!r}")
    path = backup_dir / (backup_id + MANIFEST_SUFFIX)
    try:
        info = BackupInfo.from_manifest(json.loads(path.read_text(encoding="utf-8")))
    except FileNotFoundError:
        raise BackupNotFoundError(f"backup {backup_id} not found in {backup_dir}") from None
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise BackupError(f"manifest of backup {backup_id} is invalid: {exc}") from None
    if info.id != backup_id:
        raise BackupError(f"manifest of backup {backup_id} names another backup")
    return info


def verify_backup(backup_dir: Path, info: BackupInfo, kek: bytes) -> None:
    """Check the manifest size and digest, and authenticate every record."""
    path = backup_dir / info.data_file
    try:
        with path.open("rb") as handle:
            reader = _HashingReader(handle)
            decrypt_stream(kek, reader, None, expected_id=info.id)
    except FileNotFoundError:
        raise BackupNotFoundError(f"data file of backup {info.id} is missing") from None
    except BackupFormatError as exc:
        raise BackupError(f"backup {info.id} cannot be restored: {exc}") from None
    if reader.size != info.size or reader.sha256.hexdigest() != info.sha256:
        raise BackupError(f"backup {info.id} does not match its manifest digest")


def restore_backup(
    backup_dir: Path,
    backup_id: str,
    kek: bytes,
    database_url: str,
    *,
    runner: ProcessRunner = popen_runner,
    pg_restore: str = "pg_restore",
) -> BackupInfo:
    """Verify backup ``backup_id``, then replace the database contents with it.

    Objects in the backup are dropped and recreated (``--clean --if-exists``) in one
    transaction, so on any error the database is left as it was.
    """
    info = get_backup(backup_dir, backup_id)
    verify_backup(backup_dir, info, kek)
    env = pg_environment(database_url)
    args = [
        pg_restore,
        "--no-password",
        "--clean",
        "--if-exists",
        "--no-owner",
        "--single-transaction",
        "--exit-on-error",
        f"--dbname={env.get('PGDATABASE', '')}",
    ]
    process = runner(
        args, env=env, stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE
    )
    stderr = _StderrDrain(process.stderr)
    stdin = process.stdin
    if stdin is None:
        _stop(process)
        raise BackupError("pg_restore has no stdin pipe")
    broken_pipe = False
    try:
        with (backup_dir / info.data_file).open("rb") as handle:
            decrypt_stream(kek, handle, stdin, expected_id=info.id)
    except BrokenPipeError:
        broken_pipe = True  # pg_restore exited early; its exit code and stderr say why
    except BaseException:
        # Kill before closing stdin: EOF on a partial stream must never be committed.
        _stop(process)
        raise
    finally:
        with contextlib.suppress(OSError):
            stdin.close()
    returncode = process.wait()
    if returncode != 0 or broken_pipe:
        raise BackupError(f"pg_restore exited with {returncode}: {stderr.text()}")
    log.info("backup_restored", backup_id=backup_id)
    return info
