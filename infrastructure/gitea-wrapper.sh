#!/bin/sh
# Gitea wrapper: start gitea via s6, then provision admin user + Keycloak OIDC
# auth source once the HTTP API is up. Idempotent — safe on every boot.
set -e

/usr/bin/s6-svscan /etc/s6 &
S6_PID=$!

echo "[gitea-init] Waiting for Gitea to start..."
until curl -sf http://localhost:3004/api/healthz > /dev/null 2>&1; do
  sleep 2
done
echo "[gitea-init] Gitea is up"

echo "[gitea-init] Creating admin user (if missing)..."
su git -c "gitea admin user create --username admin --password changeme123 --email admin@acmecorp.com --admin --must-change-password=false" || true

echo "[gitea-init] Adding Keycloak OIDC auth source (if missing)..."
su git -c "gitea admin auth add-oauth \
  --name keycloak \
  --provider openidConnect \
  --key gitea \
  --secret gitea-client-secret \
  --auto-discover-url http://host.docker.internal:6010/realms/acmecorp/.well-known/openid-configuration \
  --scopes openid --scopes profile --scopes email" || true

echo "[gitea-init] Setup complete"
wait $S6_PID
