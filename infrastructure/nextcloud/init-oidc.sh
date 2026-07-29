#!/bin/bash
# Nextcloud post-installation hook: configure Keycloak OIDC (plain HTTP, local lab).
# The official image runs hooks as www-data, so occ can be called directly.
set -e

echo "[oidc] Installing user_oidc app..."
php occ app:install user_oidc || echo "[oidc] user_oidc install failed or already installed"
php occ app:enable user_oidc || true

echo "[oidc] Allowing insecure HTTP for OIDC discovery (local lab only)..."
php occ config:app:set user_oidc allow_insecure_http --value=true
php occ config:system:set allow_local_remote_servers --value=true --type=bool

echo "[oidc] Creating/updating Keycloak OIDC provider..."
php occ user_oidc:provider keycloak \
  --clientid=nextcloud \
  --clientsecret=nextcloud-oidc-secret-change-in-prod \
  --discoveryuri=http://host.docker.internal:6010/realms/acmecorp/.well-known/openid-configuration \
  --mapping-uid=preferred_username \
  --mapping-email=email \
  --mapping-display-name=name \
  --scope="openid profile email" || true

echo "[oidc] Configuring group provisioning (Keycloak groups -> Nextcloud groups)..."
php occ user_oidc:provider nextcloud-keycloak \
  --unique-uid=0 \
  --group-provisioning=1 \
  --mapping-groups=groups \
  --group-whitelist-regex="^(engineering|legal)$" || true

echo "[oidc] Applying user_oidc redirect patch (meta-refresh instead of 302)..."
php /docker-entrypoint-hooks.d/post-installation/patch-redirect.php || true

echo "[oidc] Done"
