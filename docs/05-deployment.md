# 05 — Deployment Guide

## Prerequisites

| Software | Version | Purpose |
|----------|---------|---------|
| Docker | 24+ | Container runtime |
| Docker Compose | v2.20+ | Multi-container orchestration |
| RAM | 16 GB+ (local) / 8 GB+ (cloud) | All services |
| Disk | 50 GB+ | Images + data + model cache |
| DeepSeek API key | — | LLM provider (LiteLLM → DeepSeek) |
| ZhipuAI API key | — | Embedding provider (zhipu-embedding-2) |
| Domain (cloud only) | — | DNS pointing to cloud host IP |

---

## Local Development

Local dev uses **only** `docker-compose.yml` — no overlay, no TLS, no domain.
Traefik serves `localhost` routes on ports 6013/6015.

### Step 1: Clone and configure

```bash
cd ragpipeline

cp infrastructure/.env.example infrastructure/.env
# Edit infrastructure/.env → fill in DEEPSEEK_API_KEY + ZHIPU_API_KEY
# DOMAIN and LETSENCRYPT_EMAIL are NOT needed for local dev
```

### Step 2: Start all services

```bash
docker compose -f infrastructure/docker-compose.yml up -d
```

### Step 3: Verify

```bash
# Wait for services (2-3 min first time)
docker compose -f infrastructure/docker-compose.yml ps

# Health check
bash scripts/health-check.sh
```

### Local URLs

| Service | URL | Notes |
|---------|-----|-------|
| Portal (Home) | `http://localhost:6013` | Through Traefik web entrypoint |
| Portal (Admin) | `http://localhost:6013/admin.html` | Pipeline editor, data sources |
| Chat UI | `http://localhost:6013/chat/` | Keycloak SSO |
| Traefik Dashboard | `http://localhost:6015` | Router/service inspector |
| Redpanda Console | `http://localhost:6008` | Kafka topics browser |
| MinIO Console | `http://localhost:6005` | Object storage browser |
| Keycloak Admin | `http://localhost:6010` | Realm/client/user management |
| Grafana | `http://localhost:6020` | Metrics dashboards |
| Jaeger | `http://localhost:6021` | Trace viewer |
| Adminer (PostgreSQL) | `http://localhost:6024` | DB browser |

### Exposed Ports (localhost only)

| Host Port | Container | Purpose |
|-----------|-----------|---------|
| 6000 | postgres:5432 | PostgreSQL |
| 6002/6003 | qdrant | Vector DB HTTP/gRPC |
| 6004/6005 | minio | S3 API / Console |
| 6006 | redpanda:19092 | Kafka external |
| 6008 | redpanda:18082 | Pandaproxy |
| 6009 | redpanda-console:8080 | Kafka UI |
| 6010 | keycloak:8080 | Keycloak (direct, no Traefik) |
| **6013** | **traefik:80** | **Gateway — all frontends** |
| **6015** | **traefik:8080** | **Traefik dashboard** |
| 6016 | litellm:4000 | LLM gateway |
| 6019 | prometheus:9090 | Metrics |
| 6020 | grafana:3000 | Dashboards |
| 6021 | jaeger:16686 | Traces |
| 6024 | adminer:8080 | DB browser |
| 6030 | outline:3003 | Wiki (direct) |
| 6032 | nextcloud:80 | File sync (direct) |

### Traefik Routing (Local)

```
http://localhost:6013
  │
  ▼
Traefik web entrypoint (:80)
  │  No TLS. No HTTP→HTTPS redirect for localhost.
  │
  ├── Host(`localhost`)                                  → portal:80
  ├── Host(`localhost`) && PathPrefix(`/realms`|`/js`|…) → keycloak:8080 (prio 100)
  │
  └── All junshituan.com routers ALSO loaded,
      but they never match (DNS-based Host() rules).
```

Config files:
- `infrastructure/traefik/traefik.yml` — static: entrypoints, directory provider
- `infrastructure/traefik/dynamic/prod.yml` — all junshituan.com routes + TLS
- `infrastructure/traefik/dynamic/local.yml` — localhost routes (no TLS)

---

## Cloud Production Deployment

Cloud prod uses the **prod overlay**: `docker-compose.yml` + `docker-compose.prod.yml`.
The overlay:
- Replaces ports: only `80:80` and `443:443` exposed (no 6013/6015/etc.)
- Mounts Let's Encrypt certificates
- Adds `host.docker.internal:host-gateway` for host-level services
- Sets production Keycloak hostnames

### Prerequisites

1. **Domain DNS**: point all subdomains to cloud host IP:
   ```
   junshituan.com        → <cloud-host-ip>
   www.junshituan.com    → <cloud-host-ip>
   portal.junshituan.com → <cloud-host-ip>
   copilot.junshituan.com→ <cloud-host-ip>
   outline.junshituan.com→ <cloud-host-ip>
   nextcloud.junshituan.com → <cloud-host-ip>
   gitea.junshituan.com  → <cloud-host-ip>
   adminer.junshituan.com→ <cloud-host-ip>
   grafana.junshituan.com→ <cloud-host-ip>
   pgweb.junshituan.com  → <cloud-host-ip>
   attu.junshituan.com   → <cloud-host-ip>
   ```

2. **Let's Encrypt certificates** already present at `/etc/letsencrypt/live/junshituan.com/`:
   - `fullchain.crt`
   - `private.pem`

3. **Firewall**: ports 80 and 443 open (security group / iptables).

4. **Stop existing nginx** (if any):
   ```bash
   systemctl stop nginx
   systemctl disable nginx
   ```
   Traefik replaces nginx — no certbot cron, no nginx config to maintain.

### Step 1: Clone and configure

```bash
cd /opt/ragpipeline

cp infrastructure/.env.example infrastructure/.env
```

Edit `infrastructure/.env`:

```bash
# ── Required API keys ──
DEEPSEEK_API_KEY=sk-your-deepseek-key
ZHIPU_API_KEY=your-zhipu-api-key

# ── Cloud domain ──
DOMAIN=junshituan.com
LETSENCRYPT_EMAIL=admin@junshituan.com

# ── Secrets — CHANGE from defaults for production ──
# Generate: openssl rand -hex 32
POSTGRES_PASSWORD=<random-32-char>
MINIO_ROOT_PASSWORD=<random-32-char>
KEYCLOAK_ADMIN_PASSWORD=<random-32-char>
```

### Step 2: Copy data (optional)

```bash
# From local machine to cloud host
rsync -avz ./data/ user@cloud-host:/opt/ragpipeline/data/
```

`./data/` contains PostgreSQL, Qdrant, MinIO, Redis, Keycloak H2. Copy for full migration of users, docs, vectors, and configs. Skip for fresh install.

### Step 3: Deploy

```bash
# Start with prod overlay
docker compose -f infrastructure/docker-compose.yml -f infrastructure/docker-compose.prod.yml up -d

# Verify
curl https://portal.junshituan.com/health
```

### Step 4: Keycloak Realm Update

After first deploy, Keycloak OAuth redirect URIs must include production URLs.
Update in Keycloak Admin at `https://portal.junshituan.com/admin/acmecorp/console`:

For each client (`portal`, `rag-api`, `rag-ui`):
- **Valid Redirect URIs**: add `https://portal.junshituan.com/*`, `https://copilot.junshituan.com/*`
- **Web Origins**: add `https://portal.junshituan.com`, `https://copilot.junshituan.com`

### Production URLs

| Service | URL | Backend |
|---------|-----|---------|
| **Existing** | | |
| Frontend | `https://www.junshituan.com` | host:3000 |
| API | `https://www.junshituan.com/api/` | host:8000 |
| PGWeb | `https://pgweb.junshituan.com` | host:8865 |
| Attu | `https://attu.junshituan.com` | host:8001 |
| **RAG** | | |
| Portal | `https://portal.junshituan.com` | Docker `portal:80` |
| Copilot Chat | `https://copilot.junshituan.com` | Docker `chat-ui:80` |
| RAG Admin | `https://portal.junshituan.com/admin.html` | Docker |
| Qdrant Explorer | `https://portal.junshituan.com/qdrant-explorer.html` | Docker |
| Outline Wiki | `https://outline.junshituan.com` | Docker `outline:3003` |
| Nextcloud | `https://nextcloud.junshituan.com` | Docker `nextcloud:80` |
| Gitea | `https://gitea.junshituan.com` | Docker `gitea:3004` |
| Adminer | `https://adminer.junshituan.com` | Docker `adminer:8080` |
| Keycloak | `https://portal.junshituan.com/realms/…` | Docker `keycloak:8080` |
| Grafana | `https://grafana.junshituan.com` | Docker `grafana:3000` |

All HTTPS via existing Let's Encrypt certs. Traefik serves them from static files — no ACME client, no auto-renew. Certificate renewal is handled externally (certbot cron), then Traefik picks up new certs on restart.

### Traefik Routing (Production)

```
Internet (:80/:443)
  │
  ▼
Traefik
  │  web entrypoint (:80)  → HTTP→HTTPS redirect (via force-https middleware)
  │  websecure entrypoint (:443) → TLS with junshituan.com certs
  │
  ├── portal.junshituan.com                 → portal:80
  ├── copilot.junshituan.com                → chat-ui:80
  ├── outline.junshituan.com                → outline:3003
  ├── nextcloud.junshituan.com              → nextcloud:80
  ├── gitea.junshituan.com                  → gitea:3004
  ├── adminer.junshituan.com                → adminer:8080
  ├── grafana.junshituan.com                → grafana:3000
  ├── www.junshituan.com (!/api/)           → host.docker.internal:3000
  ├── www.junshituan.com (/api/)            → host.docker.internal:8000
  ├── pgweb.junshituan.com                  → host.docker.internal:8865
  ├── attu.junshituan.com                   → host.docker.internal:8001
  │
  ├── portal.junshituan.com (/realms|/js|…) → keycloak:8080 (prio 100)
  ├── copilot.junshituan.com (/realms|/js|…)→ keycloak:8080 (prio 100)
  │
  ├── /api/v1/ingest|sources|documents|webhooks → ingestion-api:8100
  ├── /api/v1/query                            → query-api:8200
  ├── /api/v1/chat                             → query-api:8200
  └── /api/v1/models|prompts|pipelines|…       → management-api:8300
```

**Key difference from local**: `dynamic/local.yml` routes (`Host("localhost")`) are also loaded but never match external traffic — no external request sends `Host: localhost`.

---

## Traefik Config Structure

```
infrastructure/traefik/
├── traefik.yml              # Static config: entryPoints + directory provider
├── dynamic/
│   ├── prod.yml             # Production routes (junshituan.com + TLS)
│   └── local.yml            # Local dev routes (localhost, no TLS)
└── certs/                   # Local self-signed certs (not used in routing)
```

Both files are loaded on BOTH environments via the directory provider. Separation is by `Host()` rule — not by environment-specific file mounts. This keeps config simple and avoids divergence.

| File | Local Dev | Cloud Prod |
|------|-----------|------------|
| `prod.yml` | Loaded. DNS routes don't match `localhost`. | Active. All junshituan.com traffic. |
| `local.yml` | Active. `Host("localhost")` matches. | Loaded. Never matches external traffic. |

### HTTP→HTTPS redirect behavior

| Request | Local Dev | Cloud Prod |
|---------|-----------|------------|
| `http://localhost:6013` | Served as HTTP. No redirect. | N/A (port not exposed) |
| `http://portal.junshituan.com` | N/A (DNS doesn't resolve locally) | 301 → `https://portal.junshituan.com` |

The redirect uses the `force-https` middleware on router `http-to-https` with rule `!Host("localhost")` — all non-localhost HTTP requests get redirected, localhost stays plain HTTP.

---

## Data Source Configuration

### Local Dev

```json
// Outline
{
  "source_type": "outline",
  "config": {
    "api_base_url": "http://outline:3003",
    "public_url": "http://localhost:6030",
    "api_token": "<outline-api-key>",
    "collections": {"Engineering": "engineering", "Legal": "legal"}
  }
}

// Nextcloud
{
  "source_type": "nextcloud",
  "config": {
    "base_url": "http://nextcloud:80",
    "username": "admin",
    "password": "changeme123",
    "folders": {"Engineering": "engineering", "Legal": "legal"}
  }
}
```

### Cloud Prod

```json
// Outline
{
  "source_type": "outline",
  "config": {
    "api_base_url": "https://outline.junshituan.com",
    "public_url": "https://outline.junshituan.com",
    "api_token": "<outline-api-key>",
    "collections": {"Engineering": "engineering", "Legal": "legal"}
  }
}

// Nextcloud
{
  "source_type": "nextcloud",
  "config": {
    "base_url": "https://nextcloud.junshituan.com",
    "username": "admin",
    "password": "changeme123",
    "folders": {"Engineering": "engineering", "Legal": "legal"}
  }
}
```

---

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

---

## Memory Tuning

For small VMs (< 4 GB RAM), set in `infrastructure/.env`:

```bash
REDPANDA_MEMORY=128M
QDRANT_MEMORY=128M
```

Also add swap:

```bash
fallocate -l 2G /swapfile && mkswap /swapfile && swapon /swapfile
```

---

## Troubleshooting

### Local Dev

**`http://localhost:6013` redirects to `https://localhost`**:
Check that `traefik/dynamic/local.yml` exists and is mounted. Verify `traefik.yml` uses directory provider (`directory: /etc/traefik/dynamic`), not single-file (`filename:`).

**Portal page loads but APIs fail**:
Check that all backend services are up: `docker compose -f infrastructure/docker-compose.yml ps`.

**Keycloak SSO redirects to wrong URL**:
Keycloak client redirect URIs in `realm-export.json` are `http://localhost:6013/*`. If you changed ports or hostnames, update and re-import the realm.

### Cloud Prod

**Let's Encrypt rate limit**:
Use staging first: change `certFile`/`keyFile` to staging cert paths, or set `caServer` in Traefik ACME config (if using ACME instead of static certs).

**DNS not propagated**:
Verify with `dig portal.junshituan.com` or `nslookup`.

**Portal links broken**:
Check `services/portal/*.html` for hardcoded `localhost` references. Portal pages auto-detect environment via `window.location.hostname` — verify on cloud host it resolves to the domain, not localhost.

**Certificate renewal**:
Traefik loads certs at startup only. After certbot renews, restart Traefik:
```bash
docker restart rag-traefik
```
Or add a renewal hook at `/etc/letsencrypt/renewal-hooks/deploy/restart-traefik.sh`:
```bash
#!/bin/bash
docker restart rag-traefik
```

**Small VM OOM**:
Reduce `REDPANDA_MEMORY=128M` and `QDRANT_MEMORY=128M` in `.env`. Add swap (see Memory Tuning above).

**Data migration**:
`./data/` contains PostgreSQL, Qdrant, MinIO, Redis, Keycloak H2. Copy the entire directory for a complete migration.

---

## Reset

### Local Dev

```bash
docker compose -f infrastructure/docker-compose.yml down -v
rm -rf infrastructure/data/
```

### Cloud Prod

```bash
docker compose -f infrastructure/docker-compose.yml -f infrastructure/docker-compose.prod.yml down -v
rm -rf ./data/
# Let's Encrypt certs are at /etc/letsencrypt — do NOT delete unless re-issuing
```
