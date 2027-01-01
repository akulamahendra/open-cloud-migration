# syntax=docker/dockerfile:1
# Backend image for the api, worker, beat, and bootstrap services (Req 27.1, 27.2).
# The backend depends on ocm-connector-sdk (../sdk), passed as the named build context `sdk`.
# From the repository root:
#   docker build --build-context sdk=sdk -t ocm-backend:0.1.0 backend

FROM python:3.15-slim AS build
ENV PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /src
COPY --from=sdk pyproject.toml README.md /sdk/
COPY --from=sdk src /sdk/src
COPY pyproject.toml README.md ./
COPY src ./src
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install /sdk ".[telemetry]"

FROM python:3.15-slim
# pg_dump/pg_restore for encrypted backups (Req 27.7, 27.8). They must be at least the
# server's major version (postgres:16 in compose and Helm), and Debian ships an older
# one, so they come from the PostgreSQL project's apt repository (PGDG).
ARG PG_MAJOR=16
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    OCM_SECRETS_DIR=/var/lib/ocm/secrets \
    OCM_BACKUP_DIR=/var/lib/ocm/backups
RUN apt-get update \
 && apt-get install -y --no-install-recommends ca-certificates curl \
 && install -d /usr/share/postgresql-common/pgdg \
 && curl -fsSL -o /usr/share/postgresql-common/pgdg/apt.postgresql.org.asc \
      https://www.postgresql.org/media/keys/ACCC4CF8.asc \
 && . /etc/os-release \
 && echo "deb [signed-by=/usr/share/postgresql-common/pgdg/apt.postgresql.org.asc] https://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" \
      > /etc/apt/sources.list.d/pgdg.list \
 && apt-get update \
 && apt-get install -y --no-install-recommends "postgresql-client-${PG_MAJOR}" \
 && apt-get install -y --no-install-recommends git openssh-client \
 && apt-get purge -y --auto-remove curl \
 && rm -rf /var/lib/apt/lists/* \
 && pg_dump --version && pg_restore --version
# Fixed non-root uid/gid so compose volumes and Kubernetes fsGroup line up.
# The secrets and backups directories are created 0700 and owned by ocm, so a new
# compose volume mounted there inherits that ownership and mode.
RUN groupadd --system --gid 10001 ocm \
 && useradd --system --uid 10001 --gid ocm --home-dir /app --no-create-home \
      --shell /usr/sbin/nologin ocm \
 && install -d -o ocm -g ocm -m 0700 /var/lib/ocm/secrets \
 && install -d -o ocm -g ocm -m 0700 /var/lib/ocm/backups /var/lib/ocm/plugins \
 && install -d -o ocm -g ocm -m 0755 /app
COPY --from=build /opt/venv /opt/venv
WORKDIR /app
USER 10001:10001
EXPOSE 8000
# Default command is the API; compose and Helm run migrations first (python -m ocm.migrate).
CMD ["uvicorn", "ocm.main:app", "--host", "0.0.0.0", "--port", "8000", "--proxy-headers"]
