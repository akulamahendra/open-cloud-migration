# Design Document: Open Cloud Migration

## Overview

Open Cloud Migration is a self-hosted, open source migration platform for files, mailboxes, chat, and databases. A FastAPI service exposes a versioned REST API (OpenAPI) and serves the React/TypeScript SPA. Celery workers on a Redis broker execute migration work. PostgreSQL stores tenants, plans, runbooks, jobs, items, mappings, schedules, remediations, reports, and the append-only Audit_Log. Providers plug in through the Connector framework and the Plugin_SDK.

The defining feature is the **automation layer**: an AI planner (or a rule-based fallback) turns a source/destination selection into a schema-validated Migration_Plan. One Plan_Approval applies the plan. Execution then runs unattended, with a self-healing loop that fixes allowlisted errors and a validation loop that reconciles the destination against the source. AI components only ever see metadata, and the AI_Gateway enforces this with a versioned Metadata_Allowlist.

Delivery phases and the components they introduce:

| Phase | Scope | Requirements |
|---|---|---|
| 1 | Core engine, Connector framework, Google Drive <-> OneDrive, zero-config deployment, REST API + CLI, security, a11y/i18n baseline | 1, 2, 22.1-22.2, 26, 27, 28 |
| 2 | SharePoint, Dropbox, Box, Egnyte, ShareFile; Plugin_SDK | 3, 4.1-4.2, 4.4-4.6 |
| 3 | User and permission mapping | 5, 6 |
| 4 | Delta migration, Batch rollback | 7, 8 |
| 5 | Scheduling, adaptive Throughput_Controller | 9, 10 |
| 6 | Assessment, reports, audit, Validation_Service, compliance, Cost_Estimator | 11, 12, 13, 14, 25 |
| 7 | Email (Gmail, Exchange Online, IMAP source) | 15 |
| 8 | Chat (Slack, Teams, Google Chat) | 16 |
| 9 | SaaS management | 17 |
| 10 | AI_Gateway, LLM providers, AI features, Migration_Wizard, Runbooks/GitOps, self-healing, Chat_Assistant | 18-24 |
| 11 | Database migration, MSP_Mode, Connector_Registry | 29, 30, 4.3 |

Design decisions:

- **Plan as the unit of automation.** Every automated path (wizard, AI planner, Runbook import, GitOps commit, Chat_Assistant draft) produces the same `MigrationPlan` object. Only `PlanApplier` turns a plan into jobs and schedules, and only after a Plan_Approval bound to the plan's content hash. This gives one approval gate to audit and test instead of many.
- **Rule-based first, AI second.** Exact email matching, the rule-based error classifier, and default templates run before the AI_Assistant and keep working with no LLM_Provider (Req 18.7, 21.9).
- **Allowlists are data, not code.** Metadata_Allowlist and Remediation_Allowlist are versioned rows validated on save, so changes are auditable and roll back by version selection.
- **Stateless workers, state in PostgreSQL.** Item status transitions use conditional updates, which makes resume after restart (Req 2.13) and exactly-once completion straightforward.
- **Tenant scoping everywhere.** Every tenant-owned table has a `tenant_id`; single-tenant installs use one implicit default Tenant. MSP_Mode is a configuration flag, not a fork.

## Architecture

```mermaid
flowchart TB
  subgraph Clients
    UI[React/TS SPA<br/>Wizard, dashboards, Chat UI]
    CLI[CLI ocm]
    GIT[Git repo<br/>Runbooks]
  end
  subgraph API[FastAPI API service]
    AUTH[AuthN/AuthZ + Tenant scope]
    REST[REST v1 + SSE]
    WIZ[Migration_Wizard backend]
    PLAN[Plan service + PlanApplier]
    RB[Runbook service + GitOps poller]
    CHAT[Chat_Assistant + Assistant_Actions]
  end
  subgraph Automation[Automation / orchestration layer]
    AIP[AI planner]
    RULES[Rule-based planner + matcher]
    HEAL[Self-healing controller]
    VAL[Validation_Service]
    TC[Throughput_Controller]
    SCH[Scheduler]
    COST[Cost_Estimator]
  end
  subgraph Workers[Celery workers, region-labeled]
    ENG[Migration_Engine tasks]
    CF[Connector framework + plugins]
  end
  AIA[AI_Assistant] --> GW[AI_Gateway<br/>Metadata_Allowlist + Residency]
  GW --> LLM{LLM_Provider: Ollama default / OpenAI / Anthropic}
  UI & CLI --> AUTH --> REST
  GIT --> RB
  REST --> WIZ & PLAN & RB & CHAT
  WIZ --> RULES & AIP & COST
  AIP & HEAL & CHAT --> AIA
  PLAN --> SCH
  SCH --> R[(Redis)]
  R --> ENG
  ENG --> CF --> P[Storage / Mail / Chat / Database providers]
  ENG --> HEAL & VAL
  TC --> ENG
  ENG & API --> PG[(PostgreSQL)]
  API --> CS[(Credential_Store)]
  PG --> AUD[(Audit_Log append-only)]
```

### Automation flow

```mermaid
flowchart LR
  S[Select source + destination] --> A[Authorize Connectors]
  A --> D[Discover + Assessment_Report]
  D --> M[Map users/permissions<br/>exact email -> AI proposals]
  M --> B[Build Migration_Plan<br/>Batches, initial pass, deltas, cutover]
  B --> E[Cost_Estimator]
  E --> R[Review + edit]
  R --> PA{Plan_Approval<br/>bound to plan hash}
  PA --> X[PlanApplier: create jobs + schedules]
  X --> RUN[Execution]
  RUN -->|item failed| H[Self-healing loop]
  H -->|allowlisted action| RUN
  H -->|not allowlisted| HOLD[Hold for confirmation]
  RUN -->|batch done| V[Validation loop]
  V -->|mismatch, retries left| RUN
  V --> REP[Validation report]
  R -.edit after approval.-> PA
```

The same flow serves the wizard (6 screens: Connect, Discover, Map, Plan, Estimate, Approve), Runbook apply from CLI, GitOps commits, and Chat_Assistant drafts. Each entry point stops at `PendingApproval`.

### Self-healing loop

1. A Migration_Item reaches `failed` after Connector-level retries (Req 1.5, 2.12).
2. `ErrorClassifier` assigns an error class using rules (error code, HTTP status, provider error string). If no rule matches and an LLM_Provider is available, the AI_Assistant classifies from metadata (error code, path, size, MIME type).
3. `RemediationPolicy` looks up the class in the active Remediation_Allowlist version. A hit executes the action and re-queues the item; a miss creates a `held` remediation awaiting confirmation.
4. Each attempt writes an Audit_Log entry with actor `self-healing`. After 3 failed attempts of the same action on one item, the item is marked failed permanently.

### Validation loop

When a Batch or job finishes, `Validation_Service` enumerates the destination scope, compares counts, sizes, structure, hashes (where both sides expose them), and permissions, and classifies each item `matched | mismatched | missing`. With auto-retry enabled, mismatched and missing items re-queue until the per-item validation retry count is exhausted.

## Components and Interfaces

### Phase 1: Core engine, deployment, API/CLI

**Connector interface** (Req 1.1). All provider access goes through this abstract base. Content flows only as async byte-chunk iterators and never touches the AI path.

```python
class Connector(ABC):
    interface_version: ClassVar[str]          # semver, checked at plugin load (Req 4.2)
    kind: ClassVar[Literal["storage", "mail", "chat", "database"]]
    capabilities: ClassVar[set[Capability]]   # HASH, VERSIONS, TIMESTAMPS, CHANGE_FEED, IMPORT_MODE, CDC, ...

    async def authorize(self, ctx: AuthContext) -> TokenSet: ...
    async def refresh(self, tokens: TokenSet) -> TokenSet: ...
    def enumerate(self, scope: Scope) -> AsyncIterator[ItemMeta]: ...
    def read(self, item: ItemMeta, chunk_size: int) -> AsyncIterator[bytes]: ...
    async def write(self, parent: DestRef, meta: ItemMeta,
                    data: AsyncIterator[bytes], opts: WriteOptions) -> WriteResult: ...
    async def read_permissions(self, item: ItemMeta) -> list[Permission]: ...
    async def write_permissions(self, ref: DestRef, perms: list[Permission],
                                notify: bool) -> list[PermissionResult]: ...
    async def delete(self, ref: DestRef) -> None: ...            # used by rollback and deletion-sync only
    async def restore_version(self, ref: DestRef, version_id: str) -> None: ...
    def changes(self, cursor: str | None) -> AsyncIterator[Change]: ...   # optional, CHANGE_FEED
    def limits(self) -> ProviderLimits: ...   # path length, invalid chars, max file size
```

`ConnectorClient` wraps every connector call: it refreshes tokens when `expires_at - skew <= now` (Req 1.4), honors `Retry-After` or applies exponential backoff with jitter capped at a configured max (Req 1.5), reports rate-limit events to the Throughput_Controller, and on refresh failure pauses affected jobs and notifies (Req 1.6).

**Credential_Store** (Req 1.2-1.3, 30.2). AES-256-GCM envelope encryption. A key-encryption key (KEK) comes from env, a secrets manager, or the auto-generated key (Req 27.4). Each Tenant has a data-encryption key (DEK) wrapped by the KEK; the AAD includes `tenant_id` and `connector_id`, so a ciphertext decrypts only in its own Tenant.

**Migration_Engine** (Req 2). Celery tasks:

- `enumerate_job(job_id)` streams `ItemMeta` into `migration_items` with `ON CONFLICT (job_id, source_id) DO NOTHING`, so re-enumeration is idempotent (Req 2.2, 2.13).
- `dispatch(job_id)` claims `pending` items with `SELECT ... FOR UPDATE SKIP LOCKED`, bounded by the job's concurrency token bucket in Redis (Req 2.14).
- `transfer_item(item_id)`: resolves the destination path through `PathPolicy`, picks the converter, streams chunks through a bounded `ChunkBuffer` (default 8 MiB, never spilled to disk; Req 2.9, 14.5), uses resumable sessions for files >= 1 GiB (Req 2.10), verifies size and hash (Req 2.8), records a `WriteRecord` for rollback (Req 8.1), applies permissions, and transitions the item with `UPDATE ... WHERE status='in_progress' AND attempt=:a`.
- Retries: `attempt < max_retries` (default 3) re-queues with backoff; otherwise `failed` and hand-off to self-healing (Req 2.12).
- `PathPolicy.sanitize(name, limits, rule)` replaces invalid characters and stores `original_name` (Req 2.6). `PathPolicy.check_length` returns `PATH_TOO_LONG` when the full destination path exceeds the limit (Req 2.7).
- `FormatConverter` maps Google native types to DOCX/XLSX/PPTX and, when enabled, Office to Google native (Req 2.4-2.5). Version history is transferred oldest-first when both sides have `VERSIONS` (Req 2.11).
- Control commands (pause/resume/cancel) set a job flag in Redis and PostgreSQL; dispatchers check it before each claim, giving <= 30 s latency (Req 9.4).

**Deployment** (Req 27). `docker compose up` starts `api`, `worker`, `beat`, `postgres`, `redis`, and `bootstrap`. The `bootstrap` init container generates missing secrets into a protected volume (or a Kubernetes Secret under Helm), and is a no-op when secrets exist. The API runs Alembic `upgrade head` under a PostgreSQL advisory lock before readiness reports OK. A first-run flag routes the SPA to the setup wizard (first Admin, TLS, notifications, optional LLM_Provider). `backup` is a beat task running `pg_dump`, encrypting with age/AES using the KEK, and pruning to the newest N (default 7). `ocm backup restore <id>` restores. Workers scale with `docker compose up --scale worker=N` or the Helm `worker.replicas` value. `/healthz`, `/readyz`, and `/metrics` (Prometheus) are public.

**REST API and CLI** (Req 22.1-22.2, 26.6). All SPA calls go through `/api/v1`; a CI test asserts that every frontend API client call has an OpenAPI operation. The CLI `ocm` (Python, Typer) authenticates with role-scoped API tokens and provides `plan create|validate|diff|apply`, `job run|pause|resume|cancel`, `report get`, `batch rollback`, `backup restore`.

**Security** (Req 26). Local accounts (Argon2id) and OIDC. RBAC roles Admin, Operator, Viewer (+ MSP Administrator in MSP_Mode). A route registry requires every route to declare `public=True` or a required permission; a test enumerates routes to enforce this. A structlog processor redacts keys matching token/secret patterns and drops any value typed `ContentBytes`.

**Audit_Log writer** (Req 12.4-12.5). Built in Phase 1 because later phases (plugin installs, mapping confirmation, rollback, plan approval) audit their actions. The `audit_log` table and an INSERT-only repository API write entries with a hash chain (`entry_hash = sha256(prev_hash || canonical_json(entry))`). Phase 6 adds database-level append-only enforcement and export.

**Frontend a11y/i18n** (Req 28). react-i18next with JSON locale bundles under `locales/<lang>/`; an ESLint rule (`i18next/no-literal-string`) blocks hardcoded strings. Missing keys fall back to `en`. `Intl` APIs format dates, numbers, and sizes. `dir="rtl"` is set from the locale and layouts use CSS logical properties. Components are built on accessible primitives (Radix UI); axe-core runs in Playwright tests, and keyboard-only e2e scripts cover the wizard.

### Phase 2: Additional storage clouds and Plugin_SDK

Connectors for SharePoint Online, Dropbox (team spaces via `Dropbox-API-Path-Root`), Box, Egnyte, and Citrix ShareFile implement the same interface, so any source/destination pair works (Req 3.1-3.2). `FeatureFallback` maps unsupported source types (Box Notes, Dropbox Paper, Google Forms) to `export:<format>` or `skip`, recorded on the item (Req 3.3). `MetadataColumnMapper` writes mapped source fields into SharePoint library columns (Req 3.4). Tenant-to-tenant jobs use two Connector instances of the same type with separate credentials (Req 3.5).

**Plugin_SDK** (Req 4.1-4.2, 4.4-4.6). Published as the `ocm-connector-sdk` Python package: interface ABC, reference `LocalFolderConnector`, a pytest conformance suite (`ocm-conformance`), and the packaging format: a wheel plus `ocm-plugin.toml` manifest (name, version, author, license, operations, `interface_version`, `platform_compat`) signed with Sigstore/minisign. `PluginInstaller` verifies the signature, checks `interface_version` compatibility (same major, minor <= Platform minor), runs the conformance metadata checks, and installs into a plugins volume. Unsigned install requires `allow_unsigned=true` plus explicit confirmation, audited. Workers discover plugins via entry points on start, so no rebuild is needed.

### Phase 3: User and permission mapping

`DirectoryImporter` pulls users and groups from each Connector (Req 5.1). `UserMapper` runs, in order: CSV import, manual entries, and case-insensitive exact email matching (Req 5.2). `MappingValidator` checks each destination identity exists and flags `invalid` (Req 5.3). The dispatcher joins items to their owner's mapping and skips items whose mapping is not `confirmed` and `valid` (Req 5.4). CSV export uses the same schema as import (Req 5.5).

`PermissionTranslator` uses a default `RoleTable` per provider pair (overridable per job). Roles are ranked (`reader < commenter < writer < owner`); unmapped roles fall to the highest destination role ranked at or below the source role, recorded as a downgrade (Req 6.2, 6.4). Principals without a valid mapping, or external principals when external sharing is disabled, are skipped and recorded (Req 6.1, 6.3). `notify=False` is passed on every permission write when notifications are disabled (Req 6.5).

### Phase 4: Delta migration and rollback

`DeltaPlanner` (Req 7.1-7.2) uses `Connector.changes(cursor)` when `CHANGE_FEED` is present, storing the cursor per job; otherwise it compares `modified_at` with the previous successful pass's high-water mark. A pass commits its cursor only on success. `ConflictResolver` applies `overwrite | keep_both | skip` (Req 7.3). With deletion-sync enabled, source deletions produce destination deletes recorded as `WriteRecord(kind="deleted")` (Req 7.4).

`RollbackService` (Req 8). Each write records `WriteRecord(dest_id, action=created|overwritten, prior_version_id, applied_permission_ids, notification_sent)`. `preview(batch)` partitions items into reversible and irreversible: created items are reversible; overwritten items are reversible only with `prior_version_id`; any `notification_sent` is irreversible for that side effect. `execute(batch)` after confirmation deletes created objects, restores prior versions, removes applied permissions, and writes a rollback report and an Audit_Log entry with outcome counts.

### Phase 5: Scheduling and adaptive throughput

`Scheduler` (Req 9) is a celery-beat custom scheduler reading `schedules` from PostgreSQL. It supports `at`, `cron`, and `window(start, end, days)` in an IANA time zone using `zoneinfo` and `croniter` (DST-safe). At window end, it sets the job's `pause_requested` flag; in-flight items finish and no new ones are claimed (Req 9.2).

`Throughput_Controller` (Req 10) runs an AIMD-style loop every 10 s per (provider account, Connector):

```python
def step(state: TCState, window: Metrics, cfg: TCConfig) -> TCState:
    if window.requests and window.rate_limited / window.requests > cfg.threshold:   # default 0.02 over 60s
        new = max(cfg.min, state.concurrency // 2)
        trigger = "rate_limit"
    elif state.quiet_seconds >= cfg.quiet_interval and state.concurrency < cfg.max:   # default 120s
        new = state.concurrency + cfg.step
        trigger = "quiet"
    else:
        return state
    return state.with_concurrency(clamp(new, cfg.min, cfg.max), trigger)
```

The account budget is a Redis semaphore shared across all jobs using that account; per-job limits draw from it (Req 10.4). Every change writes a `concurrency_events` row (Req 10.5).

### Phase 6: Assessment, reports, validation, audit, compliance, cost

`AssessmentService` (Req 11) calls only `enumerate` and `read_permissions`; a guard connector wrapper raises if `read` is called during assessment. It computes counts by type, total/per-user size, top-N largest, version counts, unsupported items with fallback, path violations from `PathPolicy`, shared links/external shares, and risks (unmapped users, downgraded roles, quota shortfall from destination `quota()`). Export via CSV and PDF (WeasyPrint).

`Report_Service` (Req 12.1-12.3) builds job summaries and item reports from SQL aggregates and exports CSV/PDF. Live progress streams over SSE every 5 s (Req 12.6). Notifier sends email (SMTP) or signed webhooks on terminal states (Req 12.7).

`AuditLog` hardening (Req 12.4-12.5). The Phase 1 hash-chained writer gains an `INSERT`-only grant for the app role and a trigger that raises on `UPDATE`/`DELETE`. The API exposes no update or delete routes; the export endpoint writes CSV or JSON Lines and returns a SHA-256 digest of the file (Req 14.6).

`Validation_Service` (Req 13) is described in the validation loop above. Permission comparison diffs applied destination permissions against the expected output of `PermissionTranslator`. Database tables use row counts and per-table checksums (Req 29.5).

Compliance (Req 14). Workers start with a `REGION` label and consume region queues `q.<region>`; `JobRouter` routes a job only to queues permitted by the Tenant's Residency_Policy and refuses to start a job when no permitted region has workers (Req 14.1). The AI_Gateway applies the same policy to LLM_Providers (Req 14.2). HTTP clients enforce `ssl.TLSVersion.TLSv1_2` minimum (Req 14.3). Backups are encrypted (Req 14.4). `ChunkBuffer` is released in a `finally` block on every terminal transition (Req 14.5). `RetentionJob` deletes item-level rows older than the retention period and never touches `audit_log` (Req 14.7).

`Cost_Estimator` (Req 25.2-25.4). Inputs: plan bytes and item counts per Connector, historical throughput per provider (bytes/s and items/s per worker), worker count, and Throughput_Controller max. `duration = max(bytes/throughput_bytes, items/throughput_items) / effective_workers`; compute hours = duration x workers; egress = bytes read from source clouds that bill egress. With unit prices, cost = compute_hours x compute_price + egress_gb x egress_price. Completed jobs record actuals next to the estimate.

### Phase 7: Email

Mail_Connectors: Gmail (Gmail API, raw RFC 822 import with `internalDateSource=dateHeader`), Exchange Online (Graph MIME import with extended properties for received time and read flag), and IMAP source (IMAP4 over TLS, `UIDVALIDITY`/`UID` tracking). Calendar and contacts via Calendar/People and Graph APIs (Req 15.1-15.2). `LabelStrategy` options: `first_label_as_folder`, `nested_path`, `category_plus_inbox`; each label deterministically yields one folder path (Req 15.3). Filters are SQL-like predicates over `received_at` and folder (Req 15.5). Delta passes skip messages whose normalized `Message-ID` already exists in the destination index for that mailbox (Req 15.6).

### Phase 8: Chat

Slack (source, Conversations API and export), Teams (source via Graph export APIs; destination via migration mode `channel.migrationMode=inProgress`, then `completeMigration`), Google Chat (source and destination; import mode spaces) (Req 16.1, 16.4-16.5). `ChannelMapper` maps source channels/spaces to destination team+channel or space (Req 16.3). Messages are written in timestamp order with parent links so threads keep their parent (Req 16.2). An author without a valid mapping posts as the fallback account with an "Originally posted by <name>" prefix (Req 16.6). Teams attachments upload to the channel's SharePoint folder and are linked from the message (Req 16.7).

### Phase 9: SaaS management

`SaaS_Manager` reads OAuth grants and SSO apps from Google Workspace Admin SDK and Microsoft Graph (`oauth2PermissionGrants`, `servicePrincipals`), license assignments (`subscribedSkus`, `assignedLicenses`; Google License Manager), and sign-in activity (Req 17.1-17.2). A license is inactive when `last_sign_in` is null or older than N days (default 90) (Req 17.3). Offboarding is a plan of steps (transfer job, license removal, suspension) that goes through the same confirmation gate (Req 17.4). Monthly inactive cost = sum of entered per-license prices for inactive licenses (Req 17.5).

### Phase 10: AI layer and automation

**AI_Gateway** (Req 18, 19, 14.2). The only module allowed to import LLM client libraries (enforced by an import-linter contract). Payloads are typed Pydantic models whose fields carry a `FieldKind` tag (`metadata` or `content`).

```python
class AIGateway:
    def send(self, task: AITask, payload: dict, actor: Actor) -> AIResponse:
        allow = self.allowlists.active(actor.tenant_id)          # versioned Metadata_Allowlist
        provider = self.router.pick(actor.tenant_id)             # Ollama default; residency-filtered
        if provider is None:
            raise AIUnavailable()
        forwarded, removed = filter_payload(payload, allow, self.max_len)
        self.audit.record("ai_request", actor, provider=provider.name,
                          fields=sorted(field_paths(forwarded)), removed=sorted(removed))
        return provider.complete(task.prompt_template, forwarded, task.output_schema)

def filter_payload(payload, allow, max_len) -> tuple[dict, list[str]]:
    """Keeps only allowlisted field paths, rejects content-kind fields,
    truncates strings to max_len. Pure function."""
```

`filter_payload` drops any field whose schema kind is `content` or whose name is in the denylist (`body`, `bytes`, `text`, `attachment`, `row_values`, `document`) regardless of allowlist contents; the allowlist validator also refuses to save such names (Req 18.4). Allowlist edits create a new version (Req 18.8). `LLMRouter` uses Ollama unless an external provider is enabled with an API key; enabling one requires a confirmation showing the allowlist fields (Req 19.1-19.3). When the provider is unreachable, AI endpoints return `503 AI_UNAVAILABLE` and UI features show as unavailable; nothing else depends on the gateway (Req 18.7, 19.4).

**AI_Assistant features** (Req 20). Each feature is a function `(metadata input) -> schema-validated output`; outputs failing validation are discarded with an error shown (Req 20.7).

- `propose_user_mappings`: inputs only users unmatched by exact email; returns `(source_id, dest_id, confidence in [0,1])` (Req 20.1).
- `propose_plan`: Batches, duration, risks from counts, sizes, types, path stats (Req 20.3). A post-processor ensures Batches partition the scope.
- `diagnose_failures`: groups failures by `(error_code, normalized_pattern)` and proposes per-group actions (Req 20.4).
- `optimize_schedule`: windows and concurrency from `concurrency_events` and throughput history (Req 20.5).
- `draft_job_from_text`: natural language -> `MigrationJobDraft` (Req 20.6).

**ApprovalGate** (Req 20.2, 21.7-21.8, 29.7). Every AI-proposed or destructive action is a `PlannedAction` in a plan. `PlanApplier.apply(plan_id)` requires a `PlanApproval` whose `plan_hash` equals `sha256(canonical_json(plan.actions))`. Editing a plan creates a new version with a new hash, so prior approvals no longer match. Per-action confirmations are a single-action plan with the same mechanism.

**Migration_Wizard** (Req 21). Screens: (1) Connect source and destination, (2) Discover + Assessment_Report, (3) Review mappings (exact email first, then AI or rule-based fuzzy name matching), (4) Plan (Batches, initial pass, delta schedule, Cutover), (5) Estimate + destructive options, (6) Approve. All proposals are editable on their screen. With no LLM_Provider, `RuleBasedPlanner` batches by owner and size (target 50 GB per Batch), schedules nightly deltas, and sets Cutover after the third delta.

**Runbooks and GitOps** (Req 22.3-22.8). Runbook YAML (`apiVersion: ocm/v1`, `kind: Runbook`) with a published JSON Schema. Connectors and secrets are referenced by name (`connectorRef: gws-prod`); the schema has no fields for tokens or Content, and the serializer rejects values matching secret patterns. `RunbookService.parse` returns errors with JSON-pointer/YAML paths (`/spec/batches/2/scope`). `diff(runbook, state)` produces add/change/remove operations shown before apply. Built-in Runbooks ship in `runbooks/builtin/`. `GitOpsPoller` fetches a configured repository branch (read-only deploy key) every N minutes; a changed Runbook commit creates a `pending_approval` plan tagged with the commit SHA.

**Self-healing** (Req 23). Described in the self-healing loop above. Default Remediation_Allowlist actions: `rename_invalid_chars`, `shorten_path`, `requeue_with_backoff`, `refresh_token`, `retry_transient`. `RemediationAllowlistValidator` rejects any action whose `effects` include `delete` or `permission_change` (Req 23.4). Allowlist edits are versioned and audited (Req 23.7).

**Chat_Assistant** (Req 24). The LLM selects from a registry of `AssistantAction(name, http_method, path, params_schema, required_permission, requires_confirmation)`: `create_plan_draft`, `list_jobs`, `get_job_status`, `pause_job`, `resume_job`, `generate_report`, `run_assessment`, plus confirm-required `apply_plan`, `cancel_job`, `rollback_batch`. The executor calls the REST API with the requester's own token, so RBAC applies unchanged. Unknown actions or insufficient role produce a decline with the reason. Conversation context goes through the AI_Gateway; message history sent to the LLM contains the Administrator's chat text and metadata fields only, and never item Content. Every invocation is audited.

### Phase 11: Database migration, MSP_Mode, Connector_Registry

**Database_Connectors** (Req 29). PostgreSQL (psycopg), MySQL, SQL Server (pyodbc), MongoDB (pymongo). Schema is introspected into a neutral `SchemaModel` (tables, columns, types, indexes, constraints, views, sequences). `TypeMapper` holds a total mapping per engine pair with explicit fallbacks; objects without equivalents go to the Assessment_Report (Req 29.4). The AI schema mapper receives only `SchemaModel` metadata through the AI_Gateway (Req 29.3). Data copies in keyset-paginated batches (or `COPY` for PostgreSQL). Validation uses row counts and an order-independent checksum (XOR/sum of per-row SHA-256 over canonical row encoding) computed on each side (Req 29.5). CDC delta passes use logical replication (PostgreSQL), binlog (MySQL), CDC tables (SQL Server), and change streams (MongoDB) (Req 29.6). Writing into a destination with name-matching objects is a `PlannedAction(destructive=True)` (Req 29.7).

**MSP_Mode** (Req 30). `TenantContext` middleware resolves the active Tenant from the session; every repository query filters by `tenant_id`, and PostgreSQL row-level security policies (`tenant_id = current_setting('ocm.tenant')`) enforce it as a second layer. Cross-tenant references return `403 TENANT_MISMATCH`. MSP Administrators create Tenants and switch the active Tenant (audited). Per-Tenant DEKs, worker quotas (Redis semaphore per Tenant), usage reports, and branding (logo, name in reports and UI theme). With MSP_Mode disabled, a single default Tenant exists and Tenant UI is hidden.

**Connector_Registry** (Req 4.3). A static JSON index (Git-hosted, signed) listing name, version, author, license, operations, platform compatibility, and signature URL; the UI browses it and installs through `PluginInstaller`.

## Data Models

PostgreSQL tables (all tenant-owned tables carry `tenant_id UUID NOT NULL`, indexed, with RLS).

```python
class Tenant(Base):            # id, name, slug, branding_logo, branding_name, worker_quota, residency_policy_id, dek_wrapped, created_at
class User(Base):              # id, tenant_id, email, password_hash|null, oidc_sub|null, role: Admin|Operator|Viewer|MSPAdmin
class ApiToken(Base):          # id, user_id, role, hash, expires_at
class ConnectorInstance(Base): # id, tenant_id, name, type, plugin_version, config_json, credential_id
class Credential(Base):        # id, tenant_id, ciphertext, nonce, aad, expires_at
class Plugin(Base):            # id, name, version, author, license, interface_version, signature_status, installed_at

class MigrationPlan(Base):     # id, tenant_id, version, origin: wizard|ai|runbook|gitops|chat|manual,
                               # source_ref, actions_json, plan_hash, status: draft|pending_approval|approved|applied|superseded,
                               # runbook_id|null, git_commit|null, estimate_json, created_by
class PlanApproval(Base):      # id, plan_id, plan_version, plan_hash, approved_by, approved_at
class Runbook(Base):           # id, tenant_id, name, version, yaml_text, schema_version, builtin: bool

class MigrationJob(Base):      # id, tenant_id, plan_id, kind: storage|mail|chat|database, source_conn, dest_conn,
                               # scope_json, options_json, status, concurrency_min/max, adaptive: bool,
                               # self_healing: bool, delta_cursor, last_pass_at
class Batch(Base):             # id, job_id, name, status, validated_at
class MigrationItem(Base):     # id, job_id, batch_id, source_id, source_path, dest_path, original_name, type, size,
                               # source_hash, dest_hash, status: pending|in_progress|done|failed|skipped|held,
                               # attempt, error_code, owner_source_user; UNIQUE(job_id, source_id)
class WriteRecord(Base):       # item_id, dest_id, action: created|overwritten|deleted, prior_version_id, applied_permission_ids[], notification_sent
class UserMapping(Base):       # id, tenant_id, job_id, source_identity, dest_identity, origin: csv|manual|email|ai, confidence, status: proposed|confirmed|invalid
class PermissionResult(Base):  # item_id, principal, source_role, dest_role, outcome: applied|skipped_external|skipped_unmapped|downgraded

class Schedule(Base):          # id, job_id, kind: at|cron|window, expr, tz, window_start, window_end, next_run_at
class ConcurrencyEvent(Base):  # ts, connector_account, old, new, trigger
class Remediation(Base):       # id, item_id, error_class, action, allowlist_version, status: executed|held|failed|succeeded, attempts
class RemediationAllowlist(Base): # version, tenant_id, entries_json: [{error_class, action, effects[]}], created_by
class MetadataAllowlist(Base): # version, tenant_id, fields[], max_len, created_by
class ValidationResult(Base):  # item_id, outcome: matched|mismatched|missing, reason, requeued: bool
class Report(Base):            # id, job_id, kind: assessment|job|item|validation|permission|rollback|usage, file_uri, digest
class CostEstimate(Base):      # plan_id, duration_s, compute_hours, egress_bytes, currency, cost, actual_*
class SaaSApp / License(Base): # tenant_id, provider, app_id|sku, user, last_sign_in, inactive: bool, unit_price
class ResidencyPolicy(Base):   # id, tenant_id, allowed_regions[]
class AuditEntry(Base):        # id BIGSERIAL, tenant_id, ts, actor, action, details_json, prev_hash, entry_hash  (INSERT only)
```

Runbook (YAML) shape:

```yaml
apiVersion: ocm/v1
kind: Runbook
metadata: { name: gws-to-m365-full-tenant, version: 3 }
spec:
  source: { connectorRef: gws-prod, scope: { users: all, sharedDrives: all } }
  destination: { connectorRef: m365-prod }
  mappings: { users: { strategy: [email, ai] }, roles: default }
  batches: { strategy: by-owner, targetSizeGB: 50 }
  options: { conversion: office, versions: true, externalSharing: false, notifications: false, selfHealing: true, adaptiveThroughput: true }
  schedule: { initial: "2026-03-01T22:00", tz: Europe/Berlin, deltas: "0 22 * * *", cutover: "2026-03-08T22:00" }
```

## Error Handling

| Condition | Handling | Req |
|---|---|---|
| Rate limit (429/503 with Retry-After) | Wait specified delay, else exponential backoff with jitter; report to Throughput_Controller | 1.5, 10.2 |
| Token expired | Refresh before call; refresh failure pauses jobs, notifies | 1.4, 1.6 |
| Invalid chars / long path | Sanitize and record original; `PATH_TOO_LONG` failure, eligible for `shorten_path` remediation | 2.6, 2.7, 23.2 |
| Size/hash mismatch | Item failed `INTEGRITY_MISMATCH`, retried, then validation re-queue | 2.8, 13.4 |
| Worker crash | Celery `acks_late`; `in_progress` items older than lease timeout reset to `pending` | 2.13 |
| Unsupported feature | Fallback export or skip, recorded | 3.3 |
| Plugin signature/version failure | Install refused with reason | 4.2, 4.4 |
| Invalid/unconfirmed mapping | Items held out of execution | 5.3, 5.4 |
| Irreversible rollback item | Listed in preview and report | 8.4 |
| No permitted region worker | Job stays `blocked_residency`, Administrator notified | 14.1 |
| AI output schema failure | Discarded, validation error shown | 20.7 |
| LLM unavailable | `AI_UNAVAILABLE`; wizard uses rule-based planner | 19.4, 21.9 |
| Non-allowlisted field in AI payload | Dropped and audited; content-kind fields always rejected | 18.3, 18.4 |
| Remediation not allowlisted | `held` for confirmation | 23.3 |
| Remediation fails 3 times | Item failed, remediation stopped | 23.6 |
| Plan changed after approval | Hash mismatch, new approval required | 21.8 |
| Runbook schema errors | Rejected with each YAML path | 22.8 |
| Chat action unknown / role insufficient | Declined with reason | 24.4 |
| Cross-tenant reference | `403 TENANT_MISMATCH` | 30.4 |
| Audit update/delete attempt | Rejected (no route; DB trigger raises) | 12.5 |

Errors use a common envelope `{code, message, details, request_id}`; messages are localized via i18n keys.

## Correctness Properties

*A property is a characteristic or behavior that should hold true across all valid executions of a system-essentially, a formal statement about what the system should do. Properties serve as the bridge between human-readable specifications and machine-verifiable correctness guarantees.*

Reflection notes: per-field report checks (12.1, 12.2, 11.2-11.6) are combined into aggregate-equals-model checks; allowlist filtering, Content rejection, truncation, and audit (18.2-18.6, 24.5, 29.3) form one gateway check plus a truncation check; rollback preview (8.5) is covered by the partition check (8.4); approval gating for AI, destructive, and database-overwrite actions (20.2, 21.7, 21.8, 29.7) is one check; both allowlist versioning criteria (18.8, 23.7) are one check; CSV import/export (5.2, 5.5) is one round trip.

### Property 1: Credential encryption round trip and tenant binding

For any secret and any two Tenants A and B, decrypting the ciphertext of the secret encrypted for Tenant A with Tenant A's key returns the original secret, the ciphertext does not contain the plaintext, and decryption under Tenant B's key fails.

**Validates: Requirements 1.3, 30.2**

### Property 2: Token refreshed before use

For any token expiry time and any call time, when the call time is at or past expiry minus the skew, the ConnectorClient invokes refresh before the provider call; otherwise it does not refresh.

**Validates: Requirements 1.4**

### Property 3: Retry delay selection

For any rate-limit response, the retry delay equals the provider-specified delay when present, and otherwise lies within the exponential backoff bounds for that attempt number.

**Validates: Requirements 1.5**

### Property 4: Enumeration produces one item per node and is idempotent

For any source tree, enumerating it once or several times yields exactly one Migration_Item per file and folder.

**Validates: Requirements 2.2**

### Property 5: Structure preservation across connector pairs

For any source tree and any pair of in-memory Storage_Connectors, after migration the destination has the same hierarchy and (sanitized) names, and timestamps match wherever the destination supports setting them.

**Validates: Requirements 2.3, 3.2**

### Property 6: Name sanitization

For any file name and destination limits, the sanitized name contains no destination-invalid characters, sanitizing it again leaves it unchanged, and the original name is recorded whenever it changed.

**Validates: Requirements 2.6**

### Property 7: Path length check

For any destination path and limit, the item fails with PATH_TOO_LONG if and only if the path length exceeds the limit.

**Validates: Requirements 2.7**

### Property 8: Integrity verification

For any transfer result, the item is marked done only if destination size equals source size and, when both hashes exist, the hashes are equal.

**Validates: Requirements 2.8**

### Property 9: Bounded chunk buffer and release

For any file size and chunk size, the bytes held by the ChunkBuffer never exceed the chunk size, nothing is written to disk, and after any terminal item state the buffer holds no data.

**Validates: Requirements 2.9, 14.5**

### Property 10: Upload strategy selection

For any file size, the resumable upload session is used if and only if the size is at least 1 GiB (or the provider's simple-upload limit is lower).

**Validates: Requirements 2.10**

### Property 11: Bounded retries

For any sequence of failures and configured retry count N, an item is attempted at most N+1 times and is marked failed exactly when all attempts fail.

**Validates: Requirements 2.12**

### Property 12: Resume without re-transfer

For any job and any interruption point, resuming completes every remaining item and never re-transfers an item that was already done.

**Validates: Requirements 2.13**

### Property 13: Concurrency limit respected

For any schedule of task executions, the number of in-flight items for a job never exceeds its current concurrency limit, and the sum across jobs sharing a provider account never exceeds the account budget.

**Validates: Requirements 2.14, 10.4**

### Property 14: Unsupported feature fallback recorded

For any source item whose type is unsupported by the destination, the configured fallback (export or skip) is applied and recorded in the item report.

**Validates: Requirements 3.3**

### Property 15: Plugin compatibility and signature checks

For any plugin manifest and Platform version, installation succeeds only if the interface version is compatible and the signature verifies (or unsigned install is enabled and confirmed); any tampered package is rejected.

**Validates: Requirements 4.2, 4.4**

### Property 16: Registry entries complete

For any Connector_Registry entry, the listing contains name, version, author, license, supported operations, and compatible Platform versions.

**Validates: Requirements 4.3**

### Property 17: User mapping CSV round trip and email matching

For any set of User_Mappings, exporting to CSV and importing yields the same mappings; and for any directories, exact email matching pairs users whose emails are equal ignoring case and no others.

**Validates: Requirements 5.2, 5.5**

### Property 18: Invalid or unconfirmed mappings gate execution

For any job, mappings whose destination account does not exist are flagged invalid, and no item owned by a user with an invalid or unconfirmed mapping is dispatched.

**Validates: Requirements 5.3, 5.4**

### Property 19: Permission translation

For any source permission set, role table, and options: permissions are applied only for principals with a valid mapping; external principals are skipped and recorded when external sharing is disabled; an unmapped role becomes a destination role ranked at or below the source role and is recorded as a downgrade; and every write carries notify=false when notifications are disabled.

**Validates: Requirements 6.1, 6.3, 6.4, 6.5**

### Property 20: Delta selects exactly changed items

For any source history between two passes, the Delta_Pass transfers exactly the items created or modified since the previous successful pass, and the change-feed and timestamp strategies select the same set on the same history.

**Validates: Requirements 7.1, 7.2**

### Property 21: Conflict policy and deletion sync

For any modified item that exists at the destination, the result matches the policy (overwrite replaces, keep_both adds a second item, skip leaves it unchanged); with deletion-sync enabled exactly the source-deleted items are removed, and with it disabled none are.

**Validates: Requirements 7.3, 7.4**

### Property 22: Rollback restores reversible state and partitions the batch

For any Batch, the reversible and irreversible sets in the preview partition the Batch; and after migrating then rolling back, every reversible item's destination (existence, prior version, permissions) equals its pre-migration state.

**Validates: Requirements 8.1, 8.2, 8.3, 8.4, 8.5**

### Property 23: Schedule evaluation in time zone

For any cron or window schedule, time zone, and current instant (including DST transitions), the next run is strictly after now and matches the expression in the schedule's time zone; and a window end sets the pause flag so no new items are claimed after it.

**Validates: Requirements 9.1, 9.2, 9.3**

### Property 24: Throughput controller bounds and steps

For any sequence of metrics windows, concurrency stays within [min, max]; it decreases whenever the rate-limit ratio exceeds the threshold, increases by exactly one step after the quiet interval when below max, and every change is recorded with old value, new value, and trigger.

**Validates: Requirements 10.1, 10.2, 10.3, 10.5**

### Property 25: Assessment is metadata-only and accurate

For any source scope, producing an Assessment_Report never calls Connector read, and its counts, sizes, unsupported list, path violations, shares, and risks equal those computed by a reference model over the same metadata.

**Validates: Requirements 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, 29.4**

### Property 26: Report aggregates and CSV round trip

For any job item set, summary counts by status and bytes equal the sums of item records, and exporting item reports to CSV then parsing yields the same rows.

**Validates: Requirements 12.1, 12.2, 12.3**

### Property 27: Audit log is complete and append-only

For any sequence of administrative actions, job state changes, remediations, Assistant_Actions, and AI requests, each produces exactly one audit entry; any update or delete is rejected; and the hash chain verifies.

**Validates: Requirements 12.4, 12.5, 23.5, 24.6**

### Property 28: Validation classification and bounded re-queue

For any pair of source and destination states, each item is classified matched, mismatched, or missing according to counts, sizes, hashes, and expected permissions; the classes partition the scope; and with auto-retry each mismatched or missing item is re-queued at most the configured retry count.

**Validates: Requirements 13.1, 13.2, 13.3, 13.4, 13.5**

### Property 29: Residency routing

For any Residency_Policy, worker region set, and LLM_Provider set, jobs are routed only to workers in permitted regions and AI requests only to providers in permitted regions.

**Validates: Requirements 14.1, 14.2**

### Property 30: Audit export digest

For any audit time range, the exported file's SHA-256 equals the reported digest, and the export contains exactly the entries in the range.

**Validates: Requirements 14.6**

### Property 31: Retention purge

For any data set and retention period, after the purge no item-level row is older than the period, and all Audit_Log entries remain.

**Validates: Requirements 14.7**

### Property 32: Mail mapping, filters, and Message-ID idempotence

For any mailbox: each label maps deterministically to one folder under the chosen strategy; selected messages equal those matching the date and folder filters; sender, recipients, timestamps, and read state are preserved; and running a Delta_Pass twice adds no duplicate Message-IDs.

**Validates: Requirements 15.3, 15.4, 15.5, 15.6**

### Property 33: Chat threads, channel mapping, and fallback author

For any conversation set and channel mapping, every message lands in its mapped destination channel, every reply keeps its parent thread, and messages from authors without a valid mapping are posted by the fallback account with the original author name included.

**Validates: Requirements 16.2, 16.3, 16.6**

### Property 34: Inactive licenses and cost

For any license set, threshold, and prices, a license is flagged inactive exactly when it has no sign-in within the threshold, and the reported monthly cost equals the sum of prices of inactive licenses.

**Validates: Requirements 17.3, 17.5**

### Property 35: AI_Gateway forwards only allowlisted metadata

For any payload and Metadata_Allowlist, the forwarded payload contains only allowlisted field paths, contains no Content-kind field even if allowlisted, every removed field is recorded in the Audit_Log, and the audit entry lists the forwarded field names and destination provider.

**Validates: Requirements 18.1, 18.2, 18.3, 18.4, 18.6, 24.5, 29.3**

### Property 36: Gateway string truncation

For any allowlisted string field and maximum length, the forwarded value has length at most the maximum and is a prefix of the original.

**Validates: Requirements 18.5**

### Property 37: Allowlist versioning and remediation safety

For any sequence of Metadata_Allowlist or Remediation_Allowlist edits, each edit creates a new version number greater than all previous ones with an audit entry, and any Remediation_Allowlist containing an action with delete or permission-change effects is rejected.

**Validates: Requirements 18.8, 23.4, 23.7**

### Property 38: AI user-mapping proposals

For any pair of directories, AI proposals cover only source users unmatched by exact email, and every confidence score lies in [0, 1].

**Validates: Requirements 20.1, 21.3**

### Property 39: Approval gate bound to plan hash

For any Migration_Plan and edit sequence, PlanApplier applies an AI-proposed, destructive, or database-overwrite action only when a Plan_Approval or confirmation exists whose hash equals the current plan hash; any edit after approval prevents application until a new approval; and an applied plan's audit entry records the approved version.

**Validates: Requirements 20.2, 21.7, 21.8, 29.7**

### Property 40: Plans partition scope

For any scope metadata, Batches in a Migration_Plan (from the AI planner or the rule-based planner) are disjoint and their union equals the scope, and the plan includes an initial pass, a Delta_Pass schedule, and a Cutover time.

**Validates: Requirements 20.3, 21.4**

### Property 41: Failure grouping partition

For any set of failed items, the diagnosis groups are disjoint, cover every failed item, and each group contains items sharing one error code.

**Validates: Requirements 20.4**

### Property 42: Schema-invalid AI output is discarded

For any AI output that fails its output schema, no state change occurs and a validation error is returned.

**Validates: Requirements 20.7**

### Property 43: Runbook round trip, secret exclusion, and error paths

For any valid Migration_Plan, exporting to a Runbook and importing yields an equivalent plan; serialized Runbooks contain no token, secret, or Content values; and for any invalid Runbook every reported error includes the YAML path of the offending node.

**Validates: Requirements 22.3, 22.5, 22.8**

### Property 44: Runbook diff correctness

For any Runbook and Platform state, applying the computed diff to the state yields the Runbook's state, and the diff between a state and itself is empty.

**Validates: Requirements 22.6**

### Property 45: Self-healing executes only allowlisted actions, bounded

For any failed item, error class, and Remediation_Allowlist with self-healing enabled, an action executes automatically if and only if the class maps to an allowlisted action; otherwise it is held for confirmation; and after 3 failures of the same action the item is failed and no further remediation runs.

**Validates: Requirements 23.1, 23.3, 23.6**

### Property 46: Chat_Assistant respects role and confirmation

For any Assistant_Action request and Administrator role, the action runs only if it exists in the registry and the role permits it (otherwise it is declined with a reason), and apply, delete, cancel, and rollback actions run only after explicit confirmation.

**Validates: Requirements 24.1, 24.3, 24.4**

### Property 47: Cost estimate arithmetic

For any plan and unit prices, the estimated duration and egress are non-decreasing in plan bytes, and the estimated cost equals compute hours times compute price plus egress volume times egress price.

**Validates: Requirements 25.2, 25.3**

### Property 48: Authentication and RBAC enforcement

For any registered route and any role, unauthenticated requests are rejected unless the route is a health check, and authenticated requests succeed only if the role grants the route's permission.

**Validates: Requirements 26.1, 26.3, 26.6**

### Property 49: Logs exclude secrets and Content

For any log event containing tokens, secrets, or Content-typed values, the emitted log line contains none of those values.

**Validates: Requirements 26.5**

### Property 50: Bootstrap secrets idempotent

For any sequence of Platform starts, secrets are generated only on the first start and reused unchanged on every later start.

**Validates: Requirements 27.4**

### Property 51: Backup retention

For any sequence of backups and retention count N, after pruning exactly the newest min(N, total) backups remain.

**Validates: Requirements 27.7**

### Property 52: Locale fallback

For any community locale bundle, every key absent from the bundle renders the English string, and no key resolves to an empty or raw key identifier.

**Validates: Requirements 28.3, 28.4**

### Property 53: Database type mapping and checksums

For any source schema, the TypeMapper yields a destination type or an explicit fallback for every column; and for any table, the order-independent checksum is equal on source and destination exactly when they contain the same multiset of rows.

**Validates: Requirements 29.2, 29.5**

### Property 54: Tenant isolation and quotas

For any two Tenants and any request, resources of the other Tenant are never returned and any cross-tenant reference is rejected with an authorization error; and the number of running items for a Tenant never exceeds its worker quota.

**Validates: Requirements 30.1, 30.4, 30.5**

## Testing Strategy

**Property-based tests.** Python uses Hypothesis; TypeScript (i18n, a11y helpers, API client) uses fast-check. Each property test runs at least 100 examples and is tagged with a comment `Feature: open-cloud-migration, Property N: <title>`. Generators produce file trees (deep nesting, Unicode, invalid characters, long paths), permission sets, directories, mail sets with labels, chat threads, schemas and row sets, metrics windows, schedules across DST, payloads with nested and Content-kind fields, plans and edit sequences, and Runbooks. Engine properties run against in-memory fake Connectors (`FakeStorage`, `FakeMail`, `FakeChat`, `FakeDB`) that implement the Connector interface with configurable capabilities and fault injection (rate limits, crashes, hash mismatches). Stateful properties (resume, throughput, approval gate, rollback) use Hypothesis `RuleBasedStateMachine`.

**Unit tests (examples and edge cases).** Format conversion table (Req 2.4-2.5), SharePoint metadata columns (3.4), unsigned plugin confirmation (4.5), refresh-failure pause (1.6), rollback audit entry (8.6), notifications (12.7), external LLM confirmation (19.3), wizard fallback without LLM (21.9), built-in Runbooks validating against the schema (22.4), Chat_Assistant action set (24.2), setup wizard (27.6), RTL and locale formatting (28.5-28.6), MSP tenant switch audit and branding (30.3, 30.6), single-tenant default (30.7).

**Integration tests.** Provider sandboxes behind recorded fixtures (VCR) and nightly live runs for OAuth flows and each Connector (1.2, 2.1, 3.1, 15.1, 16.1, 17.1-17.2, 29.1, 29.6), Teams and Google Chat import modes (16.4-16.5), GitOps poller against a local Git server (22.7), plugin hot-load after worker restart (4.6), control latency under 30 s (9.4), migrations-before-ready (27.5).

**Smoke and static checks.** `docker compose up` and `helm install` on kind reach ready (27.1-27.3, 27.8-27.10); TLS minimum version (14.3); encrypted backups (14.4); import-linter contract that only the AI_Gateway imports LLM clients (18.1); OpenAPI coverage of all SPA calls (22.1); ESLint no-literal-string (28.3); OSI license file check (25.1).

**Frontend.** Playwright e2e with axe-core for WCAG 2.1 AA (28.1) and keyboard-only scripts through the full wizard, asserting at most 6 screens (21.10, 28.2).

## Advantages over CloudFuze

| Edge | Delivering component(s) |
|---|---|
| Free, open source, no per-user or per-GB fees | OSI license; all features in one distribution (Req 25.1) |
| Real infrastructure cost known in advance | Cost_Estimator with estimate vs. actual reporting (Req 25.2-25.4) |
| Content never passes through a third party | Self-hosted Migration_Engine with streaming ChunkBuffer, no disk spill (Req 2.9, 14.5) |
| AI never sees Content, provably | AI_Gateway + versioned Metadata_Allowlist + audit of every request; local Ollama default (Req 18, 19) |
| Migration with one approval instead of managed services | Migration_Wizard + AI planner/RuleBasedPlanner + ApprovalGate/PlanApplier (Req 21, 20) |
| Repeatable, reviewable migrations as code | Runbook service, JSON Schema, CLI `ocm`, REST API, GitOpsPoller (Req 22) |
| Unattended runs that fix common errors safely | Self-healing controller + ErrorClassifier + Remediation_Allowlist (Req 23) |
| Max speed without manual tuning | Throughput_Controller (AIMD, shared account budget) (Req 10) |
| Proof of completeness | Validation_Service with checksum and permission reconciliation and auto re-queue (Req 13) |
| Undo a bad batch | RollbackService with WriteRecords and preview (Req 8) |
| Databases with the same tool | Database_Connectors, TypeMapper, CDC deltas, row checksums (Req 29) |
| Extensible by the community | Plugin_SDK, conformance suite, signed Connector_Registry (Req 4) |
| MSPs serve many customers from their own install | MSP_Mode: TenantContext, RLS, per-Tenant DEKs, quotas, branding (Req 30) |
| Operate by chat | Chat_Assistant with role-scoped Assistant_Actions and confirmations (Req 24) |
| Regulatory control | Residency routing for workers and LLMs, append-only hash-chained Audit_Log with digest export, retention purge (Req 12, 14) |
| Easy to run | Zero-config bootstrap, auto schema migrations, auto backups, setup wizard (Req 27) |
| Usable by everyone | WCAG 2.1 AA, keyboard operation, community locales, RTL (Req 28) |
