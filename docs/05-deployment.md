# 05 — Deployment Guide

## Prerequisites

| Software | Version | Purpose |
|----------|---------|---------|
| Docker | 24+ | Container runtime |
| Docker Compose | v2.20+ | Multi-container orchestration |
| RAM | 8 GB+ | All services |
| Disk | 50 GB+ | Images + data + model cache |
| DeepSeek API key | — | LLM provider (litellm → deepseek) |
| Domain | demo.com | DNS pointing to cloud host IP |

## Quick Start (localhost)

```bash
cd ragpipeline

# 1. Set API key
cp infrastructure/.env.example infrastructure/.env
# Edit infrastructure/.env → DEEPSEEK_API_KEY=sk-...

# 2. Start
docker compose -f infrastructure/docker-compose.yml up -d

# 3. Portal
open http://localhost:6013
```

## Cloud Deployment

### If You Already Have Nginx

**Step 0: Stop nginx**

```bash
systemctl stop nginx
systemctl disable nginx
```

Traefik replaces nginx entirely: SSL via Let's Encrypt (auto), routing via YAML, static files via Docker. No certbot cron needed.

**Existing nginx → Traefik migration:**

| nginx | Traefik |
|-------|---------|
| `server_name www.junshituan.com; location / { proxy_pass :3000; }` | `Host(www...)` → `host.docker.internal:3000` |
| `server_name www.junshituan.com; location /api/ { proxy_pass :8000; }` | `Host(www...) && PathPrefix(/api/)` → `host.docker.internal:8000` |
| `server_name pgweb.junshituan.com; proxy_pass :8865;` | `Host(pgweb...)` → `host.docker.internal:8865` |
| `server_name attu.junshituan.com; proxy_pass :8001;` | `Host(attu...)` → `host.docker.internal:8001` |
| `ssl_certificate .../letsencrypt/live/...` + certbot cron | Traefik ACME auto |
| `add_header X-Content-Type-Options nosniff;` | Traefik `secure-headers` middleware |

All existing routes are in `infrastructure/traefik/dynamic.yml`. RAG routes added alongside — no conflict.

### DNS Setup

Point all subdomains to cloud host IP (A records or wildcard `*.demo.com`):

```
demo.com            → <cloud-host-ip>
copilot.demo.com    → <cloud-host-ip>
portal.demo.com     → <cloud-host-ip>
outline.demo.com    → <cloud-host-ip>
nextcloud.demo.com  → <cloud-host-ip>
gitea.demo.com      → <cloud-host-ip>
adminer.demo.com    → <cloud-host-ip>
```

### Architecture

```
Internet
  │
  ▼
Traefik (:80/:443) ── Let's Encrypt auto-SSL
  │
  ├── copilot.demo.com     → chat-ui:80          (Copilot RAG chat)
  ├── portal.demo.com      → portal:80           (Landing + Admin + Qdrant Explorer)
  ├── outline.demo.com     → outline:3003        (Wiki)
  ├── nextcloud.demo.com   → nextcloud:80        (File sync)
  ├── gitea.demo.com       → gitea:3000          (Code hosting)
  ├── adminer.demo.com     → adminer:8080        (DB browser)
  │
  └── portal.demo.com/api/v1/*  → backend APIs
        ├── /api/v1/ingest|sources|documents  → ingestion-api:8100
        ├── /api/v1/query|chat                → query-api:8200
        ├── /api/v1/models|pipelines|...      → management-api:8300
        └── /api/v1/webhooks                  → ingestion-api:8100
```

All APIs route through `portal.demo.com` → same origin as portal pages, no CORS issues.

### Step 1: Prepare Environment

```bash
# Clone on cloud host
cd /opt/ragpipeline

# Copy and edit env file
cp infrastructure/.env.example infrastructure/.env
```

Edit `infrastructure/.env`:

```bash
# Required — fill in your API keys
DEEPSEEK_API_KEY=sk-your-deepseek-key
ZHIPU_API_KEY=your-zhipu-api-key

# Cloud deployment
DOMAIN=demo.com
LETSENCRYPT_EMAIL=admin@demo.com

# Secrets — change from defaults for production
# (generate: openssl rand -hex 32)
POSTGRES_PASSWORD=<random-32-char>
MINIO_ROOT_PASSWORD=<random-32-char>
KEYCLOAK_ADMIN_PASSWORD=<random-32-char>
```

### Step 2: Production Compose File

Create `infrastructure/docker-compose.prod.yml`:

```yaml
# Override for cloud deployment — subdomain routing + Let's Encrypt.
# Use together with docker-compose.yml:
#   docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d

services:
  traefik:
    ports:
      - "80:80"
      - "443:443"
    command:
      - --entrypoints.web.address=:80
      - --entrypoints.web.http.redirections.entrypoint.to=websecure
      - --entrypoints.websecure.address=:443
      - --certificatesresolvers.letsencrypt.acme.email=${LETSENCRYPT_EMAIL:-admin@demo.com}
      - --certificatesresolvers.letsencrypt.acme.storage=/letsencrypt/acme.json
      - --certificatesresolvers.letsencrypt.acme.httpchallenge.entrypoint=web
      - --providers.file.filename=/etc/traefik/dynamic.yml
    volumes:
      - ./letsencrypt:/letsencrypt

  # ── Frontend services exposed via subdomains ──

  chat-ui:
    labels:
      - "traefik.enable=true"
      - "traefik.http.routers.chat-ui.rule=Host(`copilot.${DOMAIN}`)"
      - "traefik.http.routers.chat-ui.entrypoints=websecure"
      - "traefik.http.routers.chat-ui.tls.certresolver=letsencrypt"

  portal:
    labels:
      - "traefik.enable=true"
      - "traefik.http.routers.portal.rule=Host(`portal.${DOMAIN}`) || Host(`admin.${DOMAIN}`)"
      - "traefik.http.routers.portal.entrypoints=websecure"
      - "traefik.http.routers.portal.tls.certresolver=letsencrypt"

  outline:
    labels:
      - "traefik.enable=true"
      - "traefik.http.routers.outline.rule=Host(`outline.${DOMAIN}`)"
      - "traefik.http.routers.outline.entrypoints=websecure"
      - "traefik.http.routers.outline.tls.certresolver=letsencrypt"
    environment:
      URL: https://outline.${DOMAIN}

  nextcloud:
    labels:
      - "traefik.enable=true"
      - "traefik.http.routers.nextcloud.rule=Host(`nextcloud.${DOMAIN}`)"
      - "traefik.http.routers.nextcloud.entrypoints=websecure"
      - "traefik.http.routers.nextcloud.tls.certresolver=letsencrypt"

  gitea:
    labels:
      - "traefik.enable=true"
      - "traefik.http.routers.gitea.rule=Host(`gitea.${DOMAIN}`)"
      - "traefik.http.routers.gitea.entrypoints=websecure"
      - "traefik.http.routers.gitea.tls.certresolver=letsencrypt"

  adminer:
    labels:
      - "traefik.enable=true"
      - "traefik.http.routers.adminer.rule=Host(`adminer.${DOMAIN}`)"
      - "traefik.http.routers.adminer.entrypoints=websecure"
      - "traefik.http.routers.adminer.tls.certresolver=letsencrypt"

  # ── Keycloak behind Traefik (OAuth callback URLs must match) ──
  keycloak:
    labels:
      - "traefik.enable=true"
      - "traefik.http.routers.keycloak.rule=Host(`portal.${DOMAIN}`) && (PathPrefix(`/realms`) || PathPrefix(`/js`) || PathPrefix(`/resources`))"
      - "traefik.http.routers.keycloak.entrypoints=websecure"
      - "traefik.http.routers.keycloak.tls.certresolver=letsencrypt"
    environment:
      KC_HOSTNAME: portal.${DOMAIN}
      KC_HOSTNAME_ADMIN: portal.${DOMAIN}
```

### Step 3: Production Traefik Routes

Create `infrastructure/traefik/dynamic.prod.yml`:

```yaml
# Same as dynamic.yml but with production API routes.
# The portal routes remain unchanged — Traefik path-based routing handles /api/v1/*.
http:
  routers:
    ingestion-api:
      rule: "PathPrefix(`/api/v1/ingest`) || PathPrefix(`/api/v1/sources`) || PathPrefix(`/api/v1/documents`) || PathPrefix(`/api/v1/webhooks`)"
      service: ingestion-api
      entryPoints: ["websecure"]
      tls:
        certResolver: letsencrypt

    query-api:
      rule: "PathPrefix(`/api/v1/query`)"
      service: query-api
      entryPoints: ["websecure"]
      tls:
        certResolver: letsencrypt

    chat-api:
      rule: "PathPrefix(`/api/v1/chat`)"
      service: query-api
      entryPoints: ["websecure"]
      tls:
        certResolver: letsencrypt

    management-api:
      rule: "PathPrefix(`/api/v1/models`) || PathPrefix(`/api/v1/prompts`) || PathPrefix(`/api/v1/pipelines`) || PathPrefix(`/api/v1/eval`) || PathPrefix(`/api/v1/modules`) || PathPrefix(`/api/v1/pipeline-bindings`) || PathPrefix(`/api/v1/retrieval-targets`)"
      service: management-api
      entryPoints: ["websecure"]
      tls:
        certResolver: letsencrypt

  services:
    ingestion-api:
      loadBalancer:
        servers:
          - url: http://ingestion-api:8100
    query-api:
      loadBalancer:
        servers:
          - url: http://query-api:8200
    management-api:
      loadBalancer:
        servers:
          - url: http://management-api:8300
```

### Step 4: Portal Configuration

Portal pages (`index.html`, `admin.html`, `qdrant-explorer.html`) reference links to data sources and APIs. For production, update these URLs in `services/portal/`:

| Localhost | Production |
|-----------|------------|
| `http://localhost:6030` | `https://outline.demo.com` |
| `http://localhost:6031` | `https://gitea.demo.com` |
| `http://localhost:6032` | `https://nextcloud.demo.com` |
| `http://localhost:6024` | `https://adminer.demo.com` |
| `http://localhost:6003` (Qdrant) | `https://portal.demo.com/qdrant-explorer.html` (API proxy) |

The Qdrant Explorer page calls Qdrant directly — for production, add a Traefik route:
```yaml
qdrant-api:
  rule: "Host(`portal.${DOMAIN}`) && PathPrefix(`/qdrant-api`)"
  service: qdrant
  middlewares: ["qdrant-strip"]
qdrant-strip:
  stripPrefix:
    prefixes: ["/qdrant-api"]
```
Then update `qdrant-explorer.html` default Qdrant URL to `/qdrant-api`.

### Step 5: Keycloak Realm Update

Keycloak OAuth redirect URIs must match production URLs. After first start, update in Keycloak Admin (`https://portal.demo.com/admin/acmecorp/console`):

For each client (`portal`, `rag-api`, `rag-ui`):
- **Valid Redirect URIs**: `https://portal.demo.com/*`, `https://copilot.demo.com/*`
- **Web Origins**: `https://portal.demo.com`, `https://copilot.demo.com`

Or export realm with `KEYCLOAK_FRONTEND_URL=https://portal.demo.com` and re-import.

### Step 6: Data Source Configuration

After deployment, register data sources with production URLs:

**Nextcloud**:
```json
{
  "name": "Nextcloud",
  "source_type": "nextcloud",
  "config": {
    "base_url": "https://nextcloud.demo.com",
    "username": "admin",
    "password": "changeme123",
    "folders": {"Engineering": "engineering", "Legal": "legal"}
  }
}
```

**Outline Wiki**:
```json
{
  "name": "Outline Wiki",
  "source_type": "outline",
  "config": {
    "api_base_url": "https://outline.demo.com",
    "public_url": "https://outline.demo.com",
    "api_token": "<outline-api-key>",
    "collections": {"Engineering": "engineering", "Legal": "legal"}
  }
}
```

### Step 7: Deploy

```bash
# Copy data from local
rsync -avz ./data/ user@cloud-host:/opt/ragpipeline/data/

# Start with production overlay
docker compose \
  -f infrastructure/docker-compose.yml \
  -f infrastructure/docker-compose.prod.yml \
  up -d

# Verify
curl https://portal.demo.com/health
curl https://copilot.demo.com/
```

### Service URLs (Production — junshituan.com)

| Service | URL | Backend |
|---------|-----|---------|
| **Existing** | | |
| Frontend | `https://www.junshituan.com` | host:3000 |
| API | `https://www.junshituan.com/api/` | host:8000 |
| PGWeb | `https://pgweb.junshituan.com` | host:8865 |
| Attu | `https://attu.junshituan.com` | host:8001 |
| **RAG (new)** | | |
| Portal | `https://portal.junshituan.com` | Docker |
| Copilot | `https://copilot.junshituan.com` | Docker |
| RAG Admin | `https://portal.junshituan.com/admin.html` | Docker |
| Qdrant Explorer | `https://portal.junshituan.com/qdrant-explorer.html` | Docker |
| Outline Wiki | `https://outline.junshituan.com` | Docker |
| Nextcloud | `https://nextcloud.junshituan.com` | Docker |
| Gitea | `https://gitea.junshituan.com` | Docker |
| Adminer | `https://adminer.junshituan.com` | Docker |
| Keycloak | `https://portal.junshituan.com/realms/...` | Docker |

All HTTPS via Let's Encrypt. Traefik auto-renews certs.

### Troubleshooting

**Let's Encrypt rate limit**: Use staging first:
```yaml
--certificatesresolvers.letsencrypt.acme.caserver=https://acme-staging-v02.api.letsencrypt.org/directory
```

**DNS not propagated**: Verify with `dig outline.demo.com` or `nslookup`.

**Portal links broken**: Check `services/portal/*.html` for remaining `localhost` references. The portal is volume-mounted to nginx — edits take effect immediately without rebuild.

**Ports**: Cloud host needs ports 80 and 443 open (firewall/security group).

**Data copy**: `./data/` contains PostgreSQL, Qdrant, MinIO, Redis, Keycloak H2. Copy the entire directory for a complete migration of users, docs, vectors, and configurations.
```

## Pre-Seeded Users

All passwords: `changeme123`

| User | Department | Role |
|------|-----------|------|
| alice.chen | Engineering | rag-admin |
| bob.martinez | Engineering | editor |
| diana.chen | Legal | editor |
| frank.okonkwo | Legal | rag-admin |
| admin | Platform Engineering | rag-admin |
| auditor.smith | External Audit | viewer |

## Reset

```bash
docker compose -f infrastructure/docker-compose.yml -f infrastructure/docker-compose.prod.yml down -v
rm -rf ./data/ ./letsencrypt/
```
