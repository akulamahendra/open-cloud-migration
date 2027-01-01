# ocm-cli
The `ocm` command-line client. It operates the Platform through the REST API using role-scoped API tokens.

```powershell
ocm config set --api-url https://ocm.example.com   # optional: --ca-bundle corp-ca.pem
ocm config set-token                                # hidden prompt; or: ... | ocm config set-token --stdin
ocm job run <job-id> --wait                         # follow progress until the job ends
ocm job pause|resume|cancel <job-id>
ocm job delta <job-id>                              # copy changes since the last pass
ocm batch rollback <job-id> <batch-id> [--yes] [--wait]  # preview, confirm, undo a batch
ocm report get <job-id> --json
ocm backup list                                     # backup commands run inside the deployment
ocm backup restore <backup-id>
```

Settings come from flags (`--api-url`, `--token`, `--ca-bundle`, placed before the command),
then `OCM_API_URL`, `OCM_TOKEN`, `OCM_CA_BUNDLE`, then the config file
(`ocm config show` prints its path; `OCM_CONFIG` overrides it). The file is written with
mode 0600 where the OS supports it, and the token is never printed. The API URL must use
`https://`, except for `localhost`. TLS certificates are always verified.

Every API command accepts `--json`. Exit codes: 0 success, 1 API or network error (the code,
message and request_id are printed to stderr; `job run --wait` also exits 1 when the job fails
or is cancelled), 2 usage or configuration error, 3 authentication or authorization error
(HTTP 401/403).
