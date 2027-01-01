# Docker Compose deployment

One command starts a single-tenant Platform (Requirement 27.1):

```sh
cd deploy/compose
docker compose up -d
```

The web app listens on http://localhost:8080 (change OCM_WEB_PORT to override). The first-run wizard asks for the setup token: `docker compose exec api cat /var/lib/ocm/secrets/setup_token`. Nginx proxies /api and /auth to the API and streams progress events. Use TLS termination for remote deployments. The signed catalog is optional. See [configuration and limitations](../../ARCHITECTURE.md).

The API listens on `http://127.0.0.1:8000` (set `OCM_HTTP_PORT` to change it). It is bound to loopback; remote clients use the web app, which proxies `/api` and `/auth`.

## Services

| Service | Role |
|---|---|
| `bootstrap` | Runs `python -m ocm.bootstrap` once and exits. Generates any missing secret (credential KEK, session secret, PostgreSQL and Redis passwords, one-time setup token) into the `secrets` volume; a no-op when they exist. |
| `postgres` | PostgreSQL 16. Reads its password from the `secrets` volume. |
| `redis` | Redis 7, the Celery broker. Reads its password from the `secrets` volume. |
| `api` | Runs `python -m ocm.migrate` (Alembic `upgrade head` under a PostgreSQL advisory lock), then uvicorn. Its healthcheck is `/readyz`. |
| `worker` | Celery workers. Scales independently of the API. |
| `beat` | Celery beat scheduler. Run exactly one. |

`worker` and `beat` start only after `api` reports ready, so they never run against an old schema.

## Scaling workers (Requirement 27.9)

```sh
docker compose up -d --scale worker=4
```

`OCM_WORKER_CONCURRENCY` (default 4) sets processes per worker container.

## Health and metrics (Requirement 27.10)

All three endpoints are public:

- `GET /healthz`: the process is alive.
- `GET /readyz`: 200 when PostgreSQL answers, the schema is at the Alembic head, and Redis answers PING; otherwise 503 with the failing check.
- `GET /metrics`: Prometheus text format (`ocm_http_requests_total`, `ocm_http_request_duration_seconds`, `ocm_ready`, `ocm_build_info`, process metrics).

## Configuration (Requirement 27.3)

Settings come from `OCM_`-prefixed environment variables and from files in `OCM_SECRETS_DIR` (`/var/lib/ocm/secrets`). An environment variable wins over the matching file. Do not put secrets in `compose.yaml`; the `secrets` volume holds them.

## Upgrades (Requirement 27.5)

```sh
docker compose pull   # or: docker compose build
docker compose up -d
```

The new `api` container applies pending migrations before it starts serving requests.

Deleting the `secrets` volume makes the existing database and stored credentials unreadable. Back it up together with `pgdata`.

## Backups and restore (Requirements 14.4, 27.7, 27.8)

The `beat` service runs `pg_dump --format=custom` on `OCM_BACKUP_SCHEDULE` (five-field cron,
UTC, default `0 3 * * *`) and keeps the newest `OCM_BACKUP_RETAIN` backups (default 7) in
the `backups` volume. The dump is streamed through chunked AES-256-GCM with a key derived
(HKDF-SHA256) from the Credential_Store KEK, so no plaintext dump is written to disk. Each
backup is a `<id>.ocmbak` file plus a `<id>.json` manifest with its SHA-256.

Backups can only be restored with the same KEK. Keep a copy of the `secrets` volume (or the
`credential_kek` file) somewhere other than the `backups` volume.

```sh
docker compose exec beat python -m ocm.backup list
docker compose exec beat python -m ocm.backup create        # take one now
docker compose stop api worker
docker compose exec beat python -m ocm.backup restore <id> --yes
docker compose start api worker                              # applies pending migrations
```

Restore runs inside the deployment rather than through the REST API: it needs the backup
volume, the KEK, and database owner access, and it replaces the database the API serves.
It first checks the manifest digest and authenticates the whole file, then pipes the
decrypted dump into `pg_restore --clean --if-exists --single-transaction`, so a damaged
backup never reaches the database and a failed restore changes nothing. Where the backend
package is installed, `ocm backup list` and `ocm backup restore <id>` run the same code;
elsewhere they print the command above.
