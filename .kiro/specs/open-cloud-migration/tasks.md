# Implementation Plan: Open Cloud Migration

## Overview

The plan follows the 11 delivery phases in the design. Phase 1 builds the data, security, Connector, engine, deployment, API/CLI, and frontend foundations; each later phase adds components on top of them. Backend: Python (FastAPI, Celery on Redis, PostgreSQL with SQLAlchemy/Alembic, Hypothesis). Frontend: React/TypeScript (react-i18next, Radix UI, fast-check, Playwright + axe-core). Property-test sub-tasks reference the design's Property numbers and sit right after the code they test. A checkpoint closes each phase.

## Tasks

- [x] 1. Set up repository structure and tooling
  - Create `backend/` (FastAPI app `ocm`, Celery app, Alembic), `cli/` (Typer `ocm`), `sdk/` (`ocm-connector-sdk`), `frontend/` (Vite React/TS), `deploy/` (compose, Helm), `runbooks/builtin/`
  - Configure pytest + Hypothesis (min 100 examples profile), Vitest + fast-check, Playwright, ruff, mypy, ESLint with `i18next/no-literal-string`, import-linter
  - Add OSI license file and CI license check
  - _Requirements: 25.1, 28.3_

### Phase 1: Core engine, Connector framework, deployment, API/CLI, security, a11y/i18n

- [x] 2. Implement data, security, and audit foundations
  - [x] 2.1 Create SQLAlchemy models and initial Alembic migration
    - Tenant, User, ApiToken, ConnectorInstance, Credential, MigrationJob, Batch, MigrationItem (UNIQUE job_id, source_id), WriteRecord, AuditEntry; `tenant_id` on all tenant-owned tables; implicit default Tenant
    - _Requirements: 2.2, 30.7_
  - [x] 2.2 Implement Credential_Store with AES-256-GCM envelope encryption
    - KEK from env/secrets manager/bootstrap key; per-Tenant wrapped DEK; AAD includes tenant_id and connector_id
    - _Requirements: 1.2, 1.3, 30.2_
  - [x] 2.3 Write property test for Credential_Store
    - **Property 1: Credential encryption round trip and tenant binding**
    - **Validates: Requirements 1.3, 30.2**
  - [x] 2.4 Implement AuditLog writer with hash chain
    - `entry_hash = sha256(prev_hash || canonical_json(entry))`; INSERT-only repository API
    - _Requirements: 12.4, 12.5_
  - [x] 2.5 Implement authentication, RBAC, and route registry
    - Local accounts (Argon2id), OIDC, role-scoped API tokens; roles Admin/Operator/Viewer; every route declares `public=True` or a permission; health routes public
    - _Requirements: 26.1, 26.2, 26.3, 26.6_
  - [x] 2.6 Write property test for auth and RBAC
    - **Property 48: Authentication and RBAC enforcement**
    - **Validates: Requirements 26.1, 26.3, 26.6**
  - [x] 2.7 Implement structlog redaction processor
    - Redact token/secret key patterns; drop `ContentBytes`-typed values; common error envelope `{code, message, details, request_id}`
    - _Requirements: 26.5_
  - [x] 2.8 Write property test for log redaction
    - **Property 49: Logs exclude secrets and Content**
    - **Validates: Requirements 26.5**

- [x] 3. Implement the Connector framework
  - [x] 3.1 Define the Connector ABC, capabilities, ItemMeta/Permission/Change types, and ProviderLimits
    - Include in-memory fakes `FakeStorage`, `FakeMail`, `FakeChat`, `FakeDB` with configurable capabilities and fault injection (rate limits, crashes, hash mismatches)
    - _Requirements: 1.1_
  - [x] 3.2 Implement ConnectorClient
    - Refresh when `expires_at - skew <= now`; honor Retry-After else exponential backoff with jitter capped at max; emit rate-limit events; on refresh failure pause affected jobs and notify
    - _Requirements: 1.4, 1.5, 1.6_
  - [x] 3.3 Write property test for token refresh
    - **Property 2: Token refreshed before use**
    - **Validates: Requirements 1.4**
  - [x] 3.4 Write property test for retry delay
    - **Property 3: Retry delay selection**
    - **Validates: Requirements 1.5**
  - [x] 3.5 Write unit test for refresh-failure pause and notification
    - _Requirements: 1.6_

- [x] 4. Implement the Migration_Engine
  - [x] 4.1 Implement `enumerate_job` Celery task
    - Stream ItemMeta into `migration_items` with `ON CONFLICT (job_id, source_id) DO NOTHING`
    - _Requirements: 2.2_
  - [x] 4.2 Write property test for enumeration
    - **Property 4: Enumeration produces one item per node and is idempotent**
    - **Validates: Requirements 2.2**
  - [x] 4.3 Implement PathPolicy `sanitize` and `check_length`
    - Record `original_name`; return `PATH_TOO_LONG` when full destination path exceeds limit
    - _Requirements: 2.6, 2.7_
  - [x] 4.4 Write property test for name sanitization
    - **Property 6: Name sanitization**
    - **Validates: Requirements 2.6**
  - [x] 4.5 Write property test for path length check
    - **Property 7: Path length check**
    - **Validates: Requirements 2.7**
  - [x] 4.6 Implement ChunkBuffer and upload strategy selection
    - Bounded in-memory buffer (default 8 MiB), no disk spill, released in `finally` on every terminal transition; resumable session when size >= 1 GiB or above provider simple-upload limit
    - _Requirements: 2.9, 2.10, 14.5_
  - [x] 4.7 Write property test for ChunkBuffer
    - **Property 9: Bounded chunk buffer and release**
    - **Validates: Requirements 2.9, 14.5**
  - [x] 4.8 Write property test for upload strategy
    - **Property 10: Upload strategy selection**
    - **Validates: Requirements 2.10**
  - [x] 4.9 Implement `transfer_item` with FormatConverter, version history, and integrity verification
    - Google native -> DOCX/XLSX/PPTX and optional reverse; versions oldest-first when both sides have VERSIONS; size/hash check, `INTEGRITY_MISMATCH` on failure; record WriteRecord; conditional status update `WHERE status='in_progress' AND attempt=:a`
    - _Requirements: 2.3, 2.4, 2.5, 2.8, 2.11, 8.1_
  - [x] 4.10 Write property test for integrity verification
    - **Property 8: Integrity verification**
    - **Validates: Requirements 2.8**
  - [x] 4.11 Write unit tests for the format conversion table
    - _Requirements: 2.4, 2.5_
  - [x] 4.12 Implement `dispatch`, retries, lease reset, and control commands
    - `SELECT ... FOR UPDATE SKIP LOCKED` bounded by per-job Redis token bucket; retries up to max (default 3) then `failed` and hand-off hook; `acks_late` and reset of stale `in_progress` items; pause/resume/cancel flags checked before each claim
    - _Requirements: 2.12, 2.13, 2.14, 9.4_
  - [x] 4.13 Write property test for bounded retries
    - **Property 11: Bounded retries**
    - **Validates: Requirements 2.12**
  - [x] 4.14 Write stateful property test for resume
    - **Property 12: Resume without re-transfer**
    - **Validates: Requirements 2.13**
  - [x] 4.15 Write property test for structure preservation across fake connector pairs
    - **Property 5: Structure preservation across connector pairs**
    - **Validates: Requirements 2.3, 3.2**

- [x] 5. Implement Google Drive and OneDrive Storage_Connectors
  - [x] 5.1 Implement Google Drive connector (OAuth, enumerate, read/export, write, permissions, versions, changes)
    - _Requirements: 1.2, 2.1_
  - [x] 5.2 Implement OneDrive connector (Graph OAuth, enumerate, read, resumable write, permissions, versions, delta)
    - _Requirements: 1.2, 2.1_
  - [x] 5.3 Write integration tests for both connectors with VCR fixtures
    - _Requirements: 1.2, 2.1_

- [x] 6. Implement zero-config deployment
  - [x] 6.1 Implement `bootstrap` secret generation (protected volume or Kubernetes Secret, no-op when present)
    - _Requirements: 27.4_
  - [x] 6.2 Write property test for bootstrap
    - **Property 50: Bootstrap secrets idempotent**
    - **Validates: Requirements 27.4**
  - [x] 6.3 Create docker compose and Helm chart; run Alembic `upgrade head` under advisory lock before readiness; `/healthz`, `/readyz`, `/metrics`; worker scaling
    - _Requirements: 27.1, 27.2, 27.3, 27.5, 27.8, 27.9, 27.10_
  - [x] 6.4 Implement encrypted backup beat task, pruning to newest N, and `ocm backup restore`
    - _Requirements: 14.4, 27.7_
  - [x] 6.5 Write property test for backup retention
    - **Property 51: Backup retention**
    - **Validates: Requirements 27.7**
  - [x] 6.6 Write smoke tests for compose and Helm on kind reaching ready, and migrations-before-ready
    - _Requirements: 27.1, 27.2, 27.5_

- [x] 7. Implement REST API v1 and CLI
  - [x] 7.1 Implement `/api/v1` routes for connectors, jobs, items, batches, control commands, reports stub, and SSE progress endpoint
    - _Requirements: 22.1, 22.2_
  - [x] 7.2 Implement Typer CLI `ocm` with token auth: `job run|pause|resume|cancel`, `report get`, `backup restore` (plan and batch commands added in later phases)
    - _Requirements: 22.2_
  - [x] 7.3 Write API and CLI unit tests
    - _Requirements: 22.1, 22.2_

- [x] 8. Implement frontend baseline
  - [x] 8.1 Build SPA shell with react-i18next, `en` fallback, Intl formatting, RTL `dir`, Radix primitives, typed `/api/v1` client, login, and first-run setup wizard (Admin, TLS, notifications, optional LLM_Provider)
    - _Requirements: 27.6, 28.1, 28.2, 28.3, 28.4, 28.5, 28.6_
  - [x] 8.2 Write fast-check property test for locale fallback
    - **Property 52: Locale fallback**
    - **Validates: Requirements 28.3, 28.4**
  - [x] 8.3 Write unit tests for RTL layout, locale formatting, and setup wizard
    - _Requirements: 27.6, 28.5, 28.6_
  - [x] 8.4 Write Playwright tests with axe-core and keyboard-only navigation
    - _Requirements: 28.1, 28.2_

- [x] 9. Checkpoint - Phase 1 complete
  - Ensure all tests pass, ask the user if questions arise.

### Phase 2: Additional storage clouds and Plugin_SDK

- [x] 10. Implement additional Storage_Connectors and fallbacks
  - [x] 10.1 Implement SharePoint Online connector
    - _Requirements: 3.1_
  - [x] 10.2 Implement Dropbox connector with team spaces (`Dropbox-API-Path-Root`)
    - _Requirements: 3.1_
  - [x] 10.3 Implement Box connector
    - _Requirements: 3.1_
  - [x] 10.4 Implement Egnyte connector
    - _Requirements: 3.1_
  - [x] 10.5 Implement Citrix ShareFile connector
    - _Requirements: 3.1_
  - [x] 10.6 Implement FeatureFallback, MetadataColumnMapper, and tenant-to-tenant jobs (two instances of one type)
    - _Requirements: 3.2, 3.3, 3.4, 3.5_
  - [x] 10.7 Write property test for unsupported feature fallback
    - **Property 14: Unsupported feature fallback recorded**
    - **Validates: Requirements 3.3**
  - [x] 10.8 Write unit tests for SharePoint metadata columns
    - _Requirements: 3.4_
  - [x] 10.9 Write integration tests for the five connectors with VCR fixtures
    - _Requirements: 3.1_

- [x] 11. Implement Plugin_SDK and PluginInstaller
  - [x] 11.1 Publish `ocm-connector-sdk`: interface ABC, `LocalFolderConnector`, `ocm-conformance` pytest suite, `ocm-plugin.toml` manifest schema
    - _Requirements: 4.1_
  - [x] 11.2 Implement PluginInstaller: signature verification, interface_version compatibility (same major, minor <= Platform), conformance metadata checks, unsigned install with flag + confirmation + audit, entry-point discovery on worker start
    - _Requirements: 4.2, 4.4, 4.5, 4.6_
  - [x] 11.3 Write property test for plugin checks
    - **Property 15: Plugin compatibility and signature checks**
    - **Validates: Requirements 4.2, 4.4**
  - [x] 11.4 Write unit test for unsigned install confirmation and integration test for hot-load after worker restart
    - _Requirements: 4.5, 4.6_

- [x] 12. Checkpoint - Phase 2 complete
  - Ensure all tests pass, ask the user if questions arise.

### Phase 3: User and permission mapping

- [x] 13. Implement user and permission mapping
  - [x] 13.1 Implement DirectoryImporter, UserMapping model, UserMapper (CSV, manual, case-insensitive exact email), and CSV export
    - _Requirements: 5.1, 5.2, 5.5_
  - [x] 13.2 Write property test for mapping CSV and email matching
    - **Property 17: User mapping CSV round trip and email matching**
    - **Validates: Requirements 5.2, 5.5**
  - [x] 13.3 Implement MappingValidator and dispatcher gate on confirmed and valid mappings
    - _Requirements: 5.3, 5.4_
  - [x] 13.4 Write property test for mapping gating
    - **Property 18: Invalid or unconfirmed mappings gate execution**
    - **Validates: Requirements 5.3, 5.4**
  - [x] 13.5 Implement PermissionTranslator with ranked RoleTable, per-job overrides, external-sharing skip, downgrade recording, `notify=False`, and PermissionResult rows
    - _Requirements: 6.1, 6.2, 6.3, 6.4, 6.5_
  - [x] 13.6 Write property test for permission translation
    - **Property 19: Permission translation**
    - **Validates: Requirements 6.1, 6.3, 6.4, 6.5**
  - [x] 13.7 Add mapping API routes and mapping review UI (CSV upload/download, confirm, invalid flags)
    - _Requirements: 5.2, 5.3, 5.5_

- [x] 14. Checkpoint - Phase 3 complete
  - Ensure all tests pass, ask the user if questions arise.

### Phase 4: Delta migration and rollback

- [x] 15. Implement delta migration and rollback
  - [x] 15.1 Implement DeltaPlanner (change feed cursor or modified_at high-water mark, cursor committed only on success)
    - _Requirements: 7.1, 7.2_
  - [x] 15.2 Write property test for delta selection
    - **Property 20: Delta selects exactly changed items**
    - **Validates: Requirements 7.1, 7.2**
  - [x] 15.3 Implement ConflictResolver (overwrite, keep_both, skip) and deletion-sync with `WriteRecord(kind="deleted")`
    - _Requirements: 7.3, 7.4_
  - [x] 15.4 Write property test for conflict policy and deletion sync
    - **Property 21: Conflict policy and deletion sync**
    - **Validates: Requirements 7.3, 7.4**
  - [x] 15.5 Implement RollbackService `preview` and `execute`, rollback report, audit entry, API route, `ocm batch rollback`, and rollback UI with confirmation
    - _Requirements: 8.1, 8.2, 8.3, 8.4, 8.5, 8.6_
  - [x] 15.6 Write stateful property test for rollback
    - **Property 22: Rollback restores reversible state and partitions the batch**
    - **Validates: Requirements 8.1, 8.2, 8.3, 8.4, 8.5**
  - [x] 15.7 Write unit test for rollback audit entry outcome counts
    - _Requirements: 8.6_

- [x] 16. Checkpoint - Phase 4 complete
  - Ensure all tests pass, ask the user if questions arise.

### Phase 5: Scheduling and adaptive throughput

- [x] 17. Implement Scheduler and Throughput_Controller
  - [x] 17.1 Implement Schedule model and celery-beat custom Scheduler (`at`, `cron`, `window`; zoneinfo + croniter; window end sets `pause_requested`)
    - _Requirements: 9.1, 9.2, 9.3_
  - [x] 17.2 Write property test for schedule evaluation
    - **Property 23: Schedule evaluation in time zone**
    - **Validates: Requirements 9.1, 9.2, 9.3**
  - [x] 17.3 Implement Throughput_Controller `step` loop, shared account Redis semaphore, and `concurrency_events` recording
    - _Requirements: 10.1, 10.2, 10.3, 10.4, 10.5_
  - [x] 17.4 Write property test for throughput controller
    - **Property 24: Throughput controller bounds and steps**
    - **Validates: Requirements 10.1, 10.2, 10.3, 10.5**
  - [x] 17.5 Write stateful property test for concurrency limits
    - **Property 13: Concurrency limit respected**
    - **Validates: Requirements 2.14, 10.4**
  - [x] 17.6 Add schedule and throughput API routes and UI (schedule editor, concurrency chart)
    - _Requirements: 9.1, 10.5_
  - [x] 17.7 Write integration test for control command latency under 30 s
    - _Requirements: 9.4_

- [x] 18. Checkpoint - Phase 5 complete
  - Ensure all tests pass, ask the user if questions arise.

### Phase 6: Assessment, reports, audit, validation, compliance, cost

- [x] 19. Implement assessment and reporting
  - [x] 19.1 Implement AssessmentService with read-guard wrapper, counts, sizes, top-N, versions, unsupported items, path violations, shares, risks, quota shortfall; CSV and PDF export
    - _Requirements: 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, 11.7_
  - [x] 19.2 Write property test for assessment
    - **Property 25: Assessment is metadata-only and accurate**
    - **Validates: Requirements 11.1, 11.2, 11.3, 11.4, 11.5, 11.6, 29.4**
  - [x] 19.3 Implement Report_Service (job summary, item report, CSV/PDF), SSE progress every 5 s, Notifier (SMTP, signed webhooks)
    - _Requirements: 12.1, 12.2, 12.3, 12.6, 12.7_
  - [x] 19.4 Write property test for report aggregates
    - **Property 26: Report aggregates and CSV round trip**
    - **Validates: Requirements 12.1, 12.2, 12.3**
  - [x] 19.5 Write unit tests for notifications
    - _Requirements: 12.7_

- [x] 20. Harden the Audit_Log and add export
  - [x] 20.1 Add migration with INSERT-only grant and trigger raising on UPDATE/DELETE; audit export endpoint (CSV, JSON Lines) returning SHA-256 digest; audit viewer UI
    - _Requirements: 12.4, 12.5, 14.6_
  - [x] 20.2 Write property test for audit completeness and append-only
    - **Property 27: Audit log is complete and append-only**
    - **Validates: Requirements 12.4, 12.5, 23.5, 24.6**
  - [x] 20.3 Write property test for audit export digest
    - **Property 30: Audit export digest**
    - **Validates: Requirements 14.6**

- [x] 21. Implement Validation_Service
  - [x] 21.1 Implement validation loop (counts, sizes, structure, hashes, permissions vs. PermissionTranslator output; matched/mismatched/missing; auto re-queue bounded by retry count; validation report)
    - _Requirements: 13.1, 13.2, 13.3, 13.4, 13.5_
  - [x] 21.2 Write property test for validation
    - **Property 28: Validation classification and bounded re-queue**
    - **Validates: Requirements 13.1, 13.2, 13.3, 13.4, 13.5**

- [x] 22. Implement compliance controls and Cost_Estimator
  - [x] 22.1 Implement ResidencyPolicy, region-labeled workers and queues, JobRouter (`blocked_residency`), TLS 1.2 minimum on HTTP clients, RetentionJob
    - _Requirements: 14.1, 14.3, 14.7_
  - [x] 22.2 Write property test for residency routing (worker side; extended to LLM_Providers in task 30.5)
    - **Property 29: Residency routing**
    - **Validates: Requirements 14.1, 14.2**
  - [x] 22.3 Write property test for retention purge
    - **Property 31: Retention purge**
    - **Validates: Requirements 14.7**
  - [x] 22.4 Implement Cost_Estimator (duration, compute hours, egress, cost; actuals recorded on completion) and CostEstimate model
    - _Requirements: 25.2, 25.3, 25.4_
  - [x] 22.5 Write property test for cost estimate
    - **Property 47: Cost estimate arithmetic**
    - **Validates: Requirements 25.2, 25.3**
  - [x] 22.6 Add assessment, report, validation, residency, and cost UI screens and API routes
    - _Requirements: 11.7, 12.6, 13.5, 25.4_

- [x] 23. Checkpoint - Phase 6 complete
  - Ensure all tests pass, ask the user if questions arise.

### Phase 7: Email

- [x] 24. Implement Mail_Connectors
  - [x] 24.1 Implement Gmail connector (raw RFC 822 import, `internalDateSource=dateHeader`, Calendar, People)
    - _Requirements: 15.1, 15.2_
  - [x] 24.2 Implement Exchange Online connector (Graph MIME import, extended properties for received time and read flag, calendar, contacts)
    - _Requirements: 15.1, 15.2_
  - [x] 24.3 Implement IMAP source connector (TLS, UIDVALIDITY/UID tracking)
    - _Requirements: 15.1_
  - [x] 24.4 Implement LabelStrategy, date/folder filters, and Message-ID dedupe index for delta passes
    - _Requirements: 15.3, 15.4, 15.5, 15.6_
  - [x] 24.5 Write property test for mail mapping
    - **Property 32: Mail mapping, filters, and Message-ID idempotence**
    - **Validates: Requirements 15.3, 15.4, 15.5, 15.6**
  - [x] 24.6 Write integration tests for mail connectors with VCR fixtures
    - _Requirements: 15.1, 15.2_

- [x] 25. Checkpoint - Phase 7 complete
  - Ensure all tests pass, ask the user if questions arise.

### Phase 8: Chat

- [x] 26. Implement Chat connectors
  - [x] 26.1 Implement Slack source connector (Conversations API and export)
    - _Requirements: 16.1_
  - [x] 26.2 Implement Teams connector (Graph export source; migration-mode destination with `completeMigration`; attachments to channel SharePoint folder)
    - _Requirements: 16.1, 16.4, 16.7_
  - [x] 26.3 Implement Google Chat connector (source and import-mode destination)
    - _Requirements: 16.1, 16.5_
  - [x] 26.4 Implement ChannelMapper, timestamp-ordered threaded writes, and fallback author prefix
    - _Requirements: 16.2, 16.3, 16.6_
  - [x] 26.5 Write property test for chat migration
    - **Property 33: Chat threads, channel mapping, and fallback author**
    - **Validates: Requirements 16.2, 16.3, 16.6**
  - [x] 26.6 Write integration tests for Teams and Google Chat import modes
    - _Requirements: 16.4, 16.5_

- [x] 27. Checkpoint - Phase 8 complete
  - Ensure all tests pass, ask the user if questions arise.

### Phase 9: SaaS management

- [x] 28. Implement SaaS_Manager
  - [x] 28.1 Implement Google Admin SDK and Graph readers for OAuth grants, SSO apps, licenses, and sign-in activity; SaaSApp and License models
    - _Requirements: 17.1, 17.2_
  - [x] 28.2 Implement inactive-license detection (default 90 days) and monthly inactive cost
    - _Requirements: 17.3, 17.5_
  - [x] 28.3 Write property test for inactive licenses
    - **Property 34: Inactive licenses and cost**
    - **Validates: Requirements 17.3, 17.5**
  - [x] 28.4 Implement offboarding plans (transfer job, license removal, suspension) behind confirmation, plus SaaS UI
    - _Requirements: 17.4_
  - [x] 28.5 Write integration tests for SaaS readers with VCR fixtures
    - _Requirements: 17.1, 17.2_

- [x] 29. Checkpoint - Phase 9 complete
  - Ensure all tests pass, ask the user if questions arise.

### Phase 10: AI layer and automation

- [x] 30. Implement AI_Gateway and LLM providers
  - [x] 30.1 Implement MetadataAllowlist model with validator (denylist and content-kind refusal), `filter_payload`, and AIGateway `send` with audit; import-linter contract that only the gateway imports LLM clients
    - _Requirements: 18.1, 18.2, 18.3, 18.4, 18.5, 18.6_
  - [x] 30.2 Write property test for gateway filtering
    - **Property 35: AI_Gateway forwards only allowlisted metadata**
    - **Validates: Requirements 18.1, 18.2, 18.3, 18.4, 18.6, 24.5, 29.3**
  - [x] 30.3 Write property test for truncation
    - **Property 36: Gateway string truncation**
    - **Validates: Requirements 18.5**
  - [x] 30.4 Implement LLMRouter with Ollama default, OpenAI and Anthropic providers, residency filtering, external-provider confirmation, and `503 AI_UNAVAILABLE`
    - _Requirements: 14.2, 18.7, 19.1, 19.2, 19.3, 19.4_
  - [x] 30.5 Write unit tests for external provider confirmation and unavailability; extend Property 29 test to LLM_Provider routing
    - _Requirements: 14.2, 19.3, 19.4_

- [x] 31. Implement plans, approval gate, and AI features
  - [x] 31.1 Implement MigrationPlan, PlanApproval, PlannedAction, plan versioning with content hash, PlanApplier, plan API routes, and `ocm plan create|validate|diff|apply`
    - _Requirements: 20.2, 21.7, 21.8, 29.7_
  - [x] 31.2 Write stateful property test for approval gate
    - **Property 39: Approval gate bound to plan hash**
    - **Validates: Requirements 20.2, 21.7, 21.8, 29.7**
  - [x] 31.3 Implement AI features with schema-validated outputs: `propose_user_mappings`, `diagnose_failures`, `optimize_schedule`, `draft_job_from_text`
    - _Requirements: 20.1, 20.4, 20.5, 20.6, 20.7_
  - [x] 31.4 Write property test for AI mapping proposals
    - **Property 38: AI user-mapping proposals**
    - **Validates: Requirements 20.1, 21.3**
  - [x] 31.5 Write property test for failure grouping
    - **Property 41: Failure grouping partition**
    - **Validates: Requirements 20.4**
  - [x] 31.6 Write property test for invalid AI output
    - **Property 42: Schema-invalid AI output is discarded**
    - **Validates: Requirements 20.7**
  - [x] 31.7 Implement `propose_plan` with partition post-processor and RuleBasedPlanner (by owner and size, 50 GB target, nightly deltas, Cutover after third delta)
    - _Requirements: 20.3, 21.4, 21.9_
  - [x] 31.8 Write property test for plan partitioning
    - **Property 40: Plans partition scope**
    - **Validates: Requirements 20.3, 21.4**

- [x] 32. Implement the Migration_Wizard
  - [x] 32.1 Implement wizard backend endpoints and six SPA screens (Connect, Discover, Map, Plan, Estimate, Approve) with editable proposals and rule-based fallback
    - _Requirements: 21.1, 21.2, 21.3, 21.4, 21.5, 21.6, 21.7, 21.9, 21.10_
  - [x] 32.2 Write unit test for wizard without LLM and Playwright keyboard-only test asserting at most 6 screens
    - _Requirements: 21.9, 21.10, 28.2_

- [x] 33. Implement Runbooks and GitOps
  - [x] 33.1 Implement Runbook JSON Schema, RunbookService parse (YAML-path errors), serializer with secret rejection, export/import, `diff`, built-in Runbooks in `runbooks/builtin/`
    - _Requirements: 22.3, 22.4, 22.5, 22.6, 22.8_
  - [x] 33.2 Write property test for Runbook round trip
    - **Property 43: Runbook round trip, secret exclusion, and error paths**
    - **Validates: Requirements 22.3, 22.5, 22.8**
  - [x] 33.3 Write property test for Runbook diff
    - **Property 44: Runbook diff correctness**
    - **Validates: Requirements 22.6**
  - [x] 33.4 Write unit test that built-in Runbooks validate against the schema
    - _Requirements: 22.4_
  - [x] 33.5 Implement GitOpsPoller creating `pending_approval` plans tagged with commit SHA
    - _Requirements: 22.7_
  - [x] 33.6 Write integration test against a local Git server
    - _Requirements: 22.7_

- [x] 34. Implement self-healing
  - [x] 34.1 Implement ErrorClassifier (rules, then AI fallback), RemediationAllowlist with validator rejecting delete/permission_change effects, RemediationPolicy, default actions, hold-for-confirmation, 3-attempt cap, audit with actor `self-healing`
    - _Requirements: 23.1, 23.2, 23.3, 23.4, 23.5, 23.6, 23.7_
  - [x] 34.2 Write property test for self-healing
    - **Property 45: Self-healing executes only allowlisted actions, bounded**
    - **Validates: Requirements 23.1, 23.3, 23.6**
  - [x] 34.3 Write property test for allowlist versioning
    - **Property 37: Allowlist versioning and remediation safety**
    - **Validates: Requirements 18.8, 23.4, 23.7**

- [x] 35. Implement Chat_Assistant
  - [x] 35.1 Implement AssistantAction registry, executor calling REST with requester token, confirmation for apply/cancel/rollback, declines with reason, audit; chat UI
    - _Requirements: 24.1, 24.2, 24.3, 24.4, 24.5, 24.6_
  - [x] 35.2 Write property test for Chat_Assistant
    - **Property 46: Chat_Assistant respects role and confirmation**
    - **Validates: Requirements 24.1, 24.3, 24.4**
  - [x] 35.3 Write unit test for the action set
    - _Requirements: 24.2_

- [x] 36. Checkpoint - Phase 10 complete
  - Ensure all tests pass, ask the user if questions arise.

### Phase 11: Database migration, MSP_Mode, Connector_Registry

- [x] 37. Implement Database_Connectors
  - [x] 37.1 Implement PostgreSQL, MySQL, SQL Server, and MongoDB connectors with SchemaModel introspection and AI schema mapper via AI_Gateway
    - _Requirements: 29.1, 29.3_
  - [x] 37.2 Implement TypeMapper with fallbacks, keyset/COPY data copy, order-independent checksum validation, CDC delta passes, and destructive overwrite as PlannedAction
    - _Requirements: 29.2, 29.4, 29.5, 29.6, 29.7_
  - [x] 37.3 Write property test for type mapping and checksums
    - **Property 53: Database type mapping and checksums**
    - **Validates: Requirements 29.2, 29.5**
  - [x] 37.4 Write integration tests for each engine and CDC
    - _Requirements: 29.1, 29.6_

- [x] 38. Implement MSP_Mode
  - [x] 38.1 Implement TenantContext middleware, RLS policies, `403 TENANT_MISMATCH`, MSP Administrator role, tenant create/switch (audited), per-Tenant worker quota semaphore, usage reports, branding, hidden Tenant UI when disabled
    - _Requirements: 30.1, 30.3, 30.4, 30.5, 30.6, 30.7_
  - [x] 38.2 Write property test for tenant isolation
    - **Property 54: Tenant isolation and quotas**
    - **Validates: Requirements 30.1, 30.4, 30.5**
  - [x] 38.3 Write unit tests for tenant switch audit, branding, and single-tenant default
    - _Requirements: 30.3, 30.6, 30.7_

- [x] 39. Implement Connector_Registry
  - [x] 39.1 Implement signed registry index fetch and validation, registry browse UI, install through PluginInstaller
    - _Requirements: 4.3_
  - [x] 39.2 Write property test for registry entries
    - **Property 16: Registry entries complete**
    - **Validates: Requirements 4.3**

- [x] 40. Final wiring and static checks
  - [x] 40.1 Add CI checks for OpenAPI coverage of all SPA API calls, route-registry enumeration, import-linter, TLS minimum, and encrypted backups
    - _Requirements: 14.3, 14.4, 18.1, 22.1, 26.6_
  - [x] 40.2 Write Playwright end-to-end test from wizard through approval, execution, validation report, and rollback against fake connectors
    - _Requirements: 21.1, 13.5, 8.2_

- [x] 41. Final checkpoint - Ensure all tests pass
  - Ensure all tests pass, ask the user if questions arise.

## Notes

- Tasks marked with `*` are optional and can be skipped for a faster MVP
- The Audit_Log writer is built in Phase 1 (task 2.4) because earlier phases audit actions; Phase 6 adds the database-level append-only enforcement and export
- Property 13 is tested in Phase 5 once the shared account budget exists; Property 29 is extended to LLM_Providers in task 30.5
- Python property tests use Hypothesis, TypeScript ones use fast-check, each with at least 100 examples and tagged `Feature: open-cloud-migration, Property N`

## Task Dependency Graph

```json
{
  "waves": [
    { "id": 0, "tasks": ["1"] },
    { "id": 1, "tasks": ["2.1"] },
    { "id": 2, "tasks": ["2.2", "2.4", "2.7", "3.1"] },
    { "id": 3, "tasks": ["2.3", "2.5", "2.8", "3.2", "4.3", "4.6"] },
    { "id": 4, "tasks": ["2.6", "3.3", "3.4", "3.5", "4.1", "4.4", "4.5", "4.7", "4.8", "6.1"] },
    { "id": 5, "tasks": ["4.2", "4.9", "6.2", "6.3"] },
    { "id": 6, "tasks": ["4.10", "4.11", "4.12", "6.4"] },
    { "id": 7, "tasks": ["4.13", "4.14", "4.15", "5.1", "5.2", "6.5", "7.1"] },
    { "id": 8, "tasks": ["5.3", "6.6", "7.2", "8.1"] },
    { "id": 9, "tasks": ["7.3", "8.2", "8.3", "8.4"] },
    { "id": 10, "tasks": ["9"] },
    { "id": 11, "tasks": ["10.1", "10.2", "10.3", "10.4", "10.5", "11.1"] },
    { "id": 12, "tasks": ["10.6", "11.2"] },
    { "id": 13, "tasks": ["10.7", "10.8", "10.9", "11.3", "11.4"] },
    { "id": 14, "tasks": ["12"] },
    { "id": 15, "tasks": ["13.1"] },
    { "id": 16, "tasks": ["13.2", "13.3", "13.5"] },
    { "id": 17, "tasks": ["13.4", "13.6", "13.7"] },
    { "id": 18, "tasks": ["14"] },
    { "id": 19, "tasks": ["15.1"] },
    { "id": 20, "tasks": ["15.2", "15.3"] },
    { "id": 21, "tasks": ["15.4", "15.5"] },
    { "id": 22, "tasks": ["15.6", "15.7"] },
    { "id": 23, "tasks": ["16"] },
    { "id": 24, "tasks": ["17.1", "17.3"] },
    { "id": 25, "tasks": ["17.2", "17.4", "17.5", "17.6"] },
    { "id": 26, "tasks": ["17.7"] },
    { "id": 27, "tasks": ["18"] },
    { "id": 28, "tasks": ["19.1", "20.1", "21.1", "22.1", "22.4"] },
    { "id": 29, "tasks": ["19.2", "19.3", "20.2", "20.3", "21.2", "22.2", "22.3", "22.5"] },
    { "id": 30, "tasks": ["19.4", "19.5", "22.6"] },
    { "id": 31, "tasks": ["23"] },
    { "id": 32, "tasks": ["24.1", "24.2", "24.3"] },
    { "id": 33, "tasks": ["24.4"] },
    { "id": 34, "tasks": ["24.5", "24.6"] },
    { "id": 35, "tasks": ["25"] },
    { "id": 36, "tasks": ["26.1", "26.2", "26.3"] },
    { "id": 37, "tasks": ["26.4"] },
    { "id": 38, "tasks": ["26.5", "26.6"] },
    { "id": 39, "tasks": ["27"] },
    { "id": 40, "tasks": ["28.1"] },
    { "id": 41, "tasks": ["28.2", "28.5"] },
    { "id": 42, "tasks": ["28.3", "28.4"] },
    { "id": 43, "tasks": ["29"] },
    { "id": 44, "tasks": ["30.1"] },
    { "id": 45, "tasks": ["30.2", "30.3", "30.4", "31.1"] },
    { "id": 46, "tasks": ["30.5", "31.2", "31.3"] },
    { "id": 47, "tasks": ["31.4", "31.5", "31.6", "31.7", "33.1", "34.1"] },
    { "id": 48, "tasks": ["31.8", "32.1", "33.2", "33.3", "33.4", "33.5", "34.2", "34.3"] },
    { "id": 49, "tasks": ["32.2", "33.6", "35.1"] },
    { "id": 50, "tasks": ["35.2", "35.3"] },
    { "id": 51, "tasks": ["36"] },
    { "id": 52, "tasks": ["37.1", "38.1", "39.1"] },
    { "id": 53, "tasks": ["37.2", "38.2", "38.3", "39.2"] },
    { "id": 54, "tasks": ["37.3", "37.4", "40.1"] },
    { "id": 55, "tasks": ["40.2"] },
    { "id": 56, "tasks": ["41"] }
  ]
}
```
