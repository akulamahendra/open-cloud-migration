# Open Cloud Migration architecture

## How a job runs

```mermaid
flowchart LR
    Browser --> Web[React and Nginx]
    Web --> API[FastAPI]
    CLI --> API
    API --> PG[(PostgreSQL)]
    API --> Queue[(Redis)]
    Beat[Celery Beat] --> Queue
    Queue --> Workers[Celery workers]
    Workers --> PG
    Workers --> Providers[Cloud connectors]
    Workers --> SQL[SQL snapshot task]
    API --> AI[AI gateway]
    AI --> LLM[Configured provider]
```

Keep the modular backend and scale Celery workers separately. PostgreSQL owns job state, items, credentials, plans and audit records. Redis carries tasks and concurrency limits. File transfer runs on workers. The browser uses REST and server-sent events for control and progress. Mail and chat use their own pass tasks. Separate worker pools by workload when queue wait times show contention.

**First reliability improvement still needed.** A job transition commits before enqueueing. A process failure between those steps can leave a job awaiting enumeration. Use a transactional outbox with idempotent consumers, and test worker loss and recovery before production cutover.

## AI measurement

The plan page computes 100 times the number of actions flagged ai_proposed divided by the number of actions in the displayed version. An empty plan displays zero. A suggestion can be edited, approved or rejected. This measure does not establish authorship, actual execution, time saved or quality.

The code footprint was approximately 5.5% at review. Count nonblank lines under backend/src, cli/src, sdk/src and frontend/src in Python, TypeScript and TSX, excluding declaration files, frontend test files and the frontend test directory. The numerator uses ai and assistant directories and modules, including ai_schemas.py. Some integration code lies outside these paths. Model traffic requires runtime data. Count ai.request and ai.output_rejected events separately, since requests are logged before the provider responds.

Use AI for mapping ambiguous users, grouping failures, suggesting schedules and drafting plans. Keep data movement, integrity checks, permissions and approval enforcement deterministic. The AI gateway filters metadata, audits requests and validates provider output. Use OCM_AI_ENABLED=false to disable model features. The wizard has a rule-based path.

## Running and configuring the changes

- From deploy/compose run docker compose up -d --build. Open http://localhost:8080. The API also publishes port 8000. Restrict network exposure and terminate TLS for remote access. These deployment changes were checked statically and have not been exercised in Docker.
- Credentials are encrypted through the connector API. OAuth providers expect access_token and optionally refresh_token, client_id and client_secret in credentials. Set credentials_expires_at on the request for proactive refresh. The wizard token field alone does not obtain refresh credentials. For IMAP put host, username and password or access_token in credentials. The resolver accepts only selected configuration fields. See backend/src/ocm/engine/providers.py.
- The catalog requires OCM_PLUGINS_REGISTRY_URL to be a trusted HTTPS index URL without a query and OCM_PLUGINS_REGISTRY_PUBLIC_KEY to contain its pinned Minisign public key. Serve the detached signature at the index URL plus .minisig. The JSON object has an entries array. Each entry needs name, version, author, license, operations, platform_compat, bundle_url, signature_url and sha256 of the complete bundle. Bundle signatures are verified by the installer. Restart workers after installation. To use a plugin with the default resolver, pin plugin_version, supply access_token and implement a synchronous from_config(config, credentials) class method returning an SDK Connector. Plugins execute with worker privileges. Install trusted code only.
- The Compose API and workers share plugin storage. Git and SSH clients are packaged for GitOps. The built-in YAML runbooks are mounted read-only. GitOps imports require plan approval.

## Database migration

Use a database job with `scope.tables` listing distinct source table (or collection) names. Give the workers `OCM_DATABASE_ENDPOINTS_DIR`, a private read-only directory (`deploy/compose/databases.yaml` mounts it into the Compose worker; Helm uses `databaseEndpointsClaim`). Under the tenant UUID, create `SOURCE_CONNECTOR_UUID.source` and `DESTINATION_CONNECTOR_UUID.destination`, each holding a SQLAlchemy URL (`postgresql+psycopg`, `mysql+pymysql`, `mssql+pyodbc`) or a MongoDB URI. Connection passwords never enter the OCM database. SQL Server needs the `databases` extra and a system ODBC driver, which the stock image does not include.

- The Assessment_Report lists every object without a destination equivalent, with its follow-up: views, sequences, identity or serial columns, server defaults, CHECK constraints, non-portable indexes and type fallbacks. It also lists destination tables whose names match.
- Tables are created in foreign-key order. Rows are copied in keyset batches, and each table is verified by row count and an order-independent SHA-256 checksum before the destination transaction commits.
- JSON, ARRAY and ENUM columns are copied as text only with `options.accept_type_fallbacks`. Writing into existing tables requires an approved `database_overwrite` PlannedAction.
- Delta passes read the commit-ordered change journal `deploy/compose/postgres-capture.sql` (PostgreSQL) or MongoDB change streams, with `options.capture_changes`; deletions are replayed only with `mirror_deletes`.
- Use a read-only source account and TLS (`sslmode=verify-full`, `ssl_ca`).

Verified against Amazon RDS PostgreSQL 16 to RDS PostgreSQL and RDS MySQL 8 (332,000 rows, counts and sums equal on all sides), against a local PostgreSQL cluster in the test suite, and against SQLite and mongomock. SQL Server DDL is verified only by compilation. Native logical replication, binlog and SQL Server CDC are not used.

## MSP_Mode (multi-tenant)

`OCM_MSP_ENABLED` defaults to false (one implicit Tenant). When enabled, every query is scoped by `tenant_id`, PostgreSQL row-level security (`deploy/compose/tenant-isolation.sql`) enforces it as a second layer, cross-tenant references return `403 TENANT_MISMATCH`, and credentials are sealed with per-Tenant keys. MSP Administrators create Tenants and switch between them (`/auth/tenants`, audited). Per-Tenant worker quotas bound concurrently running items. Branding applies to reports and the UI. Property tests cover isolation and quotas.

## Verification boundaries

CI covers unit, property and integration tests (backend, CLI, SDK), the frontend with Vitest and Playwright (WCAG 2.1 AA checks and a wizard-to-rollback flow against a mocked API), Docker Compose and Helm-on-kind smoke tests, and CodeQL. Cloud connectors are tested against recorded HTTP cassettes; recording needs live accounts. Load and recovery testing at scale is not part of CI. `.kiro/specs/open-cloud-migration/tasks.md` is the feature checklist.
