"""GitOpsPoller: committed Runbook changes become pending Migration_Plans (Req 22.7).

Each Tenant may configure one repository (:class:`~ocm.db.automation.GitOpsRepository`):
URL, branch, directory and poll interval, plus an optional read-only deploy key sealed in
the Credential_Store. :meth:`GitOpsPoller.poll` reads the branch head; when it moved, it
reads the ``*.yaml``/``*.yml`` files of the directory at that commit and imports every
Runbook whose document differs from the stored latest version of its name. Each import
creates a ``pending_approval`` plan (origin ``gitops``) tagged with the commit SHA, so a
commit never applies anything by itself. Invalid Runbooks are audited with their errors.

:class:`SubprocessGitClient` runs the ``git`` executable (shallow clone of one branch);
tests and other transports implement :class:`GitClient`.
"""

from __future__ import annotations

import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import Final, Protocol

import structlog
from sqlalchemy import select
from sqlalchemy.orm import Session

from ocm.audit import AuditLog, canonical_json
from ocm.config import get_settings
from ocm.db.automation import GitOpsRepository, RunbookSource
from ocm.engine.retry import utcnow
from ocm.errors import AppError
from ocm.runbooks.format import document, parse
from ocm.runbooks.service import RunbookService

__all__ = [
    "ACTOR",
    "GitClient",
    "GitError",
    "GitOpsPoller",
    "PollResult",
    "SubprocessGitClient",
    "due_repositories",
    "validate_repository_url",
]

_log = structlog.get_logger(__name__)

ACTOR: Final = "gitops"
MAX_FILES: Final = 200
MAX_FILE_BYTES: Final = 1_000_000
_SHA: Final = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")
_SCP: Final = re.compile(r"^[A-Za-z0-9._-]+@[A-Za-z0-9.-]+:[^\s]+$")
_BRANCH: Final = re.compile(r"^(?!-)(?!.*\.\.)[A-Za-z0-9._/-]{1,200}$")


class GitError(RuntimeError):
    """The repository could not be read (the message never contains the deploy key)."""


class GitClient(Protocol):
    def head(self, url: str, branch: str, deploy_key: str | None) -> str:
        """The commit SHA at the tip of ``branch``."""
        ...

    def files(
        self, url: str, branch: str, commit: str, directory: str, deploy_key: str | None
    ) -> dict[str, str]:
        """``{path: text}`` of the YAML files directly in ``directory`` at ``commit``."""
        ...


def validate_repository_url(url: str) -> str | None:
    """A problem with ``url``, or None. https, ssh and scp-style URLs are accepted;
    file:// only with ``OCM_GITOPS_ALLOW_FILE_URLS``."""
    value = url.strip()
    if not value or value.startswith("-") or any(c.isspace() for c in value):
        return "not a repository URL"
    if value.startswith(("https://", "ssh://")) or _SCP.match(value):
        return None
    if value.startswith("file://"):
        return None if get_settings().gitops_allow_file_urls else "file:// URLs are disabled"
    return "use an https://, ssh:// or user@host:path URL"


def validate_branch(branch: str) -> str | None:
    return None if _BRANCH.match(branch) else "not a branch name"


@contextmanager
def _key_env(deploy_key: str | None) -> Iterator[dict[str, str]]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_TERMINAL_PROMPT"] = "0"
    if deploy_key is None:
        yield env
        return
    directory = tempfile.mkdtemp(prefix="ocm-gitops-key-")
    try:
        key = Path(directory) / "id"
        key.write_text(deploy_key.strip() + "\n", encoding="utf-8")
        key.chmod(stat.S_IRUSR | stat.S_IWUSR)
        env["GIT_SSH_COMMAND"] = (
            f'ssh -i "{key.as_posix()}" -o IdentitiesOnly=yes -o BatchMode=yes '
            "-o StrictHostKeyChecking=accept-new"
        )
        yield env
    finally:
        shutil.rmtree(directory, ignore_errors=True)


@dataclass(frozen=True, slots=True)
class SubprocessGitClient:
    """Reads a repository with the ``git`` executable."""

    git: str = "git"
    timeout: float = field(default_factory=lambda: get_settings().gitops_timeout_seconds)

    def _run(self, args: list[str], env: Mapping[str, str], cwd: str | None = None) -> str:
        try:
            done = subprocess.run(  # noqa: S603 - fixed executable, no shell, validated args
                [self.git, *args],
                cwd=cwd,
                env=dict(env),
                capture_output=True,
                text=True,
                timeout=self.timeout,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise GitError(f"git {args[0]} failed: {type(exc).__name__}") from None
        if done.returncode != 0:
            last = (done.stderr.strip().splitlines() or ["error"])[-1][:300]
            raise GitError(f"git {args[0]} failed: {last}")
        return done.stdout

    def head(self, url: str, branch: str, deploy_key: str | None) -> str:
        with _key_env(deploy_key) as env:
            out = self._run(["ls-remote", "--heads", "--", url, f"refs/heads/{branch}"], env)
        for line in out.splitlines():
            sha, _, ref = line.partition("\t")
            if ref.strip() == f"refs/heads/{branch}" and _SHA.match(sha.strip()):
                return sha.strip()
        raise GitError(f"branch {branch} not found")

    def files(
        self, url: str, branch: str, commit: str, directory: str, deploy_key: str | None
    ) -> dict[str, str]:
        work = tempfile.mkdtemp(prefix="ocm-gitops-")
        try:
            with _key_env(deploy_key) as env:
                self._run(
                    ["clone", "--quiet", "--depth", "1", "--single-branch", "--no-tags",
                     "--branch", branch, "--", url, work],
                    env,
                )  # fmt: skip
                actual = self._run(["rev-parse", "HEAD"], env, cwd=work).strip()
            if actual != commit:
                _log.info("gitops_branch_moved", expected=commit, actual=actual)
            root = Path(work).resolve()
            base = (root / directory).resolve()
            if root != base and root not in base.parents:
                raise GitError("directory is outside the repository")
            found: dict[str, str] = {}
            if base.is_dir():
                for path in sorted(base.iterdir()):
                    if path.suffix not in (".yaml", ".yml") or not path.is_file():
                        continue
                    if path.is_symlink() or path.stat().st_size > MAX_FILE_BYTES:
                        continue
                    rel = path.relative_to(root).as_posix()
                    found[rel] = path.read_text(encoding="utf-8", errors="replace")
                    if len(found) >= MAX_FILES:
                        break
            return found
        finally:
            shutil.rmtree(work, ignore_errors=True)


@dataclass
class PollResult:
    repository_id: uuid.UUID
    commit: str | None
    changed: bool
    imported: list[dict[str, object]] = field(default_factory=list)  # runbook, version, plan
    invalid: list[dict[str, object]] = field(default_factory=list)  # file, errors
    unchanged: list[str] = field(default_factory=list)
    error: str | None = None


def due_repositories(session: Session, now: datetime) -> list[GitOpsRepository]:
    rows = session.scalars(select(GitOpsRepository).where(GitOpsRepository.enabled.is_(True)))
    due = []
    for row in rows:
        last = row.last_polled_at
        if last is not None and last.tzinfo is None:
            last = last.replace(tzinfo=now.tzinfo)
        if last is None or last + timedelta(minutes=row.interval_minutes) <= now:
            due.append(row)
    return due


class GitOpsPoller:
    def __init__(self, session: Session, client: GitClient) -> None:
        self._session = session
        self._client = client

    def poll(
        self, repo: GitOpsRepository, deploy_key: str | None, actor: str = ACTOR
    ) -> PollResult:
        """Import changed Runbooks of the branch head (module docstring). Not committed."""
        result = PollResult(repo.id, None, False)
        audit = AuditLog(self._session)
        repo.last_polled_at = utcnow()
        try:
            commit = self._client.head(repo.url, repo.branch, deploy_key)
            if not _SHA.match(commit):
                raise GitError("the server returned no commit id")
            result.commit = commit
            if commit != repo.last_commit:
                result.changed = True
                files = self._client.files(repo.url, repo.branch, commit, repo.path, deploy_key)
                self._import(repo, commit, files, actor, result)
                repo.last_commit = commit
            repo.last_error = None
        except GitError as exc:
            result.error = str(exc)[:500]
            repo.last_error = result.error
            _log.warning("gitops_poll_failed", repository_id=str(repo.id), error=result.error)
        audit.record(
            "gitops.polled",
            actor,
            tenant_id=repo.tenant_id,
            repository_id=str(repo.id),
            commit=result.commit,
            changed=result.changed,
            imported=len(result.imported),
            invalid=len(result.invalid),
            error=result.error,
        )
        self._session.flush()
        return result

    def _import(
        self,
        repo: GitOpsRepository,
        commit: str,
        files: Mapping[str, str],
        actor: str,
        result: PollResult,
    ) -> None:
        service = RunbookService(self._session)
        for path, text in sorted(files.items()):
            parsed = parse(text)
            if parsed.doc is None:
                result.invalid.append(
                    {"file": path, "errors": [p.as_dict() for p in parsed.problems]}
                )
                continue
            _, state = service.state(repo.tenant_id, parsed.doc.metadata.name)
            if canonical_json(state) == canonical_json(document(parsed.doc)):
                result.unchanged.append(path)
                continue
            try:
                runbook, plan = service.import_(
                    repo.tenant_id,
                    actor,
                    text,
                    source=RunbookSource.GITOPS,
                    git_commit=commit,
                )
            except AppError as exc:
                errors = exc.details.get("errors", []) if isinstance(exc.details, dict) else []
                result.invalid.append({"file": path, "errors": errors})
                continue
            result.imported.append(
                {
                    "file": PurePosixPath(path).as_posix(),
                    "runbook_id": str(runbook.id),
                    "name": runbook.name,
                    "version": runbook.version,
                    "plan_id": str(plan.id),
                }
            )
        for invalid in result.invalid:
            AuditLog(self._session).record(
                "gitops.runbook_invalid",
                actor,
                tenant_id=repo.tenant_id,
                repository_id=str(repo.id),
                commit=commit,
                file=invalid["file"],
                errors=invalid["errors"],
            )
