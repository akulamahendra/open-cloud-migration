#!/bin/bash
# Register an RDS database as the source or destination endpoint of an OCM connector.
#
#   sudo ocm-db-endpoint <rds-instance-id> <connector-id> <source|destination> [tenant-id]
#
# Writes <endpoints>/<tenant>/<connector-id>.<role> with the connection URL the worker
# reads (ocm.engine.database._endpoint). The password comes from the RDS-managed secret
# in Secrets Manager and is never printed. TLS is verified against the RDS CA bundle.
set -euo pipefail

DB_ID=${1:?rds instance id}
CONNECTOR=${2:?connector id}
ROLE=${3:?source or destination}
TENANT=${4:-00000000-0000-0000-0000-000000000001}
ROOT=/opt/ocm-db-endpoints
CA=/run/ocm-databases/rds-ca.pem   # the path inside the worker container

[[ $ROLE == source || $ROLE == destination ]] || { echo "role must be source or destination" >&2; exit 2; }
[[ $CONNECTOR =~ ^[0-9a-f-]{36}$ && $TENANT =~ ^[0-9a-f-]{36}$ ]] || { echo "ids must be UUIDs" >&2; exit 2; }

TOKEN=$(curl -fsS -X PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 60')
REGION=$(curl -fsS -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/placement/region)
INFO=$(aws rds describe-db-instances --region "$REGION" --db-instance-identifier "$DB_ID" \
  --query 'DBInstances[0].{e:Engine,h:Endpoint.Address,p:Endpoint.Port,d:DBName,s:MasterUserSecret.SecretArn}' --output json)
SECRET=$(aws secretsmanager get-secret-value --region "$REGION" \
  --secret-id "$(jq -r .s <<<"$INFO")" --query SecretString --output text)

URL=$(INFO="$INFO" SECRET="$SECRET" CA="$CA" python3 - <<'PY'
import json, os
from urllib.parse import quote
info, secret = json.loads(os.environ["INFO"]), json.loads(os.environ["SECRET"])
user, password = quote(secret["username"], safe=""), quote(secret["password"], safe="")
host, port, db, ca = info["h"], info["p"], info["d"], quote(os.environ["CA"], safe="/")
if info["e"].startswith("postgres"):
    print(f"postgresql+psycopg://{user}:{password}@{host}:{port}/{db}?sslmode=verify-full&sslrootcert={ca}")
elif info["e"] in ("mysql", "mariadb"):
    print(f"mysql+pymysql://{user}:{password}@{host}:{port}/{db}?charset=utf8mb4&ssl_ca={ca}&ssl_check_hostname=true")
else:
    raise SystemExit(f"unsupported engine {info['e']}")
PY
)

install -d -o 10001 -g 10001 -m 0500 "$ROOT/$TENANT"
FILE="$ROOT/$TENANT/$CONNECTOR.$ROLE"
umask 077
printf '%s\n' "$URL" > "$FILE"
chown 10001:10001 "$FILE"
chmod 0400 "$FILE"
echo "registered $DB_ID ($(jq -r .e <<<"$INFO")) as $ROLE of connector $CONNECTOR"
