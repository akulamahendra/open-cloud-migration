"""Platform settings read from OCM_-prefixed environment variables and secret files.

Secrets may also come from files in ``OCM_SECRETS_DIR`` (default ``/var/lib/ocm/secrets``),
which the ``bootstrap`` init container fills on first start (Req 27.3, 27.4). An
environment variable always wins over the matching file.
"""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Final, Literal, Self
from urllib.parse import quote, urlsplit, urlunsplit

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

DEFAULT_SECRETS_DIR: Final = "/var/lib/ocm/secrets"
DEFAULT_BACKUP_DIR: Final = "/var/lib/ocm/backups"
# File names inside the secrets dir (also the keys of the Kubernetes Secret).
SESSION_SECRET_FILE: Final = "session_secret"  # noqa: S105 - file name, not a secret
SETUP_TOKEN_FILE: Final = "setup_token"  # noqa: S105 - file name, not a secret
POSTGRES_PASSWORD_FILE: Final = "postgres_password"  # noqa: S105 - file name, not a secret
REDIS_PASSWORD_FILE: Final = "redis_password"  # noqa: S105 - file name, not a secret

_DEFAULT_DATABASE_URL: Final = "postgresql+psycopg://ocm:ocm@localhost:5432/ocm"
_DEFAULT_REDIS_URL: Final = "redis://localhost:6379/0"


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="OCM_", extra="ignore")

    split_queues: bool = False
    msp_enabled: bool = False
    database_url: str = _DEFAULT_DATABASE_URL
    redis_url: str = _DEFAULT_REDIS_URL

    # Directory of generated secrets (see ocm.bootstrap). Missing files are ignored.
    secrets_dir: Path = Path(DEFAULT_SECRETS_DIR)
    # Inserted into database_url / redis_url when the URL has no password of its own, or
    # when the URL is the built-in default. Read from OCM_DATABASE_PASSWORD /
    # OCM_REDIS_PASSWORD, else from the secrets dir.
    database_password: SecretStr | None = None
    redis_password: SecretStr | None = None

    # Signs session and OIDC state tokens (HS256). The bootstrap container generates it
    # (Req 27); when unset, a random per-process key is used and sessions do not survive
    # a restart or work across API replicas.
    session_secret: SecretStr | None = None
    session_ttl_minutes: int = 720
    # One-time token for creating the first Administrator (bootstrap generates it). When
    # set, POST /api/v1/setup/admin requires it, so whoever first reaches a new install
    # cannot claim it. Read it with: docker compose exec api cat /var/lib/ocm/secrets/setup_token
    setup_token: SecretStr | None = None

    # OIDC single sign-on (Req 26.2). Enabled when issuer and client_id are set.
    oidc_issuer: str | None = None
    oidc_client_id: str | None = None
    oidc_client_secret: SecretStr | None = None
    oidc_redirect_uri: str | None = None
    oidc_scopes: str = "openid email profile"
    # Role for OIDC users with no matching account. None rejects them; Admin is never
    # granted automatically.
    oidc_auto_provision_role: Literal["Operator", "Viewer"] | None = None

    # Encrypted PostgreSQL backups (Req 14.4, 27.7). The schedule is a five-field cron
    # expression in UTC; the default is daily at 03:00. Backups are encrypted with a key
    # derived from the Credential_Store KEK, so they restore only with the same KEK.
    backup_enabled: bool = True
    backup_dir: Path = Path(DEFAULT_BACKUP_DIR)
    backup_schedule: str = "0 3 * * *"
    backup_retain: int = Field(default=7, ge=1)

    # Migration_Engine dispatcher (Req 2.13). An in_progress item whose claim is older than
    # the lease is reset; keep it above the longest expected single-item transfer.
    item_lease_seconds: int = 3600

    # Compliance (Req 14). ``worker_region`` labels this worker; it then also consumes the
    # queue ``q.<region>`` that the JobRouter uses for jobs under a Residency_Policy.
    # ``item_retention_days`` purges item-level metadata older than that many days, daily;
    # unset keeps it forever. The Audit_Log is never purged.
    worker_region: str | None = Field(
        default=None, pattern=r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$"
    )
    item_retention_days: int | None = Field(default=None, ge=1)

    # SaaS_Manager (Req 17.3): a license whose user has not signed in for this many days
    # is flagged inactive at sync. The API can evaluate other thresholds per request.
    saas_inactive_days: int = Field(default=90, ge=1, le=3650)

    # AI_Assistant (Req 18, 19). The default LLM_Provider is a local Ollama server; set
    # ``ai_enabled`` false to turn every AI feature off (non-AI features never need it).
    # ``ollama_region`` labels where the server runs, for Residency_Policy routing (14.2).
    ai_enabled: bool = True

    # Webhook receivers on loopback, private or link-local addresses are refused (SSRF);
    # set true when the receiver is on the internal network.
    allow_private_webhooks: bool = False
    ollama_url: str = "http://ollama:11434"
    ollama_model: str = "llama3.1"
    ollama_region: str | None = Field(
        default=None, pattern=r"^[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?$"
    )
    ai_timeout_seconds: float = Field(default=120.0, gt=0, le=600)

    # Runbooks and GitOps (Req 22.4, 22.7). ``runbooks_dir`` holds the built-in Runbooks
    # (default: runbooks/builtin of the source checkout). ``gitops_allow_file_urls`` permits
    # file:// repositories (tests and air-gapped mirrors on the API host); off by default.
    runbooks_dir: Path | None = None
    gitops_allow_file_urls: bool = False
    gitops_timeout_seconds: float = Field(default=60.0, gt=0, le=600)

    # Chat_Assistant (Req 24.1): the base URL the Assistant_Action executor calls the REST
    # API at, with the requesting Administrator's own token.
    assistant_api_url: str = "http://127.0.0.1:8000"

    @model_validator(mode="after")
    def _apply_secret_files(self) -> Self:
        if self.session_secret is None:
            self.session_secret = _read_secret_file(self.secrets_dir, SESSION_SECRET_FILE)
        if self.setup_token is None:
            self.setup_token = _read_secret_file(self.secrets_dir, SETUP_TOKEN_FILE)
        if self.database_password is None:
            self.database_password = _read_secret_file(self.secrets_dir, POSTGRES_PASSWORD_FILE)
        if self.redis_password is None:
            self.redis_password = _read_secret_file(self.secrets_dir, REDIS_PASSWORD_FILE)

        if self.database_password is not None:
            url = make_url(self.database_url)
            if url.password is None or "database_url" not in self.model_fields_set:
                password = self.database_password.get_secret_value()
                self.database_url = url.set(password=password).render_as_string(hide_password=False)
        if self.redis_password is not None:
            parts = urlsplit(self.redis_url)
            if parts.password is None or "redis_url" not in self.model_fields_set:
                user = quote(parts.username or "", safe="")
                password = quote(self.redis_password.get_secret_value(), safe="")
                host = parts.netloc.rpartition("@")[2]
                self.redis_url = urlunsplit(parts._replace(netloc=f"{user}:{password}@{host}"))
        return self


def _read_secret_file(directory: Path, name: str) -> SecretStr | None:
    path = directory / name
    if not path.is_file():
        return None
    try:
        value = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as exc:
        # Never include file contents in the error.
        reason = exc.strerror if isinstance(exc, OSError) else "not UTF-8 text"
        raise ValueError(f"cannot read secret file {name!r} in {directory}: {reason}") from None
    return SecretStr(value) if value else None


@lru_cache
def get_settings() -> Settings:
    return Settings()
