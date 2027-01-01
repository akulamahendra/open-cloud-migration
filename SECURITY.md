# Security Policy

## Supported versions

Until 1.0, only the latest release on `main` receives security fixes.

## Reporting a vulnerability

Do not open a public issue. Use GitHub's **Report a vulnerability** button (Security tab, private vulnerability reporting) on this repository.

Include the affected component (backend, CLI, SDK, frontend, Helm chart, plugin), version or commit, reproduction steps and impact. We aim to acknowledge reports within 3 business days and to ship a fix or mitigation within 90 days, coordinating disclosure with you.

## Scope notes

Open Cloud Migration handles provider OAuth tokens and tenant data. Reports about credential storage (`ocm.credential_store`), plugin signature verification (`ocm.plugins.signature`), tenant isolation, and the audit log are especially valuable.
