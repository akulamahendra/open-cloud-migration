# Changelog

All notable changes are recorded here. The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses [Semantic Versioning](https://semver.org/).

## [Unreleased]

### Added
- File migration engine: enumeration, chunked resumable transfer, retry with backoff, integrity checks, feature fallbacks, path policy.
- Connectors: Google Drive, OneDrive, SharePoint (with metadata columns), Box, Dropbox, Egnyte, ShareFile.
- Connector plugin system with signed bundles, hot loading, and `ocm-connector-sdk` with a conformance suite.
- User mapping: directory import, CSV/email mapping, validation and the mapping gate; mapping review UI and API.
- Permission translation with ranked role tables, per-job role overrides, external-sharing skip and downgrade reporting.
- Delta migration (change feed or timestamp), conflict policies and deletion sync.
- Batch rollback with preview, confirmation, report, audit entry, `ocm batch rollback` and UI.
- Scheduler (`at`, `cron`, `window`, time-zone and DST aware) and adaptive Throughput_Controller with per-account concurrency budgets.
- Database migration: SchemaModel introspection (tables, columns, indexes, constraints, views, sequences), a database Assessment_Report with fallbacks and name conflicts, opt-in JSON/ARRAY/ENUM type fallbacks, and destination overwrite only through an approved `database_overwrite` PlannedAction.
- MSP_Mode property tests for tenant isolation and worker quotas; Playwright test from the wizard through approval, execution, validation and rollback.
- Security: sign-in throttling (`429 TOO_MANY_ATTEMPTS` with `Retry-After`), `POST /auth/logout` revoking every session of the user, security headers and `Cache-Control: no-store` on API responses, CSP and rate limits in nginx, SSRF checks on webhook deliveries (`OCM_ALLOW_PRIVATE_WEBHOOKS`), and no LLM API key over plain HTTP to external hosts.
- `deploy/aws`: scripts for an SSM-only AWS test environment with RDS PostgreSQL and MySQL.
- One-time setup token: bootstrap generates `setup_token` and `POST /api/v1/setup/admin` requires it (`403 SETUP_TOKEN_INVALID`); the setup wizard asks for it.
- Helm NetworkPolicies restricting PostgreSQL and Redis to the release's pods (`networkPolicy.enabled`).
- Release workflow publishes `ocm-backend` and `ocm-frontend` images to GHCR with SBOM and provenance, and attaches the Python packages to the GitHub Release; PyPI publishing is opt-in (`PYPI_PUBLISH`).

### Changed
- The Helm chart defaults to the published GHCR images and enables the web front end.
- Compose publishes the API on 127.0.0.1 only (`OCM_HTTP_BIND`); remote clients use the nginx front end.
- Database copies now copy columns with defaults, identities and CHECK constraints (values only), and report them for follow-up instead of refusing the table.

### Fixed
- Cross-engine copies: unbounded VARCHAR/NUMERIC/REAL and timezone-aware timestamps are mapped to MySQL and SQL Server types that keep the values; checksums compare booleans, times and decimals independent of engine representation.
- PostgreSQL indexes were wrongly reported as non-portable because of empty reflected dialect options.
- Dispatcher crashed with `NameError` because the mapping gate was never imported.
- `POST /jobs/{id}/run` now refuses to start (`409 MAPPINGS_NOT_READY`) until mappings are confirmed and valid.
- Auth (local passwords, OIDC, RBAC), encrypted credential store, append-only audit log, backups.
- REST API v1, `ocm` CLI, React web UI (English and Arabic, RTL), Docker Compose and Helm deployment.
