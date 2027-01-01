#!/bin/bash
# Open a SQL shell on a test RDS database, or run a file:
#
#   ocm-db-sql <rds-instance-id>              # interactive psql / mysql
#   ocm-db-sql <rds-instance-id> < file.sql   # run a script
#
# The password comes from the RDS-managed secret and is passed through the environment
# (PGPASSWORD / MYSQL_PWD), never on the command line.
set -euo pipefail

DB_ID=${1:?rds instance id}
TOKEN=$(curl -fsS -X PUT http://169.254.169.254/latest/api/token -H 'X-aws-ec2-metadata-token-ttl-seconds: 60')
REGION=$(curl -fsS -H "X-aws-ec2-metadata-token: $TOKEN" http://169.254.169.254/latest/meta-data/placement/region)
INFO=$(aws rds describe-db-instances --region "$REGION" --db-instance-identifier "$DB_ID" \
  --query 'DBInstances[0].{e:Engine,h:Endpoint.Address,p:Endpoint.Port,d:DBName,s:MasterUserSecret.SecretArn}' --output json)
SECRET=$(aws secretsmanager get-secret-value --region "$REGION" \
  --secret-id "$(jq -r .s <<<"$INFO")" --query SecretString --output text)
USER=$(jq -r .username <<<"$SECRET")
HOST=$(jq -r .h <<<"$INFO"); PORT=$(jq -r .p <<<"$INFO"); DB=$(jq -r .d <<<"$INFO")
CA=/opt/ocm-db-endpoints/rds-ca.pem

case "$(jq -r .e <<<"$INFO")" in
  postgres*)
    PGPASSWORD=$(jq -r .password <<<"$SECRET") exec psql \
      "host=$HOST port=$PORT dbname=$DB user=$USER sslmode=verify-full sslrootcert=$CA" ;;
  mysql|mariadb)
    MYSQL_PWD=$(jq -r .password <<<"$SECRET") exec mysql -h "$HOST" -P "$PORT" -u "$USER" \
      --ssl-ca="$CA" --ssl-verify-server-cert "$DB" ;;
  *) echo "unsupported engine" >&2; exit 2 ;;
esac
