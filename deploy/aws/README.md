# AWS test environment

A disposable environment for testing real database migrations. `setup-test-env.ps1`
creates it with the AWS CLI; `teardown-test-env.ps1` deletes all of it.

| Resource | Details |
|---|---|
| `ocm-test-server` | EC2 t3.large, Amazon Linux 2023, encrypted 40 GB gp3, IMDSv2 only. Runs the Docker Compose stack from this repository. |
| `ocm-test-src-pg` | RDS PostgreSQL, database `ocm_src`: the migration source. |
| `ocm-test-dst-pg` | RDS PostgreSQL, database `ocm_dst`: same-engine destination. |
| `ocm-test-dst-mysql` | RDS MySQL, database `ocm_dst`: cross-engine destination. |

Security: the server's security group has **no inbound rules**; you reach it only through
AWS Systems Manager Session Manager (shell and port forwarding), so no SSH key or public
port exists. The databases are not publicly accessible, accept connections only from the
server's security group, are encrypted, require TLS, and their master passwords are
generated and stored by RDS in Secrets Manager. The server's IAM role can read only those
secrets. The web UI and API listen on the server's loopback interface only.

Cost while running: roughly USD 0.13 per hour (EC2 t3.large plus three db.t4g.micro),
plus storage. Run the teardown when you finish.

## 1. Prerequisites on your PC

- AWS CLI v2 signed in to the account (`aws sts get-caller-identity`).
- The Session Manager plugin:
  `winget install --id Amazon.SessionManagerPlugin -e`
  (or the installer from the AWS documentation), then open a new terminal.

## 2. Create the environment

```powershell
powershell -ExecutionPolicy Bypass -File deploy\aws\setup-test-env.ps1
```

It prints the instance id when done (about 10 minutes). The server then builds and starts
the stack on first boot (another 10-15 minutes). The instance id is also in
`$HOME\.ocm-test-env.json`.

## 3. Open a shell on the server and wait for the stack

```powershell
$id = (Get-Content $HOME\.ocm-test-env.json | ConvertFrom-Json).instance
aws ssm start-session --target $id
```

On the server:

```sh
sudo -i
tail -f /var/log/ocm-setup.log     # wait until /opt/ocm/.ready exists, then Ctrl+C
ocm-compose ps                     # every service healthy
```

## 4. Quick check: one command runs real migrations

On the server (as root), this creates the first Administrator if none exists, seeds the
source, creates and registers the connectors, and runs PostgreSQL to PostgreSQL and
PostgreSQL to MySQL jobs, then prints row counts and totals from all three databases:

```sh
bash /opt/ocm/deploy/aws/smoke-migration.sh
```

The Administrator is `admin@ocm-test.local`; its generated password is in SSM Parameter
Store. Read it from your PC with:

```powershell
aws ssm get-parameter --name /ocm-test/admin-password --with-decryption --query Parameter.Value --output text
```

Steps 5 to 9 below do the same by hand, through the UI and API.

## 4b. Load sample data into the source database (manual path)

```sh
ocm-db-sql ocm-test-src-pg < /opt/ocm/deploy/aws/seed-source.sql
```

This creates `customers` (50,000 rows), `products` (2,000), `orders` (100,000) and
`order_items` (180,000), with serial ids, defaults, CHECK and UNIQUE constraints, foreign
keys, indexes, `jsonb`, `text[]`, `bytea`, a view and sequences.

## 5. Open the web UI on your PC

In a second terminal on your PC (keep it open):

```powershell
aws ssm start-session --target $id --document-name AWS-StartPortForwardingSession --parameters portNumber=8080,localPortNumber=8080
```

Browse to http://localhost:8080. If you ran step 4, sign in as `admin@ocm-test.local` with
the password from SSM; otherwise the setup wizard asks you to create the first Administrator.

## 6. Create the connectors and register the endpoints

In the UI, **Connectors**: add two connectors of type `postgresql`, named `source-pg` and
`dest-pg` (and one of type `mysql` named `dest-mysql` for the cross-engine test). Copy each
connector's id from its page (or from `GET /api/v1/connectors`).

On the server, bind each connector to its RDS database. The URL with the password goes
into a file only the worker can read; it is never shown or stored in the OCM database:

```sh
ocm-db-endpoint ocm-test-src-pg   <source-pg id>  source
ocm-db-endpoint ocm-test-dst-pg   <dest-pg id>    destination
ocm-db-endpoint ocm-test-dst-mysql <dest-mysql id> destination
```

## 7. Run a migration (PostgreSQL to PostgreSQL)

Create the job through the API (Administrator session: the browser's developer tools show
the bearer token, or create an API token under your profile). From your PC, with the port
forward open:

```powershell
$h = @{ Authorization = "Bearer <token>" }
$body = @{ kind = 'database'; source_conn = '<source-pg id>'; dest_conn = '<dest-pg id>'
  scope = @{ tables = @('customers','products','orders','order_items') }
  options = @{ accept_type_fallbacks = $true } } | ConvertTo-Json -Depth 5
$job = Invoke-RestMethod -Method Post -Uri http://localhost:8080/api/v1/jobs -Headers $h -ContentType 'application/json' -Body $body
```

1. **Assess**: `Invoke-RestMethod -Method Post -Uri http://localhost:8080/api/v1/jobs/$($job.id)/assessment -Headers $h`,
   then open **Jobs > Reports > Assessment** in the UI. Expect the serial ids, `now()`
   default, CHECK constraints, the view and the sequences listed with their follow-ups,
   and `attrs`/`tags` listed as JSON text fallbacks.
2. **Run**: `Invoke-RestMethod -Method Post -Uri http://localhost:8080/api/v1/jobs/$($job.id)/run -Headers $h`.
   The job goes `enumerating` to `completed` (about a minute). Tables are created in
   dependency order, rows are copied in keyset batches, and each table is verified with a
   row count and an order-independent SHA-256 checksum before the transaction commits; any
   mismatch rolls the whole copy back.
3. **Verify** on the server:

   ```sh
   echo "select count(*) from orders; select sum(total) from orders;" | ocm-db-sql ocm-test-src-pg
   echo "select count(*) from orders; select sum(total) from orders;" | ocm-db-sql ocm-test-dst-pg
   ```

4. **Run again**: a second job into the same destination fails before writing anything,
   because the tables exist (Req 29.7). To replace them, create a plan with a
   `database_overwrite` action for those tables, approve it, and apply it
   (`/api/v1/plans`), then run the job.

## 8. Cross-engine: PostgreSQL to MySQL

Repeat step 7 with `dest_conn` set to the `dest-mysql` connector. Check on the server:

```sh
echo "select count(*), sum(total) from orders;" | ocm-db-sql ocm-test-dst-mysql
```

## 9. Delta passes (changes after the first copy)

Install the change journal on the source before the first copy, and create the job with
`options.capture_changes = true` (and `mirror_deletes = true` to replay deletions):

```sh
ocm-db-sql ocm-test-src-pg < /opt/ocm/deploy/compose/postgres-capture.sql
echo "CREATE TRIGGER ocm_capture AFTER INSERT OR UPDATE OR DELETE ON orders FOR EACH ROW EXECUTE FUNCTION public.ocm_capture('id');" | ocm-db-sql ocm-test-src-pg
```

After the job completes, change rows in the source, then start a delta pass:
`POST /api/v1/jobs/<id>/delta`. Only the changed rows are replayed, each verified.

## 10. Logs and troubleshooting

```sh
ocm-compose logs -f worker     # migration worker
ocm-compose logs -f api
```

A failed job reports "Database snapshot failed; check endpoint settings and schema
compatibility"; the worker log has the cause. Common ones: an endpoint file missing (step
6), a table without a primary key, or a table referencing a table outside the selection.

## 11. Remove everything

```powershell
powershell -ExecutionPolicy Bypass -File deploy\aws\teardown-test-env.ps1
```
