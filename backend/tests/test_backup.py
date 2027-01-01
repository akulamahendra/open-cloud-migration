"""Encrypted backups, pruning, and restore (Req 14.4, 27.7, 27.8).

``pg_dump`` and ``pg_restore`` are replaced through the injected process runner: either an
in-memory fake, or a real child Python process so the pipe handling is exercised.
"""

from __future__ import annotations

import io
import json
import os
import sys
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import IO

import pytest
import yaml

from ocm.backup.__main__ import main as backup_main
from ocm.backup.retention import plan_retention, select_backups_to_prune
from ocm.backup.schedule import BACKUP_QUEUE, BACKUP_TASK, parse_crontab
from ocm.backup.service import (
    BackupError,
    BackupInfo,
    BackupNotFoundError,
    Process,
    create_backup,
    get_backup,
    list_backups,
    pg_environment,
    popen_runner,
    prune_backups,
    restore_backup,
)
from ocm.backup.stream import BackupFormatError, decrypt_stream, encrypt_stream
from ocm.config import Settings

KEK = bytes(range(32))
OTHER_KEK = bytes(range(1, 33))
DB_URL = "postgresql+psycopg://ocm:s3cret-pw@db.internal:5433/ocmdb?sslmode=require"
DUMP = b"PGDMP" + os.urandom(3000) + b"PLAINTEXT-MARKER" + os.urandom(3000)
DEPLOY = Path(__file__).resolve().parents[2] / "deploy"


# -- fakes ------------------------------------------------------------------


class _Sink(io.BytesIO):
    """stdin of a fake pg_restore; keeps what was written after close()."""

    captured = b""

    def close(self) -> None:
        if not self.closed:
            self.captured = self.getvalue()
        super().close()


class FakeProcess:
    def __init__(self, stdout: bytes = b"", stderr: bytes = b"", returncode: int = 0) -> None:
        self._stdin = _Sink()
        self._stdout = io.BytesIO(stdout)
        self._stderr = io.BytesIO(stderr)
        self.returncode = returncode
        self.killed = False

    @property
    def stdin(self) -> IO[bytes] | None:
        return self._stdin

    @property
    def stdout(self) -> IO[bytes] | None:
        return self._stdout

    @property
    def stderr(self) -> IO[bytes] | None:
        return self._stderr

    def wait(self, timeout: float | None = None) -> int:
        return self.returncode

    def kill(self) -> None:
        self.killed = True


class FakeRunner:
    def __init__(self, process: FakeProcess) -> None:
        self.process = process
        self.calls: list[tuple[list[str], dict[str, str]]] = []

    def __call__(
        self,
        args: Sequence[str],
        *,
        env: Mapping[str, str],
        stdin: int | None,
        stdout: int | None,
        stderr: int | None,
    ) -> Process:
        self.calls.append((list(args), dict(env)))
        return self.process


def _python_runner(script: str, *script_args: str) -> FakeRunner:
    """Runner that starts a real Python child running ``script`` instead of the pg tool."""

    class Runner(FakeRunner):
        def __call__(
            self,
            args: Sequence[str],
            *,
            env: Mapping[str, str],
            stdin: int | None,
            stdout: int | None,
            stderr: int | None,
        ) -> Process:
            self.calls.append((list(args), dict(env)))
            argv = [sys.executable, "-c", script, *script_args]
            return popen_runner(argv, env=env, stdin=stdin, stdout=stdout, stderr=stderr)

    return Runner(FakeProcess())


def _backup(tmp_path: Path, at: datetime | None = None) -> BackupInfo:
    runner = FakeRunner(FakeProcess(stdout=DUMP))
    if at is None:
        return create_backup(tmp_path, KEK, DB_URL, runner=runner)
    return create_backup(tmp_path, KEK, DB_URL, runner=runner, now=lambda: at)


# -- stream format ----------------------------------------------------------


@pytest.mark.parametrize("size", [0, 1, 63, 64, 65, 64 * 5, 1000])
def test_stream_round_trips_any_length(size: int) -> None:
    data = os.urandom(size)
    sealed = io.BytesIO()
    assert encrypt_stream(KEK, "b1", io.BytesIO(data), sealed, chunk_size=64) == size
    out = io.BytesIO()
    assert decrypt_stream(KEK, io.BytesIO(sealed.getvalue()), out, expected_id="b1") == size
    assert out.getvalue() == data


def _sealed(data: bytes = DUMP, chunk_size: int = 512) -> bytes:
    sink = io.BytesIO()
    encrypt_stream(KEK, "b1", io.BytesIO(data), sink, chunk_size=chunk_size)
    return sink.getvalue()


def test_stream_contains_no_plaintext() -> None:
    assert b"PLAINTEXT-MARKER" not in _sealed()


@pytest.mark.parametrize(
    "mutate",
    [
        lambda b: b[:-1],  # truncated final record
        lambda b: b[: len(b) // 2],  # truncated mid-stream
        lambda b: b[:20] + bytes([b[20] ^ 1]) + b[21:],  # header (salt) changed
        lambda b: b[:-5] + bytes([b[-5] ^ 1]) + b[-4:],  # ciphertext changed
        lambda b: b + b"x",  # trailing data
        lambda b: b"NOTABACKUP" + b[10:],  # magic
    ],
    ids=["trunc-end", "trunc-mid", "header", "ciphertext", "trailing", "magic"],
)
def test_stream_rejects_tampering(mutate: Callable[[bytes], bytes]) -> None:
    damaged = mutate(_sealed())
    with pytest.raises(BackupFormatError):
        decrypt_stream(KEK, io.BytesIO(damaged), None)


def test_stream_rejects_wrong_kek_and_wrong_id() -> None:
    sealed = _sealed()
    with pytest.raises(BackupFormatError, match="authentication"):
        decrypt_stream(OTHER_KEK, io.BytesIO(sealed), None)
    with pytest.raises(BackupFormatError, match="different backup id"):
        decrypt_stream(KEK, io.BytesIO(sealed), None, expected_id="b2")


def test_stream_rejects_dropped_final_record() -> None:
    # Two full 512-byte records plus a short final one; cut after the second record.
    sealed = _sealed(os.urandom(1100))
    header_len = 8 + 32 + 4 + 1 + 2
    record_len = 5 + 512 + 16
    with pytest.raises(BackupFormatError, match="truncated"):
        decrypt_stream(KEK, io.BytesIO(sealed[: header_len + 2 * record_len]), None)


# -- retention --------------------------------------------------------------


def test_plan_retention_keeps_newest_n() -> None:
    base = datetime(2026, 1, 1, tzinfo=UTC)
    backups = [
        BackupInfo(f"2026010{i}T000000Z-00000{i}", base + timedelta(days=i), 1, "", "")
        for i in (3, 1, 4, 2, 5)
    ]
    plan = plan_retention(backups, 3)
    assert [b.created_at.day for b in plan.kept] == [6, 5, 4]
    assert [b.created_at.day for b in plan.pruned] == [3, 2]
    assert select_backups_to_prune(backups, 10) == []
    with pytest.raises(ValueError):
        plan_retention(backups, -1)


# -- create / list / prune --------------------------------------------------


def test_create_backup_writes_encrypted_file_and_manifest(tmp_path: Path) -> None:
    runner = FakeRunner(FakeProcess(stdout=DUMP))
    info = create_backup(tmp_path, KEK, DB_URL, runner=runner, chunk_size=1024)

    assert sorted(p.name for p in tmp_path.iterdir()) == sorted(
        [info.id + ".ocmbak", info.id + ".json"]
    )
    data = (tmp_path / info.data_file).read_bytes()
    assert b"PLAINTEXT-MARKER" not in data and b"PGDMP" not in data
    assert info.size == len(data)
    manifest = json.loads((tmp_path / (info.id + ".json")).read_text(encoding="utf-8"))
    assert manifest["id"] == info.id and manifest["sha256"] == info.sha256
    out = io.BytesIO()
    decrypt_stream(KEK, io.BytesIO(data), out, expected_id=info.id)
    assert out.getvalue() == DUMP

    ((args, env),) = runner.calls
    assert args[:2] == ["pg_dump", "--format=custom"]
    assert "s3cret-pw" not in " ".join(args)
    assert env["PGPASSWORD"] == "s3cret-pw"
    assert (env["PGHOST"], env["PGPORT"], env["PGUSER"]) == ("db.internal", "5433", "ocm")
    assert (env["PGDATABASE"], env["PGSSLMODE"]) == ("ocmdb", "require")


def test_pg_environment_drops_ocm_and_inherited_pg_variables() -> None:
    env = pg_environment(
        DB_URL, {"PATH": "/bin", "OCM_CREDENTIAL_KEK": "k", "PGPASSWORD": "old", "ocm_x": "y"}
    )
    assert env["PATH"] == "/bin"
    assert env["PGPASSWORD"] == "s3cret-pw"
    assert not any(key.upper().startswith("OCM_") for key in env)


def test_failed_pg_dump_leaves_no_files(tmp_path: Path) -> None:
    runner = FakeRunner(FakeProcess(stdout=b"partial", stderr=b"connection refused", returncode=1))
    with pytest.raises(BackupError, match="connection refused"):
        create_backup(tmp_path, KEK, DB_URL, runner=runner)
    assert list(tmp_path.iterdir()) == []


def test_backup_and_restore_through_real_pipes(tmp_path: Path) -> None:
    big = os.urandom(3 * 1024 * 1024 + 17)  # larger than any pipe buffer
    (tmp_path / "dump.bin").write_bytes(big)
    dump_script = (
        "import sys; sys.stderr.write('x' * 200000); "
        "sys.stdout.buffer.write(open(sys.argv[1], 'rb').read())"
    )
    backups = tmp_path / "backups"
    info = create_backup(
        backups, KEK, DB_URL, runner=_python_runner(dump_script, str(tmp_path / "dump.bin"))
    )
    restore_script = (
        "import sys; data = sys.stdin.buffer.read(); "
        "sys.exit(0 if data == open(sys.argv[1], 'rb').read() else 3)"
    )
    runner = _python_runner(restore_script, str(tmp_path / "dump.bin"))
    assert restore_backup(backups, info.id, KEK, DB_URL, runner=runner) == info
    ((args, _env),) = runner.calls
    assert args[0] == "pg_restore"
    assert {"--single-transaction", "--clean", "--if-exists", "--exit-on-error"} <= set(args)
    assert "--dbname=ocmdb" in args


def test_list_and_prune_keep_newest(tmp_path: Path) -> None:
    base = datetime(2026, 3, 1, 3, 0, tzinfo=UTC)
    made = [_backup(tmp_path, base + timedelta(days=i)) for i in range(5)]
    (tmp_path / "junk.json").write_text("{not json", encoding="utf-8")
    assert [b.id for b in list_backups(tmp_path)] == [b.id for b in reversed(made)]

    pruned = prune_backups(tmp_path, 2)
    assert {b.id for b in pruned} == {b.id for b in made[:3]}
    assert [b.id for b in list_backups(tmp_path)] == [made[4].id, made[3].id]
    remaining = {p.name for p in tmp_path.iterdir()}
    assert remaining == {
        "junk.json",
        *(f"{b.id}{suffix}" for b in made[3:] for suffix in (".ocmbak", ".json")),
    }


# -- restore ----------------------------------------------------------------


def test_restore_pipes_decrypted_dump_to_pg_restore(tmp_path: Path) -> None:
    info = _backup(tmp_path)
    process = FakeProcess()
    restore_backup(tmp_path, info.id, KEK, DB_URL, runner=FakeRunner(process))
    assert process._stdin.captured == DUMP
    assert not process.killed


def test_restore_refuses_tampered_or_unknown_backup_before_running_pg_restore(
    tmp_path: Path,
) -> None:
    info = _backup(tmp_path)
    runner = FakeRunner(FakeProcess())
    with pytest.raises(BackupNotFoundError):
        restore_backup(tmp_path, "../../etc/passwd", KEK, DB_URL, runner=runner)
    with pytest.raises(BackupNotFoundError):
        restore_backup(tmp_path, "20260101T000000Z-abcdef", KEK, DB_URL, runner=runner)
    with pytest.raises(BackupError, match="cannot be restored"):
        restore_backup(tmp_path, info.id, OTHER_KEK, DB_URL, runner=runner)

    path = tmp_path / info.data_file
    data = bytearray(path.read_bytes())
    data[-1] ^= 1
    path.write_bytes(bytes(data))
    with pytest.raises(BackupError):
        restore_backup(tmp_path, info.id, KEK, DB_URL, runner=runner)
    assert runner.calls == []


def test_restore_reports_pg_restore_failure(tmp_path: Path) -> None:
    info = _backup(tmp_path)
    runner = FakeRunner(FakeProcess(stderr=b"relation already exists", returncode=1))
    with pytest.raises(BackupError, match="relation already exists"):
        restore_backup(tmp_path, info.id, KEK, DB_URL, runner=runner)


def test_get_backup_rejects_manifest_for_another_id(tmp_path: Path) -> None:
    info = _backup(tmp_path)
    other = "20990101T000000Z-000000"
    (tmp_path / f"{other}.json").write_text(json.dumps(info.to_manifest()), encoding="utf-8")
    with pytest.raises(BackupError):
        get_backup(tmp_path, other)


# -- module CLI -------------------------------------------------------------


def _settings(tmp_path: Path) -> Settings:
    return Settings(
        backup_dir=tmp_path, database_url=DB_URL, backup_retain=2, secrets_dir=tmp_path / "s"
    )


def test_module_cli_create_list_restore(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    settings = _settings(tmp_path)
    runner = FakeRunner(FakeProcess(stdout=DUMP))
    for _ in range(3):
        runner.process = FakeProcess(stdout=DUMP)
        assert (
            backup_main(["create"], settings=settings, runner=runner, kek_loader=lambda: KEK) == 0
        )
    assert len(list_backups(tmp_path)) == 2  # pruned to backup_retain after each create
    capsys.readouterr()

    assert backup_main(["list", "--json"], settings=settings) == 0
    listed = json.loads(capsys.readouterr().out)
    newest = listed[0]["id"]

    assert backup_main(["restore", newest], settings=settings) == 2  # needs --yes
    restore = FakeProcess()
    code = backup_main(
        ["restore", newest, "--yes"],
        settings=settings,
        runner=FakeRunner(restore),
        kek_loader=lambda: KEK,
    )
    assert code == 0 and restore._stdin.captured == DUMP
    assert backup_main(["restore", "nope", "--yes"], settings=settings, kek_loader=lambda: KEK) == 1


# -- schedule and deployment ------------------------------------------------


def test_beat_schedules_daily_backup_on_its_own_queue() -> None:
    from ocm.celery_app import celery_app

    entry = celery_app.conf.beat_schedule["backup"]
    assert entry["task"] == BACKUP_TASK
    assert entry["options"]["queue"] == BACKUP_QUEUE
    assert entry["schedule"] == parse_crontab("0 3 * * *")
    # task_routes is (static routes, residency router); the router leaves backups alone.
    assert celery_app.conf.task_routes[0][BACKUP_TASK] == {"queue": BACKUP_QUEUE}
    route = celery_app.amqp.router.route({}, BACKUP_TASK, args=(), kwargs={})
    assert route["queue"].name == BACKUP_QUEUE
    assert "ocm.backup.tasks" in celery_app.conf.include  # imported when the worker starts
    import ocm.backup.tasks  # noqa: F401

    assert BACKUP_TASK in celery_app.tasks


def test_backup_settings_defaults_and_bad_cron() -> None:
    settings = Settings()
    assert settings.backup_retain == 7
    assert settings.backup_schedule == "0 3 * * *"
    with pytest.raises(ValueError):
        parse_crontab("0 3 * *")
    with pytest.raises(ValueError):
        Settings(backup_retain=0)


@pytest.mark.skipif(not DEPLOY.is_dir(), reason="deploy/ is not in this checkout")
def test_beat_runs_backups_with_a_backup_volume() -> None:
    compose = yaml.safe_load((DEPLOY / "compose" / "compose.yaml").read_text(encoding="utf-8"))
    beat = compose["services"]["beat"]
    assert {"--beat", f"--queues={BACKUP_QUEUE}", "--concurrency=1"} <= set(beat["command"])
    assert "backups:/var/lib/ocm/backups" in beat["volumes"]
    assert "backups" in compose["volumes"]
    for name in ("api", "worker"):
        assert not any("backups" in v for v in compose["services"][name]["volumes"])
    worker = (DEPLOY / "helm" / "ocm" / "templates" / "worker.yaml").read_text(encoding="utf-8")
    assert f"--queues={BACKUP_QUEUE}" in worker and "mountPath: /var/lib/ocm/backups" in worker
    dockerfile = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text(encoding="utf-8")
    assert "postgresql-client-${PG_MAJOR}" in dockerfile
