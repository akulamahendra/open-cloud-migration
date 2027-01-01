"""GitOpsPoller against a local Git server (task 33.6, Req 22.7).

A bare repository in a temporary directory serves as the server (``file://`` transport,
enabled with ``OCM_GITOPS_ALLOW_FILE_URLS``); commits are made with the ``git`` executable
and polled with :class:`SubprocessGitClient`. The test runs git, so it is opt-in:
set ``OCM_GIT_INTEGRATION=1`` (CI does) and have ``git`` on PATH.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session

from ocm.config import get_settings
from ocm.db import DEFAULT_TENANT_ID, Base, ConnectorInstance, Tenant
from ocm.db.automation import GitOpsRepository
from ocm.db.plans import MigrationPlan, PlanOrigin, PlanStatus
from ocm.runbooks.gitops import GitOpsPoller, SubprocessGitClient

GIT = shutil.which("git")
pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(
        GIT is None or os.environ.get("OCM_GIT_INTEGRATION") != "1",
        reason="needs git on PATH and OCM_GIT_INTEGRATION=1",
    ),
]

RUNBOOK = """apiVersion: ocm/v1
kind: Runbook
metadata: {name: wave-1}
spec:
  source: {connectorRef: src}
  destination: {connectorRef: dst}
  schedule: {tz: UTC, deltas: "%s"}
"""


def _git(cwd: Path, *args: str) -> str:
    assert GIT is not None
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env |= {
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@example.com",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@example.com",
        "GIT_CONFIG_NOSYSTEM": "1",
        "HOME": str(cwd),
    }
    done = subprocess.run(  # noqa: S603 - test helper with fixed arguments
        [GIT, *args], cwd=cwd, env=env, capture_output=True, text=True, check=True
    )
    return done.stdout.strip()


@pytest.fixture
def server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, Path]]:
    monkeypatch.setenv("OCM_GITOPS_ALLOW_FILE_URLS", "true")
    get_settings.cache_clear()
    bare = tmp_path / "server.git"
    bare.mkdir()
    _git(bare, "init", "--bare", "--initial-branch=main")
    work = tmp_path / "work"
    work.mkdir()
    _git(work, "init", "--initial-branch=main")
    _git(work, "remote", "add", "origin", bare.as_uri())
    yield bare.as_uri(), work
    get_settings.cache_clear()


def _commit(work: Path, cron: str) -> str:
    (work / "runbooks").mkdir(exist_ok=True)
    (work / "runbooks" / "wave-1.yaml").write_text(RUNBOOK % cron, encoding="utf-8")
    _git(work, "add", ".")
    _git(work, "commit", "-m", f"deltas {cron}")
    _git(work, "push", "origin", "main")
    return _git(work, "rev-parse", "HEAD")


def test_committed_runbook_change_creates_a_pending_plan(
    tmp_path: Path, server: tuple[str, Path]
) -> None:
    url, work = server
    engine = create_engine(f"sqlite:///{(tmp_path / 'g.db').as_posix()}")
    Base.metadata.create_all(engine)
    with Session(engine) as session:
        session.add(Tenant(id=DEFAULT_TENANT_ID, name="Default", slug="default"))
        for name in ("src", "dst"):
            session.add(ConnectorInstance(tenant_id=DEFAULT_TENANT_ID, name=name, type="fake"))
        repo = GitOpsRepository(
            id=uuid.uuid4(),
            tenant_id=DEFAULT_TENANT_ID,
            url=url,
            branch="main",
            path="runbooks",
            interval_minutes=5,
            enabled=True,
            updated_by="admin@example.com",
        )
        session.add(repo)
        session.commit()

        first_sha = _commit(work, "0 1 * * *")
        poller = GitOpsPoller(session, SubprocessGitClient())
        first = poller.poll(repo, None)
        session.commit()
        assert first.error is None and first.commit == first_sha
        assert [i["name"] for i in first.imported] == ["wave-1"]

        unchanged = poller.poll(repo, None)
        assert unchanged.changed is False and unchanged.imported == []

        second_sha = _commit(work, "0 2 * * *")
        second = poller.poll(repo, None)
        session.commit()
        assert second.commit == second_sha and [i["version"] for i in second.imported] == [2]

        plans = session.scalars(select(MigrationPlan).order_by(MigrationPlan.created_at)).all()
        assert [p.git_commit for p in plans] == [first_sha, second_sha]
        assert all(p.origin is PlanOrigin.GITOPS for p in plans)
        assert all(p.status is PlanStatus.PENDING_APPROVAL for p in plans)
    engine.dispose()
