"""Property test for backup retention.

Feature: open-cloud-migration, Property 51: Backup retention keeps newest N.
For any sequence of backups and retention count N, after pruning exactly the newest
min(N, total) backups remain.

**Validates: Requirements 27.7**
"""

from __future__ import annotations

import json
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from hypothesis import given
from hypothesis import strategies as st

from ocm.backup.retention import Dated, plan_retention, select_backups_to_prune
from ocm.backup.service import (
    DATA_SUFFIX,
    MANIFEST_SUFFIX,
    BackupInfo,
    list_backups,
    prune_backups,
)

BASE = datetime(2026, 1, 1, tzinfo=UTC)


@dataclass(frozen=True, slots=True)
class FakeBackup:
    id: str
    created_at: datetime


# Few distinct offsets so equal created_at values (ties) are common.
offsets = st.integers(min_value=0, max_value=5)


@st.composite
def backups(draw: st.DrawFn) -> list[FakeBackup]:
    ids = draw(st.lists(st.text("abcdef0123", min_size=1, max_size=4), unique=True, max_size=12))
    items = [FakeBackup(i, BASE + timedelta(hours=draw(offsets))) for i in ids]
    return draw(st.permutations(items))  # unsorted input


def _check_newest(
    kept: Sequence[Dated], pruned: Sequence[Dated], total: Sequence[Dated], n: int
) -> None:
    assert len(kept) == min(n, len(total))
    assert {b.id for b in kept} | {b.id for b in pruned} == {b.id for b in total}
    assert not {b.id for b in kept} & {b.id for b in pruned}
    if kept and pruned:
        assert min(b.created_at for b in kept) >= max(b.created_at for b in pruned)


@given(items=backups(), n=st.integers(min_value=0, max_value=15), data=st.data())
def test_plan_retention_keeps_newest_n(
    items: list[FakeBackup], n: int, data: st.DataObject
) -> None:
    plan = plan_retention(items, n)
    kept, pruned = list(plan.kept), list(plan.pruned)
    _check_newest(kept, pruned, items, n)
    assert [b.id for b in select_backups_to_prune(items, n)] == [b.id for b in pruned]

    # Input order does not matter, even with tied timestamps.
    shuffled = data.draw(st.permutations(items))
    again = plan_retention(shuffled, n)
    assert again.kept == plan.kept
    assert again.pruned == plan.pruned


def _write_backup(backup_dir: Path, info: BackupInfo) -> None:
    (backup_dir / info.data_file).write_bytes(b"x")
    (backup_dir / (info.id + MANIFEST_SUFFIX)).write_text(
        json.dumps(info.to_manifest()), encoding="utf-8"
    )


@st.composite
def stored_backups(draw: st.DrawFn) -> list[BackupInfo]:
    suffixes = draw(
        st.lists(st.text("0123456789abcdef", min_size=6, max_size=6), unique=True, max_size=8)
    )
    infos = []
    for suffix in suffixes:
        created = BASE + timedelta(seconds=draw(offsets))
        backup_id = created.strftime("%Y%m%dT%H%M%SZ") + "-" + suffix
        infos.append(
            BackupInfo(
                id=backup_id,
                created_at=created,
                size=1,
                sha256="0" * 64,
                data_file=backup_id + DATA_SUFFIX,
            )
        )
    return draw(st.permutations(infos))


@given(infos=stored_backups(), n=st.integers(min_value=0, max_value=10))
def test_prune_backups_leaves_newest_n_on_disk(infos: list[BackupInfo], n: int) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        backup_dir = Path(tmp)
        for info in infos:
            _write_backup(backup_dir, info)

        pruned = prune_backups(backup_dir, n)
        remaining = list_backups(backup_dir)

        _check_newest(remaining, pruned, infos, n)
        expected = plan_retention(infos, n)
        assert [b.id for b in remaining] == [b.id for b in expected.kept]
        # Both files of every pruned backup are gone; kept ones are intact.
        for info in pruned:
            assert not (backup_dir / info.data_file).exists()
            assert not (backup_dir / (info.id + MANIFEST_SUFFIX)).exists()
        for info in remaining:
            assert (backup_dir / info.data_file).exists()
