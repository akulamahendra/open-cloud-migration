#!/bin/bash
# First-boot script for the OCM test server (Amazon Linux 2023). setup-test-env.ps1
# substitutes __REPO__ and __REF__. Progress: /var/log/ocm-setup.log; done when
# /opt/ocm/.ready exists.
set -euxo pipefail
exec > >(tee -a /var/log/ocm-setup.log) 2>&1

REPO="__REPO__"
REF="__REF__"

dnf install -y docker git jq postgresql16 mariadb105 python3
systemctl enable --now docker

# Compose v2 and buildx (compose builds use additional_contexts, which needs buildx).
PLUGINS=/usr/local/lib/docker/cli-plugins
mkdir -p "$PLUGINS"
curl -fsSL -o "$PLUGINS/docker-compose" \
  https://github.com/docker/compose/releases/download/v2.29.7/docker-compose-linux-x86_64
curl -fsSL -o "$PLUGINS/docker-buildx" \
  https://github.com/docker/buildx/releases/download/v0.17.1/buildx-v0.17.1.linux-amd64
chmod 0755 "$PLUGINS/docker-compose" "$PLUGINS/docker-buildx"

git clone --depth 1 --branch "$REF" "$REPO" /opt/ocm

# Database endpoint files: readable only by the container user (uid 10001), read-only
# bind mount into the worker (deploy/compose/databases.yaml).
install -d -o 10001 -g 10001 -m 0500 /opt/ocm-db-endpoints
curl -fsSL -o /opt/ocm-db-endpoints/rds-ca.pem \
  https://truststore.pki.rds.amazonaws.com/global/global-bundle.pem
chown 10001:10001 /opt/ocm-db-endpoints/rds-ca.pem
chmod 0444 /opt/ocm-db-endpoints/rds-ca.pem
install -m 0755 /opt/ocm/deploy/aws/ocm-db-endpoint.sh /usr/local/bin/ocm-db-endpoint
install -m 0755 /opt/ocm/deploy/aws/ocm-db-psql.sh /usr/local/bin/ocm-db-sql

cat > /etc/profile.d/ocm.sh <<'EOF'
export OCM_DB_ENDPOINTS_HOST=/opt/ocm-db-endpoints
alias ocm-compose='docker compose --project-directory /opt/ocm/deploy/compose -f /opt/ocm/deploy/compose/compose.yaml -f /opt/ocm/deploy/compose/databases.yaml'
EOF

cd /opt/ocm/deploy/compose
export OCM_DB_ENDPOINTS_HOST=/opt/ocm-db-endpoints
docker compose -f compose.yaml -f databases.yaml up -d --build --wait --wait-timeout 900
touch /opt/ocm/.ready
