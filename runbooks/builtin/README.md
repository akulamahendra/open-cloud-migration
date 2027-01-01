# Built-in Runbooks

Reusable `apiVersion: ocm/v1`, `kind: Runbook` YAML templates shipped with the Platform (Requirement 22.4):

| File | Migration |
|---|---|
| `gws-to-m365-full-tenant.yaml` | Google Workspace -> Microsoft 365 full tenant |
| `m365-to-gws-full-tenant.yaml` | Microsoft 365 -> Google Workspace full tenant |
| `box-to-sharepoint.yaml` | Box -> SharePoint |
| `dropbox-to-onedrive.yaml` | Dropbox -> OneDrive |
| `slack-to-teams.yaml` | Slack -> Teams |

Every file validates against the published JSON Schema in `../runbook.schema.json`
(also served at `GET /api/v1/runbooks/schema`). Connectors are referenced by name
(`connectorRef`); edit the names to match your connectors, then import:

```sh
ocm runbook apply runbooks/builtin/box-to-sharepoint.yaml
```

`apply` shows the diff against the Platform state and creates a Migration_Plan that waits for a
Plan_Approval. Runbooks never contain tokens, secrets or Content.
