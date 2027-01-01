# Open Cloud Migration

[![CI](https://github.com/akulamahendra/open-cloud-migration/actions/workflows/ci.yml/badge.svg)](https://github.com/akulamahendra/open-cloud-migration/actions/workflows/ci.yml)
[![License: Apache-2.0](https://img.shields.io/badge/license-Apache--2.0-blue.svg)](LICENSE)

Self-hosted, open source platform for migrating files, mailboxes, chat, and databases between cloud providers. Licensed under [Apache-2.0](LICENSE).

## Status

Version 0.1.0 (pre-1.0: APIs may still change between minor versions). It migrates files (Google Drive, OneDrive, SharePoint, Box, Dropbox, Egnyte, ShareFile), mail (Gmail, Exchange, IMAP), chat (Slack, Teams, Google Chat) and databases (PostgreSQL, MySQL, SQL Server, MongoDB). It also includes a migration wizard, approval-gated plans, delta passes, rollback, validation reports, AI-assisted planning through a local-first AI gateway, runbooks with GitOps, self-healing, a signed plugin catalog and multi-tenant MSP mode. See [architecture and verification](ARCHITECTURE.md) for supported paths and known limits.

## Quick start (Docker Compose)

```bash
git clone https://github.com/akulamahendra/open-cloud-migration.git
cd open-cloud-migration/deploy/compose
docker compose up -d --build --wait
docker compose exec api cat /var/lib/ocm/secrets/setup_token   # one-time setup token
```

Open http://localhost:8080 and create the first Administrator. The setup wizard asks for the token above, so nobody else who reaches a new install can claim it. To run the published images instead of building them, set `OCM_IMAGE=ghcr.io/akulamahendra/ocm-backend:<version>` and `OCM_FRONTEND_IMAGE=ghcr.io/akulamahendra/ocm-frontend:<version>`, then run `docker compose pull`. See [deploy/compose/README.md](deploy/compose/README.md).

## Kubernetes (Helm)

```bash
helm install ocm deploy/helm/ocm -f deploy/helm/ocm/production.yaml
kubectl get secret ocm-secrets -o jsonpath='{.data.setup_token}' | base64 -d
```

## Production checklist

- **TLS:** terminate TLS in front of the web service (ingress or reverse proxy). The API sends HSTS when it sees HTTPS. Compose publishes the web UI and API on 127.0.0.1 only.
- **Secrets:** bootstrap generates the credential key (KEK), session secret, database and Redis passwords, and the setup token into the `secrets` volume or Kubernetes Secret. Back the key up separately from the `backups` volume, because backups and stored credentials can't be decrypted without it.
- **Backups:** encrypted daily `pg_dump` runs by default (`OCM_BACKUP_SCHEDULE`, `OCM_BACKUP_RETAIN`). Test a restore.
- **Sign-in:** configure OIDC single sign-on (`OCM_OIDC_*`) for teams. Local sign-in is throttled per account and per client.
- **AI:** the default LLM provider is a local Ollama server. External providers need an explicit Administrator confirmation and HTTPS, and receive only allowlisted metadata.
- **Network:** the Helm chart ships NetworkPolicies for PostgreSQL and Redis. Webhooks to private or metadata addresses are refused unless `OCM_ALLOW_PRIVATE_WEBHOOKS=true`.
- **Monitoring:** `/healthz`, `/readyz` and the Prometheus endpoint `/metrics`. Logs are JSON and redact secrets.

A disposable AWS environment for testing real database migrations is in [deploy/aws](deploy/aws/README.md).

## Community

- [Contributing guide](CONTRIBUTING.md) and [Code of Conduct](CODE_OF_CONDUCT.md)
- [Security policy](SECURITY.md): report vulnerabilities privately
- [Changelog](CHANGELOG.md) and [Maintainers](MAINTAINERS.md)

## Repository layout

| Path | Contents |
|---|---|
| `backend/` | Python package `ocm`: FastAPI API (`ocm.main`), Celery app (`ocm.celery_app`), SQLAlchemy models and Alembic migrations (`ocm/migrations`) |
| `cli/` | Typer command-line client `ocm` (package `ocm_cli`) |
| `sdk/` | `ocm-connector-sdk`, the Connector plugin SDK (package `ocm_connector_sdk`) |
| `frontend/` | Vite + React + TypeScript SPA with react-i18next |
| `deploy/` | Docker Compose (`deploy/compose`) and Helm chart (`deploy/helm/ocm`) |
| `runbooks/builtin/` | Built-in YAML Runbooks |
| `scripts/` | Repository tooling, including the license check |

## Development

Python 3.12+ and Node.js 22+.

```powershell
python -m venv .venv
.venv\Scripts\activate          # source .venv/bin/activate on Linux/macOS
pip install -e "sdk[dev]" -e "backend[dev]" -e "cli[dev]"
```

| Check | Command (run from the package directory) |
|---|---|
| Lint | `ruff check .` and `ruff format --check .` |
| Types | `mypy` |
| Import contracts (backend) | `lint-imports` |
| Tests | `pytest` (Hypothesis profile `ocm`, 100 examples; set `HYPOTHESIS_PROFILE=ci` for 200) |
| Database migrations (backend) | `alembic upgrade head` |
| License check (repo root) | `python scripts/check_license.py` |

Frontend (from `frontend/`):

```powershell
npm install
npm run lint        # ESLint, including i18next/no-literal-string
npm run typecheck
npm test            # Vitest + fast-check (100 runs per property)
npx playwright install chromium
npm run test:e2e    # Playwright + axe-core
```
