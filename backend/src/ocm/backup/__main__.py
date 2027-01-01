"""``python -m ocm.backup``: create, list, prune, and restore encrypted backups.

Run inside the ``beat`` container, which mounts the backup volume and has the
PostgreSQL client tools::

    docker compose exec beat python -m ocm.backup list
    docker compose exec beat python -m ocm.backup restore <id> --yes
    kubectl exec deploy/ocm-beat -- python -m ocm.backup restore <id> --yes

The ``ocm backup`` CLI commands call :func:`main` when the backend is installed.
"""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Sequence
from typing import TextIO

from ocm.backup.service import (
    BackupError,
    BackupInfo,
    ProcessRunner,
    create_backup,
    list_backups,
    popen_runner,
    prune_backups,
    restore_backup,
)
from ocm.backup.stream import BackupFormatError
from ocm.config import Settings, get_settings
from ocm.credential_store import CredentialStoreError, load_kek


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m ocm.backup",
        description="Encrypted PostgreSQL backups (pg_dump + AES-256-GCM).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("create", help="take a backup now, then prune to OCM_BACKUP_RETAIN")
    listing = sub.add_parser("list", help="list backups, newest first")
    listing.add_argument("--json", action="store_true", help="print JSON")
    sub.add_parser("prune", help="delete all but the newest OCM_BACKUP_RETAIN backups")
    restore = sub.add_parser(
        "restore", help="replace the database contents with a backup (one transaction)"
    )
    restore.add_argument("backup_id", help="id shown by `list`")
    restore.add_argument(
        "--yes", action="store_true", help="confirm that the current data is overwritten"
    )
    return parser


def _row(info: BackupInfo) -> str:
    return f"{info.id}  {info.created_at.isoformat()}  {info.size} bytes"


def main(
    argv: Sequence[str] | None = None,
    *,
    settings: Settings | None = None,
    runner: ProcessRunner = popen_runner,
    kek_loader: Callable[[], bytes] = load_kek,
    out: TextIO | None = None,
) -> int:
    """Entry point. Returns 0 on success, 1 on failure, 2 on usage errors."""
    args = _build_parser().parse_args(argv)
    cfg = settings or get_settings()
    stdout = out or sys.stdout
    try:
        if args.command == "list":
            backups = list_backups(cfg.backup_dir)
            if args.json:
                print(json.dumps([b.to_manifest() for b in backups], indent=2), file=stdout)
            else:
                for info in backups:
                    print(_row(info), file=stdout)
            return 0
        if args.command == "prune":
            for info in prune_backups(cfg.backup_dir, cfg.backup_retain):
                print(f"pruned {info.id}", file=stdout)
            return 0
        if args.command == "create":
            info = create_backup(cfg.backup_dir, kek_loader(), cfg.database_url, runner=runner)
            print(f"created {_row(info)}", file=stdout)
            for pruned in prune_backups(cfg.backup_dir, cfg.backup_retain):
                print(f"pruned {pruned.id}", file=stdout)
            return 0
        # restore
        if not args.yes:
            print(
                "restore overwrites the current database; re-run with --yes to confirm",
                file=sys.stderr,
            )
            return 2
        info = restore_backup(
            cfg.backup_dir, args.backup_id, kek_loader(), cfg.database_url, runner=runner
        )
        print(f"restored {info.id}", file=stdout)
        return 0
    except (BackupError, BackupFormatError, CredentialStoreError, OSError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
