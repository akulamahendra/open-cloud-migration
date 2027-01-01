#!/bin/bash
# End-to-end check of a real database migration on the test server (run as root):
#   bash /opt/ocm/deploy/aws/smoke-migration.sh
# Creates the first Administrator if none exists (password saved as the SSM SecureString
# /ocm-test/admin-password), seeds ocm-test-src-pg, creates connectors, registers the RDS
# endpoints, then assesses and runs PostgreSQL->PostgreSQL and PostgreSQL->MySQL jobs and
# compares row counts and totals on both sides.
set -euo pipefail
API=http://127.0.0.1:8000
EMAIL=${OCM_ADMIN_EMAIL:-admin@ocm-test.local}
TOKEN_IMDS=$(curl -fsS -X PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 60')
REGION=$(curl -fsS -H "X-aws-ec2-metadata-token: $TOKEN_IMDS" http://169.254.169.254/latest/meta-data/placement/region)
PARAM=/ocm-test/admin-password

post() { curl -fsS -X POST "$API$1" -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' -d "${2:-{\}}"; }
get() { curl -fsS "$API$1" -H "Authorization: Bearer $TOKEN"; }

if [[ $(curl -fsS $API/api/v1/setup/status | jq -r .needs_admin) == true ]]; then
  PASSWORD=$(openssl rand -base64 24 | tr -d '/+=')
  aws ssm put-parameter --region "$REGION" --name $PARAM --type SecureString --overwrite --value "$PASSWORD" >/dev/null
  curl -fsS -X POST $API/api/v1/setup/admin -H 'Content-Type: application/json' \
    -d "$(jq -n --arg e "$EMAIL" --arg p "$PASSWORD" '{email:$e,password:$p}')" >/dev/null
  echo "created Administrator $EMAIL (password in SSM $PARAM)"
fi
PASSWORD=$(aws ssm get-parameter --region "$REGION" --name $PARAM --with-decryption --query Parameter.Value --output text)
TOKEN=$(curl -fsS -X POST $API/auth/login -H 'Content-Type: application/json' \
  -d "$(jq -n --arg e "$EMAIL" --arg p "$PASSWORD" '{email:$e,password:$p}')" | jq -r .access_token)

echo "== seeding the source database"
ocm-db-sql ocm-test-src-pg < /opt/ocm/deploy/aws/seed-source.sql | tail -n 7
echo "DROP TABLE IF EXISTS order_items, orders, products, customers CASCADE;" | ocm-db-sql ocm-test-dst-pg >/dev/null
echo "DROP TABLE IF EXISTS order_items, orders, products, customers;" | ocm-db-sql ocm-test-dst-mysql

connector() {  # name type -> id (reuses an existing connector)
  local id
  id=$(get "/api/v1/connectors?limit=200" | jq -r --arg n "$1" '.items[] | select(.name==$n) | .id')
  [[ -n $id ]] || id=$(post /api/v1/connectors "$(jq -n --arg n "$1" --arg t "$2" '{name:$n,type:$t}')" | jq -r .id)
  echo "$id"
}
SRC=$(connector source-pg postgresql)
DPG=$(connector dest-pg postgresql)
DMY=$(connector dest-mysql mysql)
ocm-db-endpoint ocm-test-src-pg "$SRC" source
ocm-db-endpoint ocm-test-dst-pg "$DPG" destination
ocm-db-endpoint ocm-test-dst-mysql "$DMY" destination

migrate() {  # dest-connector label
  local body job status report
  body=$(jq -n --arg s "$SRC" --arg d "$1" '{kind:"database",source_conn:$s,dest_conn:$d,
    scope:{tables:["customers","products","orders","order_items"]},options:{accept_type_fallbacks:true}}')
  job=$(post /api/v1/jobs "$body" | jq -r .id)
  post "/api/v1/jobs/$job/assessment" >/dev/null
  for _ in $(seq 60); do
    report=$(get "/api/v1/jobs/$job/assessment" 2>/dev/null || true)
    [[ $(jq -r '.status // empty' <<<"$report" 2>/dev/null) == completed ]] && break
    sleep 3
  done
  echo "== $2 assessment: $(jq -c '{rows:.data.total_items, objects:.data.counts_by_type, findings:(.data.unsupported|length)}' <<<"$report")"
  post "/api/v1/jobs/$job/run" >/dev/null
  local start=$SECONDS
  for _ in $(seq 200); do
    status=$(get "/api/v1/jobs/$job" | jq -r .status)
    [[ $status == completed || $status == failed ]] && break
    sleep 3
  done
  echo "== $2 job $job: $status in $((SECONDS - start))s"
  [[ $status == completed ]]
}

CHECK="SELECT (SELECT count(*) FROM customers), (SELECT count(*) FROM products), (SELECT count(*) FROM orders), (SELECT count(*) FROM order_items), (SELECT sum(total) FROM orders), (SELECT sum(price) FROM products);"
migrate "$DPG" "postgresql->postgresql"
migrate "$DMY" "postgresql->mysql"
echo "== counts and totals (customers, products, orders, order_items, sum(total), sum(price))"
echo "source pg:  $(echo "$CHECK" | ocm-db-sql ocm-test-src-pg | sed -n 3p)"
echo "dest pg:    $(echo "$CHECK" | ocm-db-sql ocm-test-dst-pg | sed -n 3p)"
echo "dest mysql: $(echo "$CHECK" | ocm-db-sql ocm-test-dst-mysql | tail -n 1)"
