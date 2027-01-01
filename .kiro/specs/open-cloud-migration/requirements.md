# Requirements Document

## Introduction

Open Cloud Migration is a self-hosted, open source alternative to CloudFuze. It migrates files, mailboxes, chat data, and databases between cloud providers, maps users and permissions, supports delta migration and scheduling, records reports and audit logs, and provides SaaS application and license management. An AI automation layer turns a migration into a guided automation that takes a few clicks: it discovers sources, maps users and permissions, builds and estimates a plan, schedules delta passes and cutover, heals common errors, and answers questions through a chat assistant. The AI layer receives metadata only, never file, message, or database row Content, and this rule is enforced by an allowlist gateway. Destructive and apply actions still require Administrator confirmation, and a single "approve plan" confirmation can apply a whole AI-built plan.

Technology baseline: Python FastAPI backend, Celery workers with Redis broker, PostgreSQL database, React/TypeScript frontend, deployment via Docker Compose or Kubernetes (Helm). Installation is zero-config: one command starts the Platform, database schema migrations and backups run automatically, secrets are generated on first start, and a setup wizard in the UI completes configuration.

Delivery is phased in eleven steps that keep the order core, storage, email, chat, SaaS, with cross-cutting capabilities placed before the features that depend on them: (1) core engine, zero-config deployment, plus Google Drive <-> OneDrive MVP, (2) remaining storage clouds and the Connector plugin SDK, (3) user and permission mapping, (4) delta migration and rollback, (5) scheduling and adaptive throughput, (6) assessment, reports, validation, audit, and compliance aids, (7) email, (8) chat, (9) SaaS management, (10) AI features behind the metadata-only AI_Gateway (wizard, runbooks, self-healing, chat assistant), (11) platform extensions: database migration, MSP mode, and the connector registry. Migration-as-code (CLI, REST API, YAML runbooks) and frontend accessibility and i18n apply from Phase 1 onward.

### Advantages over CloudFuze

CloudFuze is a commercial, vendor-hosted service with per-user or per-volume pricing, a broad connector list (Google Workspace, Microsoft 365, Box, Dropbox, Egnyte, ShareFile, Slack, Teams, Google Chat, email), SaaS license management, pre-migration analysis reports, and managed migration services. Open Cloud Migration matches those capabilities and adds: free, open source licensing with no per-user fees and a compute and egress cost estimator; self-hosting so Content never passes through a third party; an AI layer restricted to metadata by an auditable gateway with a local LLM by default; a guided wizard and reusable YAML runbooks that replace managed services for common scenarios; migration-as-code through a CLI, REST API, and GitOps workflows; self-healing within an allowlisted action set; post-migration checksum and permission reconciliation; rollback of migration batches; database migration; a community plugin SDK and connector registry; and an optional self-hosted multi-tenant mode for MSP partners.

## Glossary

- **Platform**: The complete Open Cloud Migration system, including backend, workers, database, and frontend.
- **Migration_Engine**: The backend component that plans, executes, and tracks migration jobs through Celery workers.
- **Connector**: A pluggable module that implements authentication, enumeration, read, and write operations for one cloud provider or database engine.
- **Storage_Connector**: A Connector for a file storage provider (Google Drive, OneDrive, SharePoint, Dropbox, Box, Egnyte, Citrix ShareFile).
- **Mail_Connector**: A Connector for a mailbox provider (Gmail/Google Workspace, Microsoft 365 Exchange Online, generic IMAP source).
- **Chat_Connector**: A Connector for a chat provider (Slack, Microsoft Teams, Google Chat).
- **Database_Connector**: A Connector for a database engine (PostgreSQL, MySQL, Microsoft SQL Server, MongoDB).
- **Migration_Job**: A user-defined unit of work that moves items from a source Connector to a destination Connector with a defined scope, mappings, and options.
- **Migration_Item**: A single file, folder, email message, calendar entry, contact, channel, chat message, database table, or database collection processed by a Migration_Job.
- **Batch**: A named subset of Migration_Items within a Migration_Job that is executed, validated, and rolled back as a unit.
- **Delta_Pass**: A re-run of a completed Migration_Job that transfers only Migration_Items created or modified since the previous pass.
- **Cutover**: The final Delta_Pass of a Migration_Job, after which the source is treated as retired for the migrated scope.
- **User_Mapping**: An association between a source account identity and a destination account identity.
- **Permission_Mapping**: The translation of source sharing permissions and roles into equivalent destination permissions.
- **Scheduler**: The component that starts Migration_Jobs and Delta_Passes at configured times or within configured windows.
- **Throughput_Controller**: The component that adjusts per-Connector concurrency according to observed provider rate-limit responses and latency.
- **Assessment_Report**: A pre-migration report of source scope counts, sizes, unsupported items, risks, path-length violations, and shared links.
- **Validation_Service**: The component that compares source and destination after migration using counts, sizes, checksums, and permissions.
- **Audit_Log**: The append-only record of administrative actions, job events, remediation actions, and AI requests.
- **Report_Service**: The component that produces assessment, job, item, error, validation, and permission reports.
- **SaaS_Manager**: The component that discovers SaaS applications, licenses, and user accounts across connected providers.
- **AI_Assistant**: The component that provides AI automation features using a configured LLM provider.
- **Migration_Wizard**: The guided frontend flow that connects a source and destination and drives discovery, mapping, planning, estimation, scheduling, delta, and Cutover to a single plan approval.
- **Migration_Plan**: A structured, schema-validated set of Migration_Jobs, Batches, mappings, schedules, and options produced by the Migration_Wizard or AI_Assistant.
- **Plan_Approval**: A single Administrator confirmation that authorizes the Platform to apply every action in one Migration_Plan.
- **Runbook**: A reusable, versioned YAML document describing a Migration_Plan template (for example "Google Workspace -> Microsoft 365 full tenant").
- **CLI**: The Platform command-line client that operates the Platform through the REST API.
- **Remediation_Allowlist**: The versioned list of safe automatic remediation actions (for example rename invalid path, re-queue throttled item, refresh token) that self-healing may execute.
- **Chat_Assistant**: The natural-language interface of the AI_Assistant that operates the Platform through Assistant_Actions.
- **Assistant_Action**: A named Platform API operation that the Chat_Assistant is permitted to invoke.
- **Cost_Estimator**: The component that estimates compute and network egress cost and duration for a Migration_Plan.
- **Plugin_SDK**: The published interface, test harness, and packaging format for community-built Connectors.
- **Connector_Registry**: A catalog of available Connector plugins with versions, signatures, and compatibility metadata.
- **Tenant**: In MSP_Mode, an isolated customer workspace with its own Connectors, jobs, users, Credential_Store keys, and Audit_Log scope.
- **MSP_Mode**: An optional self-hosted deployment mode in which one Platform installation serves multiple Tenants.
- **Residency_Policy**: An Administrator-defined rule restricting the regions in which workers, storage, and LLM_Providers may process data.
- **LLM_Provider**: A pluggable language model backend; local Ollama by default, OpenAI or Anthropic when an administrator opts in.
- **AI_Gateway**: The enforcement layer through which all data sent to an LLM_Provider passes, permitting only fields listed in the Metadata_Allowlist.
- **Metadata_Allowlist**: The versioned list of named metadata fields (for example item path, size, MIME type, timestamps, error codes, user display names, email addresses, database table names, column names, column types, constraints) permitted to reach an LLM_Provider.
- **Content**: The bytes of a file, the body or attachments of an email, the text or attachments of a chat message, or the row or document values stored in a database.
- **Administrator**: An authenticated operator of the Platform with configuration rights.
- **Credential_Store**: The encrypted storage for Connector OAuth tokens and secrets.

## Requirements

### Requirement 1: Connector Framework

**User Story:** As an Administrator, I want providers implemented as pluggable Connectors, so that new clouds can be added without changing the Migration_Engine.

#### Acceptance Criteria

1. THE Migration_Engine SHALL interact with providers exclusively through a common Connector interface covering authentication, enumeration, read, write, permission read, and permission write operations.
2. WHEN an Administrator authorizes a Connector, THE Platform SHALL complete the provider OAuth 2.0 or admin-consent flow and store the resulting tokens in the Credential_Store.
3. THE Credential_Store SHALL encrypt tokens and secrets at rest using a key supplied through environment variables, a secrets manager, or the auto-generated key defined in Requirement 27.
4. WHEN a stored access token expires, THE Connector SHALL refresh the token before the next provider API call.
5. IF a provider returns a rate-limit response, THEN THE Connector SHALL retry the request after the provider-specified delay, or with exponential backoff when no delay is specified.
6. IF token refresh fails, THEN THE Platform SHALL pause affected Migration_Jobs and notify the Administrator.

### Requirement 2: Core File Migration (Phase 1: Google Drive <-> OneDrive)

**User Story:** As an Administrator, I want to migrate files between Google Drive and OneDrive in either direction, so that users keep their data after a platform change.

#### Acceptance Criteria

1. THE Platform SHALL provide Storage_Connectors for Google Drive (My Drive and Shared Drives) and OneDrive for Business.
2. WHEN a Migration_Job starts, THE Migration_Engine SHALL enumerate the source scope and create one Migration_Item record per file and folder.
3. THE Migration_Engine SHALL preserve folder hierarchy, file names, and created and modified timestamps on the destination where the destination API supports setting timestamps.
4. WHEN migrating a Google Workspace native document, THE Migration_Engine SHALL convert the document to the corresponding Microsoft Office format (Docs to DOCX, Sheets to XLSX, Slides to PPTX).
5. WHEN migrating an Office file to Google Drive, THE Migration_Engine SHALL convert the file to Google native format where the Migration_Job conversion option is enabled.
6. IF a file name contains characters invalid on the destination, THEN THE Migration_Engine SHALL replace the invalid characters using a configurable substitution rule and record the original name in the item report.
7. IF a path exceeds the destination path length limit, THEN THE Migration_Engine SHALL record the Migration_Item as failed with error code PATH_TOO_LONG.
8. WHEN a file transfer completes, THE Migration_Engine SHALL verify the destination file size matches the source size and, where both providers expose a hash, verify the hash.
9. THE Migration_Engine SHALL stream file data from source to destination in chunks without persisting Content to local disk beyond a transient chunk buffer.
10. WHEN a file of 1 GB or larger is transferred, THE Migration_Engine SHALL use resumable upload sessions.
11. THE Migration_Engine SHALL migrate file version history where the Migration_Job version option is enabled and both providers support versions.
12. WHEN a Migration_Item fails, THE Migration_Engine SHALL retry the item up to a configurable count (default 3) before marking the item failed.
13. WHEN a worker restarts mid-job, THE Migration_Engine SHALL resume the Migration_Job from unprocessed Migration_Items without re-transferring completed items.
14. THE Migration_Engine SHALL distribute Migration_Items across Celery workers with a per-job concurrency limit that is either configured or set by the Throughput_Controller.

### Requirement 3: Additional Storage Clouds (Phase 2)

**User Story:** As an Administrator, I want to migrate between SharePoint, Dropbox, Box, Egnyte, and ShareFile as well, so that I can consolidate any combination of storage clouds.

#### Acceptance Criteria

1. THE Platform SHALL provide Storage_Connectors for SharePoint Online document libraries, Dropbox (individual and team spaces), Box, Egnyte, and Citrix ShareFile.
2. THE Migration_Engine SHALL support a Migration_Job between any source Storage_Connector and any destination Storage_Connector.
3. WHEN a source provider has a feature unsupported by the destination (for example Box notes or Dropbox Paper), THE Migration_Engine SHALL apply the configured fallback (export to a supported format or skip) and record the action in the item report.
4. WHEN migrating to SharePoint, THE Migration_Engine SHALL preserve source metadata in library columns where the Migration_Job metadata option maps the fields.
5. THE Migration_Engine SHALL support tenant-to-tenant Migration_Jobs where the source and destination use the same provider type (for example Microsoft 365 to Microsoft 365).

### Requirement 4: Connector Plugin SDK and Registry (Phase 2 SDK, Phase 11 Registry)

**User Story:** As a community developer, I want an SDK and a registry for Connectors, so that I can add providers and Administrators can install them without forking the Platform.

#### Acceptance Criteria

1. THE Plugin_SDK SHALL provide the Connector interface definition, a reference Connector, a conformance test suite, and a packaging format.
2. WHEN an Administrator installs a Connector plugin, THE Platform SHALL run the conformance test suite metadata checks and reject a plugin whose declared interface version is incompatible with the Platform.
3. THE Connector_Registry SHALL list each Connector plugin with name, version, author, license, supported operations, and compatible Platform versions.
4. IF a Connector plugin package signature fails verification, THEN THE Platform SHALL refuse installation and display the verification failure.
5. WHERE an Administrator enables unsigned plugins, THE Platform SHALL install unsigned Connector plugins after an explicit confirmation recorded in the Audit_Log.
6. THE Platform SHALL load Connector plugins without a Platform rebuild and apply the plugin after a worker restart.

### Requirement 5: User Mapping (Phase 3)

**User Story:** As an Administrator, I want to map source users to destination users, so that each user's data lands in the correct account.

#### Acceptance Criteria

1. THE Platform SHALL import source and destination user directories from connected Connectors.
2. THE Platform SHALL accept User_Mappings from CSV upload, manual entry, and automatic email-address matching.
3. IF a User_Mapping references a destination account that does not exist, THEN THE Platform SHALL flag the User_Mapping as invalid before the Migration_Job starts.
4. WHILE any User_Mapping in a Migration_Job is invalid or unconfirmed, THE Migration_Engine SHALL keep the affected users' items out of execution.
5. THE Platform SHALL export User_Mappings as CSV.

### Requirement 6: Permission Mapping (Phase 3)

**User Story:** As an Administrator, I want sharing permissions translated to the destination, so that collaborators keep their access.

#### Acceptance Criteria

1. WHEN a Migration_Item is written, THE Migration_Engine SHALL apply Permission_Mappings for each source permission whose principal has a valid User_Mapping or group mapping.
2. THE Platform SHALL provide a default role translation table per provider pair (for example Google Editor to OneDrive Edit) that an Administrator can override.
3. WHERE the Migration_Job external-sharing option is disabled, THE Migration_Engine SHALL skip permissions for principals outside the destination tenant and record each skip.
4. IF a source permission has no destination equivalent, THEN THE Migration_Engine SHALL apply the most restrictive equivalent role and record the downgrade in the permission report.
5. WHERE the Migration_Job notification option is disabled, THE Migration_Engine SHALL suppress destination sharing notification emails.

### Requirement 7: Delta Migration (Phase 4)

**User Story:** As an Administrator, I want to run incremental passes, so that users can keep working until Cutover.

#### Acceptance Criteria

1. WHEN a Delta_Pass runs, THE Migration_Engine SHALL transfer only Migration_Items created or modified at the source since the previous successful pass.
2. THE Migration_Engine SHALL use provider change feeds (for example Google Drive changes API, Microsoft Graph delta queries) where available, and modified-timestamp comparison otherwise.
3. WHEN a source item modified since the previous pass already exists at the destination, THE Migration_Engine SHALL apply the Migration_Job conflict policy (overwrite, keep both, or skip).
4. WHERE the Migration_Job deletion-sync option is enabled, THE Migration_Engine SHALL remove destination items whose source items were deleted since the previous pass.

### Requirement 8: Batch Rollback (Phase 4)

**User Story:** As an Administrator, I want to undo a migration Batch, so that I can recover from a wrong mapping or scope without manual cleanup.

#### Acceptance Criteria

1. THE Migration_Engine SHALL record, per Migration_Item, the destination object identifier, creation or overwrite status, and applied permissions needed to reverse the write.
2. WHEN an Administrator confirms a rollback of a Batch, THE Migration_Engine SHALL delete destination items created by the Batch and remove permissions applied by the Batch.
3. WHEN a rolled-back Migration_Item overwrote an existing destination item and the destination provider retains versions, THE Migration_Engine SHALL restore the prior destination version.
4. IF a Migration_Item cannot be reversed (for example an overwrite on a provider without versions, or a sent notification), THEN THE Report_Service SHALL list the Migration_Item as irreversible in the rollback report.
5. WHEN an Administrator requests a rollback, THE Platform SHALL display a rollback preview with counts of reversible and irreversible Migration_Items before confirmation.
6. THE Audit_Log SHALL record each rollback with actor, Batch, and per-item outcome counts.

### Requirement 9: Scheduling (Phase 5)

**User Story:** As an Administrator, I want to schedule jobs and delta passes, so that migrations run off-hours without manual intervention.

#### Acceptance Criteria

1. THE Scheduler SHALL start Migration_Jobs and Delta_Passes at a configured time, on a cron-style recurrence, or within a configured time window.
2. WHEN a scheduled time window ends while a Migration_Job is running, THE Scheduler SHALL pause the Migration_Job after in-flight Migration_Items finish.
3. THE Scheduler SHALL evaluate schedules in the time zone configured on each schedule.
4. WHEN an Administrator pauses, resumes, or cancels a Migration_Job, THE Migration_Engine SHALL apply the action within 30 seconds.

### Requirement 10: Adaptive Throughput (Phase 5)

**User Story:** As an Administrator, I want concurrency tuned to provider limits automatically, so that migrations run as fast as providers allow without manual tuning.

#### Acceptance Criteria

1. WHERE adaptive throughput is enabled on a Migration_Job, THE Throughput_Controller SHALL adjust per-Connector concurrency between a configured minimum and maximum.
2. WHEN the rate of provider rate-limit responses for a Connector exceeds a configurable threshold (default 2 percent of requests over 60 seconds), THE Throughput_Controller SHALL reduce concurrency for that Connector.
3. WHILE a Connector receives no rate-limit responses for a configurable interval (default 120 seconds) and concurrency is below the maximum, THE Throughput_Controller SHALL increase concurrency for that Connector by one step.
4. THE Throughput_Controller SHALL apply a shared concurrency budget per provider account across all Migration_Jobs using that account.
5. THE Report_Service SHALL record each concurrency change with timestamp, Connector, old value, new value, and trigger.

### Requirement 11: Pre-Migration Assessment (Phase 6)

**User Story:** As an Administrator, I want an assessment report before running a migration, so that I can see risks and size before committing.

#### Acceptance Criteria

1. WHEN an Administrator requests an assessment for a source scope, THE Report_Service SHALL produce an Assessment_Report from source metadata without transferring Content.
2. THE Assessment_Report SHALL include item counts by type, total and per-user sizes, largest items, and version counts.
3. THE Assessment_Report SHALL list items unsupported by the selected destination with the fallback that would apply.
4. THE Assessment_Report SHALL list items whose projected destination path exceeds the destination path length limit or contains invalid characters.
5. THE Assessment_Report SHALL list shared links and external shares with principal type and access level.
6. THE Assessment_Report SHALL list risks including unmapped users, permissions without a destination equivalent, and destination quota shortfalls.
7. THE Report_Service SHALL export the Assessment_Report as CSV and PDF.

### Requirement 12: Reports and Audit Logs (Phase 6)

**User Story:** As an Administrator, I want reports and an audit trail, so that I can prove migration completeness and track who did what.

#### Acceptance Criteria

1. THE Report_Service SHALL provide per-job summary reports with item counts by status, bytes transferred, duration, and throughput.
2. THE Report_Service SHALL provide item-level reports listing source path, destination path, status, error code, and applied permission actions.
3. THE Report_Service SHALL export reports as CSV and PDF.
4. THE Audit_Log SHALL record each administrative action, job state change, automatic remediation, and AI_Gateway request with timestamp, actor, and action details.
5. THE Audit_Log SHALL store entries in append-only form, rejecting update and delete operations through the Platform API.
6. WHILE a Migration_Job is running, THE Platform SHALL display live progress in the frontend refreshed at least every 10 seconds.
7. WHEN a Migration_Job completes or fails, THE Platform SHALL send a notification by email or webhook as configured.

### Requirement 13: Post-Migration Validation and Reconciliation (Phase 6)

**User Story:** As an Administrator, I want the destination checked against the source after migration, so that I can prove completeness and fix gaps automatically.

#### Acceptance Criteria

1. WHEN a Migration_Job or Batch completes, THE Validation_Service SHALL compare source and destination item counts, sizes, and folder structure for the migrated scope.
2. WHERE both providers expose a content hash, THE Validation_Service SHALL compare source and destination hashes per Migration_Item.
3. THE Validation_Service SHALL compare applied destination permissions against the expected Permission_Mappings and report each difference.
4. WHERE auto-retry of mismatches is enabled, WHEN the Validation_Service detects a mismatched or missing Migration_Item, THE Migration_Engine SHALL re-queue the Migration_Item up to the configured retry count.
5. THE Report_Service SHALL produce a validation report listing matched, mismatched, missing, and re-queued Migration_Items.

### Requirement 14: Compliance Aids (Phase 6)

**User Story:** As a compliance officer, I want residency, encryption, audit export, and no content retention, so that migrations meet regulatory obligations.

#### Acceptance Criteria

1. WHERE a Residency_Policy is configured, THE Platform SHALL assign Migration_Jobs only to workers labeled with a region permitted by the Residency_Policy.
2. WHERE a Residency_Policy is configured, THE AI_Gateway SHALL route requests only to LLM_Providers whose configured region is permitted by the Residency_Policy.
3. THE Platform SHALL transfer data to and from providers over TLS 1.2 or later.
4. THE Platform SHALL encrypt the PostgreSQL data volume backups at rest.
5. WHEN a Migration_Item transfer completes or fails, THE Migration_Engine SHALL discard the transient chunk buffer holding Content for that Migration_Item.
6. THE Platform SHALL export the Audit_Log for a selected time range as CSV and JSON Lines with a SHA-256 digest of the export file.
7. THE Platform SHALL purge item-level metadata older than a configurable retention period while retaining Audit_Log entries.

### Requirement 15: Email and Mailbox Migration (Phase 7)

**User Story:** As an Administrator, I want to migrate mailboxes between Google Workspace and Microsoft 365, so that users keep their mail, calendars, and contacts.

#### Acceptance Criteria

1. THE Platform SHALL provide Mail_Connectors for Gmail/Google Workspace and Microsoft 365 Exchange Online, and a generic IMAP source Mail_Connector.
2. THE Migration_Engine SHALL migrate email messages with attachments, folders or labels, calendar events, and contacts.
3. WHEN migrating Gmail labels to Exchange, THE Migration_Engine SHALL map each label to a folder according to the configured label strategy.
4. THE Migration_Engine SHALL preserve message sent and received timestamps, sender, recipients, and read state.
5. THE Migration_Engine SHALL support date-range filters and folder include or exclude filters per Migration_Job.
6. WHEN a mailbox Delta_Pass runs, THE Migration_Engine SHALL transfer only messages not already present at the destination, identified by Message-ID.

### Requirement 16: Chat Migration (Phase 8)

**User Story:** As an Administrator, I want to migrate Slack, Teams, and Google Chat conversations, so that conversation history is retained.

#### Acceptance Criteria

1. THE Platform SHALL provide a Slack source Chat_Connector, a Microsoft Teams source and destination Chat_Connector, and a Google Chat source and destination Chat_Connector.
2. THE Migration_Engine SHALL migrate public channels, private channels, and direct messages selected in the Migration_Job, with message threads, reactions where supported, and file attachments.
3. THE Migration_Engine SHALL map source channels or spaces to destination teams, channels, or spaces according to an Administrator-defined channel mapping.
4. WHEN posting historical messages to Teams, THE Migration_Engine SHALL use the Teams migration (import) mode to preserve original author and timestamp.
5. WHEN posting historical messages to Google Chat, THE Migration_Engine SHALL use the Google Chat import mode to preserve original author and timestamp.
6. WHEN a source message author has no valid User_Mapping, THE Migration_Engine SHALL post the message under a configured fallback account and include the original author name in the message.
7. WHEN the destination is Teams, THE Migration_Engine SHALL place source file attachments in the SharePoint folder of the mapped Teams channel.

### Requirement 17: SaaS Management (Phase 9)

**User Story:** As an Administrator, I want visibility into SaaS applications and licenses, so that I can reduce unused spend and manage user lifecycle.

#### Acceptance Criteria

1. THE SaaS_Manager SHALL discover SaaS applications connected through Google Workspace and Microsoft Entra ID OAuth grants and SSO configurations.
2. THE SaaS_Manager SHALL list license assignments per user for connected providers.
3. WHEN a licensed account has no sign-in activity for a configurable number of days (default 90), THE SaaS_Manager SHALL flag the license as inactive.
4. WHEN an Administrator triggers user offboarding, THE SaaS_Manager SHALL execute the configured offboarding steps (data transfer job, license removal, account suspension) after Administrator confirmation.
5. THE SaaS_Manager SHALL report the monthly cost of inactive licenses using Administrator-entered per-license prices.

### Requirement 18: AI Metadata-Only Enforcement (Phase 10)

**User Story:** As a security officer, I want the AI layer to see only metadata, so that no file, email, chat, or database Content leaves the Platform to an LLM.

#### Acceptance Criteria

1. THE AI_Assistant SHALL send all LLM_Provider requests through the AI_Gateway.
2. THE AI_Gateway SHALL forward only fields named in the Metadata_Allowlist and drop all other fields before the request reaches the LLM_Provider.
3. IF a request payload contains a field absent from the Metadata_Allowlist, THEN THE AI_Gateway SHALL remove the field and record the removal in the Audit_Log.
4. THE AI_Gateway SHALL reject any payload field typed as Content (file bytes, email body, email attachment, chat message text, chat attachment, database row or document values).
5. THE AI_Gateway SHALL truncate each allowlisted string field to a configurable maximum length (default 1024 characters).
6. THE AI_Gateway SHALL record every outbound LLM_Provider request, with the forwarded field names and destination LLM_Provider, in the Audit_Log.
7. THE Platform SHALL run without an LLM_Provider, with every AI_Assistant feature disabled and all non-AI features available.
8. WHEN an Administrator modifies the Metadata_Allowlist, THE Platform SHALL create a new allowlist version and record the change in the Audit_Log.

### Requirement 19: Pluggable LLM Providers (Phase 10)

**User Story:** As an Administrator, I want to choose the LLM backend, so that I control where metadata is processed.

#### Acceptance Criteria

1. THE AI_Assistant SHALL use a local Ollama LLM_Provider by default.
2. WHERE an Administrator explicitly enables an external LLM_Provider (OpenAI or Anthropic) and supplies an API key, THE AI_Assistant SHALL route requests to that LLM_Provider.
3. WHEN an Administrator enables an external LLM_Provider, THE Platform SHALL display a confirmation that lists the Metadata_Allowlist fields to be sent.
4. IF the configured LLM_Provider is unreachable, THEN THE AI_Assistant SHALL report the AI feature as unavailable and leave non-AI workflows unaffected.

### Requirement 20: AI Automation Features (Phase 10)

**User Story:** As an Administrator, I want AI help with mapping, planning, errors, scheduling, and job setup, so that migrations need less manual effort.

#### Acceptance Criteria

1. WHEN an Administrator requests automatic user mapping, THE AI_Assistant SHALL propose User_Mappings with a confidence score for source users left unmatched by exact email matching, using names, emails, and directory attributes.
2. THE Platform SHALL require Administrator confirmation, given either per action or through one Plan_Approval covering the action, before applying any AI-proposed User_Mapping, Migration_Job, schedule, retry, or destructive action.
3. WHEN an Administrator requests a migration plan, THE AI_Assistant SHALL produce a Migration_Plan with proposed Batches, estimated duration, and identified risks from item counts, sizes, types, and path statistics.
4. WHEN Migration_Items fail, THE AI_Assistant SHALL group failures by error code and pattern and propose a diagnosis and retry or remediation action per group.
5. WHEN an Administrator requests schedule optimization, THE AI_Assistant SHALL propose time windows and concurrency settings based on historical throughput and rate-limit events.
6. WHEN an Administrator describes a job in natural language, THE AI_Assistant SHALL produce a structured Migration_Job draft (source, destination, scope, mappings, options, schedule) displayed for review and editing.
7. IF the AI_Assistant output fails schema validation, THEN THE Platform SHALL discard the output and display a validation error to the Administrator.

### Requirement 21: One-Click Guided Migration Wizard (Phase 10)

**User Story:** As an Administrator, I want a guided wizard that builds the whole migration for me, so that I can run a migration with one approval instead of configuring every step.

#### Acceptance Criteria

1. WHEN an Administrator starts the Migration_Wizard, THE Migration_Wizard SHALL prompt for a source and a destination and complete Connector authorization for both.
2. WHEN both Connectors are authorized, THE Migration_Wizard SHALL discover source users, groups, drives, mailboxes, and channels and produce an Assessment_Report.
3. WHEN discovery completes, THE Migration_Wizard SHALL propose User_Mappings and Permission_Mappings using exact email matching followed by AI_Assistant matching.
4. WHEN mappings are proposed, THE Migration_Wizard SHALL build a Migration_Plan including Batches, initial pass, Delta_Pass schedule, and Cutover time.
5. THE Migration_Wizard SHALL display the Cost_Estimator duration and cost estimate for the Migration_Plan before approval.
6. THE Migration_Wizard SHALL display every proposed mapping, Batch, schedule, and destructive option in the Migration_Plan for review and editing before approval.
7. WHEN an Administrator gives Plan_Approval, THE Platform SHALL apply the entire Migration_Plan, schedule the initial pass, Delta_Passes, and Cutover, and record the Plan_Approval with the plan version in the Audit_Log.
8. IF a Migration_Plan is edited after Plan_Approval, THEN THE Platform SHALL require a new Plan_Approval before applying the changed actions.
9. WHILE an LLM_Provider is unavailable, THE Migration_Wizard SHALL build the Migration_Plan using rule-based matching and default templates.
10. THE Migration_Wizard SHALL complete a default Migration_Plan from source and destination selection to Plan_Approval in no more than 6 Administrator screens.

### Requirement 22: Runbooks and Migration-as-Code (Phase 10 Runbooks, Phase 1 API and CLI)

**User Story:** As an Administrator, I want reusable YAML runbooks, a CLI, and a REST API, so that I can repeat, share, review, and version migrations like code.

#### Acceptance Criteria

1. THE Platform SHALL expose every frontend operation through a versioned REST API documented with an OpenAPI specification.
2. THE CLI SHALL provide commands to create, validate, apply, run, pause, resume, cancel, report, and roll back Migration_Plans through the REST API.
3. THE Platform SHALL import and export Migration_Plans as Runbooks in YAML validated against a published JSON Schema.
4. THE Platform SHALL ship built-in Runbooks for at least "Google Workspace -> Microsoft 365 full tenant", "Microsoft 365 -> Google Workspace full tenant", "Box -> SharePoint", "Dropbox -> OneDrive", and "Slack -> Teams".
5. THE Runbook format SHALL reference Connectors and secrets by name and exclude tokens, secrets, and Content.
6. WHEN the CLI applies a Runbook, THE Platform SHALL display a diff between the Runbook and the current Platform state before applying.
7. WHEN an Administrator configures a Git repository for Runbooks, THE Platform SHALL detect a committed Runbook change and create a pending Migration_Plan awaiting Plan_Approval.
8. IF a Runbook fails schema validation, THEN THE Platform SHALL reject the Runbook and report each validation error with its YAML path.

### Requirement 23: Self-Healing Remediation (Phase 10)

**User Story:** As an Administrator, I want common errors fixed automatically and safely, so that migrations finish without constant monitoring.

#### Acceptance Criteria

1. WHERE self-healing is enabled on a Migration_Job, WHEN the AI_Assistant or rule-based classifier assigns a failed Migration_Item to an error class mapped to a Remediation_Allowlist action, THE Migration_Engine SHALL execute the mapped action.
2. THE Remediation_Allowlist SHALL contain by default: rename invalid path characters, shorten paths using the configured rule, re-queue throttled items with backoff, refresh expired tokens, and retry transient network errors.
3. IF a proposed remediation action is absent from the Remediation_Allowlist, THEN THE Migration_Engine SHALL hold the action for Administrator confirmation.
4. THE Remediation_Allowlist SHALL exclude actions that delete source or destination items or change permissions.
5. THE Audit_Log SHALL record each automatic remediation with Migration_Item, error class, action, actor "self-healing", and outcome.
6. WHEN the same remediation action fails 3 times for one Migration_Item, THE Migration_Engine SHALL stop remediation for that Migration_Item and mark the Migration_Item failed.
7. WHEN an Administrator modifies the Remediation_Allowlist, THE Platform SHALL create a new allowlist version and record the change in the Audit_Log.

### Requirement 24: Natural-Language Chat Assistant (Phase 10)

**User Story:** As an Administrator, I want to operate the Platform by chat, so that I can create, monitor, pause, and report on migrations without navigating screens.

#### Acceptance Criteria

1. THE Chat_Assistant SHALL invoke Platform operations exclusively through Assistant_Actions that call the REST API with the requesting Administrator's permissions.
2. THE Chat_Assistant SHALL support Assistant_Actions for creating Migration_Plan drafts, listing and querying job status, pausing, resuming, generating reports, and running assessments.
3. WHEN the Chat_Assistant selects an Assistant_Action that applies, deletes, cancels, or rolls back, THE Chat_Assistant SHALL display the action and parameters and wait for Administrator confirmation.
4. IF a requested operation has no matching Assistant_Action or exceeds the Administrator's role, THEN THE Chat_Assistant SHALL decline and state the reason.
5. THE Chat_Assistant SHALL send conversation context to the LLM_Provider only through the AI_Gateway.
6. THE Audit_Log SHALL record each Assistant_Action invocation with the requesting Administrator and parameters.

### Requirement 25: Cost Transparency (Phase 6 Estimator, all phases licensing)

**User Story:** As an Administrator, I want free licensing and a cost estimate, so that I know the real infrastructure cost of a migration in advance.

#### Acceptance Criteria

1. THE Platform SHALL be distributed under an OSI-approved open source license with all features available without per-user, per-gigabyte, or license-key fees.
2. WHEN an Administrator requests an estimate for a Migration_Plan, THE Cost_Estimator SHALL report estimated duration, worker compute hours, and network egress volume.
3. WHERE an Administrator enters compute and egress unit prices, THE Cost_Estimator SHALL report estimated cost in the configured currency.
4. WHEN a Migration_Job completes, THE Report_Service SHALL report actual duration, worker compute hours, and egress volume next to the estimate.

### Requirement 26: Security and Access Control

**User Story:** As an Administrator, I want controlled access to the Platform, so that only authorized operators can run migrations.

#### Acceptance Criteria

1. THE Platform SHALL require authentication for every API endpoint except health checks.
2. THE Platform SHALL support local accounts and OIDC single sign-on.
3. THE Platform SHALL enforce role-based access with at least Admin, Operator, and Viewer roles.
4. THE Platform SHALL serve the frontend and API over TLS in documented deployment configurations.
5. THE Platform SHALL exclude tokens, secrets, and Content from application logs.
6. THE Platform SHALL support API tokens scoped to a role for CLI and automation use.

### Requirement 27: Zero-Config Deployment (Phase 1)

**User Story:** As an Administrator, I want a one-command install with no manual database work, so that I can run the Platform without backend expertise.

#### Acceptance Criteria

1. THE Platform SHALL deploy as a single-tenant installation by default with the single command `docker compose up`.
2. THE Platform SHALL deploy on Kubernetes with a single `helm install` command using a provided Helm chart.
3. THE Platform SHALL read configuration from environment variables and mounted secret files.
4. WHEN the Platform starts with no existing secrets, THE Platform SHALL generate the Credential_Store encryption key, session secret, and database password and persist them to a protected volume or Kubernetes Secret.
5. WHEN the Platform starts with a newer version, THE Platform SHALL apply pending PostgreSQL schema migrations before accepting requests.
6. WHEN the Platform starts for the first time, THE Platform SHALL present a setup wizard in the UI that creates the first Administrator account and configures TLS, notifications, and an optional LLM_Provider.
7. THE Platform SHALL back up the PostgreSQL database on a configurable schedule (default daily) and retain a configurable number of backups (default 7).
8. THE Platform SHALL restore a selected backup through a single CLI command.
9. THE Platform SHALL scale Celery worker replicas independently of the API service.
10. THE Platform SHALL expose health and Prometheus-format metrics endpoints.

### Requirement 28: Accessibility and Internationalization (all phases)

**User Story:** As an Administrator with accessibility needs or a non-English language, I want an accessible, localized UI, so that I can operate the Platform effectively.

#### Acceptance Criteria

1. THE Platform frontend SHALL conform to WCAG 2.1 Level AA.
2. THE Platform frontend SHALL support complete keyboard operation of every workflow, including the Migration_Wizard.
3. THE Platform frontend SHALL load all user-facing strings from locale resource files.
4. THE Platform frontend SHALL ship English as the default locale and accept community-contributed locales without code changes.
5. THE Platform frontend SHALL format dates, times, numbers, and sizes according to the selected locale.
6. WHERE a right-to-left locale is selected, THE Platform frontend SHALL render layouts in right-to-left direction.

### Requirement 29: Database Migration (Phase 11)

**User Story:** As an Administrator, I want to migrate databases between instances and clouds, so that I can move application data with the same tool.

#### Acceptance Criteria

1. THE Platform SHALL provide Database_Connectors for PostgreSQL, MySQL, Microsoft SQL Server, and MongoDB.
2. THE Migration_Engine SHALL migrate schema (tables, columns, types, indexes, constraints, views, sequences) and data between Database_Connectors of the same or different engines.
3. WHEN an Administrator requests AI schema mapping for a heterogeneous Migration_Job, THE AI_Assistant SHALL propose type and object mappings using schema metadata only, sent through the AI_Gateway.
4. IF a source schema object has no destination equivalent, THEN THE Migration_Engine SHALL list the object in the Assessment_Report with the proposed fallback.
5. WHEN a table transfer completes, THE Validation_Service SHALL compare source and destination row counts and per-table checksums.
6. WHERE the source engine supports change data capture, THE Migration_Engine SHALL run Delta_Passes from the change stream until Cutover.
7. THE Migration_Engine SHALL require Plan_Approval or Administrator confirmation before writing to a destination database containing existing objects with matching names.

### Requirement 30: Multi-Tenant MSP Mode (Phase 11)

**User Story:** As an MSP partner, I want to run migrations for many customers from one self-hosted installation, so that I can serve clients without separate deployments.

#### Acceptance Criteria

1. WHERE MSP_Mode is enabled, THE Platform SHALL isolate Connectors, Migration_Jobs, User_Mappings, reports, and Audit_Log entries per Tenant.
2. WHERE MSP_Mode is enabled, THE Credential_Store SHALL encrypt each Tenant's tokens with a Tenant-specific key.
3. WHERE MSP_Mode is enabled, THE Platform SHALL provide an MSP Administrator role that creates Tenants and switches between Tenants, recording each switch in the Audit_Log.
4. IF a request references a resource belonging to a different Tenant than the requester's active Tenant, THEN THE Platform SHALL reject the request with an authorization error.
5. WHERE MSP_Mode is enabled, THE Platform SHALL support per-Tenant worker quotas and per-Tenant usage reports.
6. WHERE MSP_Mode is enabled, THE Platform SHALL apply per-Tenant branding (logo and name) to reports and the Tenant user interface.
7. WHILE MSP_Mode is disabled, THE Platform SHALL operate as a single-tenant installation.
