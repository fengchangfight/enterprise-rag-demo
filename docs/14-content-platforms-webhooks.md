# 14 — Content Platforms & Webhook-Driven Ingestion

## Problem

Current design: connectors poll MinIO/PostgreSQL on a cron schedule. This
doesn't reflect how real enterprises work. Real platforms emit events:

```
Bob edits Confluence page → Confluence fires webhook → 30 seconds later,
the updated page is searchable in RAG. No polling. No cron.
```

We need:
1. **Real platforms** running in Docker — with UIs, users, and webhooks
2. **Event-driven ingestion** — platforms push changes, system reacts immediately
3. **Both paths**: PUSH (webhook → immediate) + PULL (cron → catch-up)

## Platform Selection

Open-source stand-ins for common enterprise platforms, 8GB-viable:

| Enterprise | POC Stand-in | Docker | RAM | Webhook support |
|-----------|-------------|--------|-----|-----------------|
| Confluence | **Outline Wiki** | `outlinewiki/outline` | ~250MB | ✅ page.created/updated/deleted/published |
| SharePoint | **Outline Wiki** (same) | — | — | Collections = document libraries |
| GitHub/GitLab | **Gitea** | `gitea/gitea` | ~100MB | ✅ push, issues, releases, wiki |
| ServiceNow/Zendesk | Gitea Issues | — | — | issue.opened/closed/reopened |
| Slack announcements | Platform webhooks themselves | — | — | Every platform sends JSON |

Total platform overhead: ~350MB. Fits in 8GB alongside existing 22 services
(when using 8GB profile).

---

## Platform 1: Outline Wiki (Confluence Proxy)

### What it is
Modern Markdown wiki with collections, nesting, real-time collaboration, and
a clean UI. Looks and feels like Confluence to end users.

### Docker Setup

```yaml
# Added to docker-compose.8gb.yml
outline:
  image: outlinewiki/outline:0.77
  container_name: rag-outline
  environment:
    DATABASE_URL: postgres://ragadmin:changeme_rag_2024@postgres:5432/outline
    REDIS_URL: redis://redis:6379/1
    URL: http://localhost:3003
    SECRET_KEY: changeme_outline_secret_replace_in_prod
    UTILS_SECRET: changeme_outline_utils_replace_in_prod
    PORT: 3003
    FILE_STORAGE: local
    FILE_STORAGE_LOCAL_ROOT_DIR: /var/lib/outline/data
    WEBHOOKS_ENABLED: "true"
    RATE_LIMITER_ENABLED: "false"  # POC only
  ports:
    - "3003:3003"
  volumes:
    - outline_data:/var/lib/outline/data
  deploy:
    resources:
      limits:
        memory: 350M

redis:
  image: redis:7-alpine
  container_name: rag-redis
  ports:
    - "6379:6379"
  deploy:
    resources:
      limits:
        memory: 50M
```

### Pre-Seeded Content

```
Collection: "Engineering"
├── "Onboarding Guide"
│   ├── "Day 1: Environment Setup"
│   ├── "Day 2: Codebase Tour"
│   └── "Day 3: First Deploy"
├── "Runbooks"
│   ├── "Redis Failover Procedure"
│   ├── "Database Restore from Backup"
│   └── "SSL Certificate Renewal"
├── "Incident Postmortems"
│   ├── "2026-03-15 Redis Outage"
│   ├── "2026-05-02 API Gateway Latency"
│   └── "2026-06-20 DNS Misconfiguration"
├── "Policies"
│   ├── "Data Retention Policy v3"
│   ├── "GDPR Compliance Framework"
│   ├── "PTO Policy FY2026"
│   └── "Remote Work Guidelines"
└── "Architecture"
    ├── "System Architecture Overview"
    ├── "Network Topology"
    └── "Service Dependency Map"

Collection: "HR"
├── "Benefits"
├── "Compensation Bands"
└── "Performance Review Process"
```

### Webhook Configuration

Outline webhook registered during seed setup. Points to our webhook gateway:

```
Webhook URL:     http://webhook-gateway:8505/api/v1/webhooks/outline
Events:          page.created, page.updated, page.deleted, page.published
Secret:          outline-webhook-secret-change-me
Format:          JSON
```

### Webhook Payload → Document Event

```json
// Outline sends this when "Data Retention Policy v3" is edited:
{
  "event": "page.updated",
  "page": {
    "id": "abc123",
    "title": "Data Retention Policy v3",
    "text": "# Data Retention Policy\n\n## 1. Purpose\n...",
    "collection": "Engineering",
    "updatedAt": "2026-07-25T14:30:00Z",
    "updatedBy": {
      "name": "Carol Wang",
      "email": "carol@engineering.company.com"
    }
  }
}

// Webhook Gateway normalizes to:
{
  "event_id": "uuid",
  "event_type": "document_updated",
  "tenant_id": "engineering-uuid",
  "source_type": "outline",
  "source_ref": "outline://page/abc123",
  "timestamp": "2026-07-25T14:30:01Z",
  "payload": {
    "action": "update",
    "doc_id": "doc-outline-abc123",
    "content_raw_base64": "(base64 of markdown)",
    "content_type": "text/markdown",
    "title": "Data Retention Policy v3",
    "metadata": {
      "collection": "Engineering",
      "updated_by": "Carol Wang",
      "webhook_event": "page.updated"
    }
  }
}
// → Published to Redpanda raw.documents
// → Normalizer detects content hash change → new version created
// → 15 seconds later: updated policy is searchable
```

---

## Platform 2: Gitea (GitHub/GitLab Proxy)

### What it is
Self-hosted Git service with repos, issues, pull requests, wiki, releases.
Single Go binary. Looks like GitHub to developers.

### Docker Setup

```yaml
# Added to docker-compose.8gb.yml
gitea:
  image: gitea/gitea:1.22
  container_name: rag-gitea
  environment:
    USER_UID: 1000
    USER_GID: 1000
    GITEA__database__DB_TYPE: postgres
    GITEA__database__HOST: postgres:5432
    GITEA__database__NAME: gitea
    GITEA__database__USER: ragadmin
    GITEA__database__PASSWD: changeme_rag_2024
    GITEA__server__DOMAIN: localhost
    GITEA__server__HTTP_PORT: 3004
    GITEA__server__ROOT_URL: http://localhost:3004
    GITEA__webhook__ALLOWED_HOST_LIST: webhook-gateway,localhost
    GITEA__security__INSTALL_LOCK: "true"
  ports:
    - "3004:3004"
    - "2222:22"
  volumes:
    - gitea_data:/data
  deploy:
    resources:
      limits:
        memory: 200M
```

### Pre-Seeded Content

```
Repository: "engineering/runbooks"
├── redis-failover.md
├── db-restore.md
├── ssl-renewal.md
└── incident-response.md

Repository: "engineering/postmortems"
├── 2026-03-15-redis-outage.md
├── 2026-05-02-api-latency.md
└── 2026-06-20-dns-issue.md

Issues (used as ticket tracker):
├── #1 "Redis cluster needs 7.2 upgrade" (open)
├── #2 "SSL cert for api.acme.com expires Aug 2026" (open)
├── #3 "Database connection pool exhaustion in staging" (closed)
└── #4 "GDPR data deletion workflow needs automation" (open)

Wiki (per-repo):
├── Deployment Guide
├── On-Call Rotation Schedule
└── Escalation Paths
```

### Webhook Events

```
Repository push    → any file changed → re-index changed files
Issue opened       → new ticket created → ingest
Issue closed       → resolution recorded → re-index (adds resolution text)
Wiki page updated  → documentation updated → re-index
Release published  → changelog → ingest
```

---

## Platform 3 (Lightweight): Gitea Issues as Helpdesk

Gitea Issues ≈ Jira/ServiceNow. Same platform, different use case:

```
Label: "ticket" → support ticket
Label: "incident" → production incident
Label: "task" → engineering work item
```

The postgres_connector can pull from Gitea's PostgreSQL directly:
```sql
SELECT id, title, body, state, labels, created_at, updated_at
FROM issue
WHERE repo_id = (SELECT id FROM repository WHERE name = 'support')
```

Or: Gitea fires webhook on issue events → webhook gateway → ingest.

This means Gitea serves double duty: code platform + ticket system.
Saves RAM (one platform instead of two).

---

## New Component: Webhook Gateway

### Purpose
Single ingestion endpoint for ALL platform webhooks. Validates signatures,
normalizes payloads to unified event format, publishes to Redpanda.

### Why a Separate Gateway
- Platforms expect a single webhook URL, not per-service
- Signature validation in one place (security)
- Payload normalization — Outline JSON ≠ Gitea JSON ≠ future platforms
- Rate limiting on webhook ingestion (don't flood Redpanda with 1000 events/sec)
- Retry + DLQ for failed webhook deliveries

### Design

```yaml
webhook-gateway:
  build: ../services/webhook-gateway
  container_name: rag-webhook-gateway
  environment:
    REDPANDA_BROKERS: redpanda:9092
    OUTLINE_WEBHOOK_SECRET: outline-webhook-secret-change-me
    GITEA_WEBHOOK_SECRET: gitea-webhook-secret-change-me
  labels:
    - "traefik.http.routers.webhooks.rule=PathPrefix(`/api/v1/webhooks`)"
    - "traefik.http.services.webhooks.loadbalancer.server.port=8505"
  deploy:
    resources:
      limits:
        memory: 64M
```

### Endpoints

```
POST /api/v1/webhooks/outline     ← Outline sends here
POST /api/v1/webhooks/gitea       ← Gitea sends here
POST /api/v1/webhooks/generic     ← Any future platform
GET  /health                      ← Health check
GET  /api/v1/webhooks/stats       ← Event counts per platform
```

### Processing Flow

```
Platform webhook arrives
       │
       ▼
1. Signature validation (HMAC-SHA256)
   → Invalid → 401, logged to audit
       │
       ▼
2. Platform-specific normalizer
   Outline normalizer:  page.updated → document_updated event
   Gitea normalizer:    push event → document_updated for each changed file
                        issue.opened → document_created event
       │
       ▼
3. Enrich event with tenant mapping
   Outline collection "Engineering" → tenant_id = eng-uuid
   Gitea repo owner "engineering" → tenant_id = eng-uuid
       │
       ▼
4. Publish to Redpanda raw.documents
   Key: doc_id (same doc from same → same partition → ordered processing)
   Same flow as PULL path from here onward
       │
       ▼
5. Respond 202 to platform
   Platform doesn't wait for full ingest (async)
```

### Go Implementation (Lightweight)

```go
// services/webhook-gateway/main.go
// ~150 lines. Signature validation + normalize + publish.

// POST /api/v1/webhooks/outline
func handleOutlineWebhook(c *gin.Context) {
    // 1. Validate HMAC signature
    signature := c.GetHeader("X-Outline-Signature")
    body, _ := io.ReadAll(c.Request.Body)
    if !validateHMAC(body, signature, outlineSecret) {
        c.JSON(401, gin.H{"error": "invalid signature"})
        return
    }

    // 2. Parse Outline event
    var event OutlineEvent
    json.Unmarshal(body, &event)

    // 3. Determine action
    tenantID := mapCollectionToTenant(event.Page.Collection)
    var action string
    switch event.Event {
    case "page.created", "page.published":
        action = "create"
    case "page.updated":
        action = "update"
    case "page.deleted":
        action = "delete"
    }

    // 4. Publish to Redpanda
    kafka.Publish("raw.documents", UnifiedEvent{
        TenantID:   tenantID,
        SourceType: "outline",
        SourceRef:  fmt.Sprintf("outline://page/%s", event.Page.ID),
        Action:     action,
        Payload:    normalizeOutlinePage(event.Page),
    })

    c.JSON(202, gin.H{"status": "accepted"})
}
```

---

## Push + Pull: Both Paths Compared

```
PATH                    TRIGGER          LATENCY      USE CASE
───────────────────────────────────────────────────────────────
PUSH (webhook)    Platform event      ~5-15 sec     Real-time updates, edits
PULL (cron)       Scheduled poll      ~1 hour       Bulk sync, catch-up, new source onboarding
PULL (manual)     User clicks "Sync"  ~30 sec       Ad-hoc, "I just uploaded 50 docs"
```

Both paths share the SAME downstream pipeline:
```
raw.documents → normalizer → chunked.text → embedding → index
```
Only the first step (how the event enters Redpanda) differs.

### PULL still needed because:
- Initial bulk ingestion (webhooks only send deltas from registration time)
- Recovery (replay all documents if Qdrant corrupted)
- Webhook delivery failure (platform retries N times, then gives up)
- Platforms that don't support webhooks (legacy systems)

---

## Complete Ingestion Architecture

```
┌─────────────────────────────────────────────────────────────────┐
│                     DATA SOURCES                                 │
│                                                                  │
│  ┌──────────────┐  ┌──────────┐  ┌──────────────┐              │
│  │ Outline Wiki │  │  Gitea   │  │   MinIO      │              │
│  │ (Confluence) │  │ (GitHub) │  │ (S3 bucket)  │              │
│  │              │  │          │  │              │              │
│  │ Page updated │  │ PR merged│  │ File uploaded│              │
│  └──────┬───────┘  └────┬─────┘  └──────┬───────┘              │
│         │               │               │                       │
│         │  WEBHOOK      │  WEBHOOK      │  CONNECTOR POLL      │
│         │  (PUSH)       │  (PUSH)       │  (PULL)              │
│         │               │               │                       │
│         ▼               ▼               ▼                       │
│  ┌──────────────────────────────────────────────────────────┐  │
│  │              WEBHOOK GATEWAY (:8505)                     │  │
│  │  Validate → Normalize → Map tenant → Publish             │  │
│  └──────────────────────────┬───────────────────────────────┘  │
│                             │                                   │
│                             ▼                                   │
│  ┌──────────────────────────────────────────────────────────┐  │
│  │              INGESTION API (:8100)                        │  │
│  │  Register sources, trigger manual/cron ingestion          │  │
│  └──────────────────────────┬───────────────────────────────┘  │
│                             │                                   │
│                             ▼                                   │
│                    ┌────────────────┐                          │
│                    │    REDPANDA    │                          │
│                    │ raw.documents  │                          │
│                    └───────┬────────┘                          │
│                            │                                    │
│                  (same pipeline continues)                      │
│                            ▼                                    │
│              normalizer → chunker → embed → index              │
└─────────────────────────────────────────────────────────────────┘
```

---

## Demo Narrative with Real Platforms

```
10:00  Bob opens Outline Wiki (http://localhost:3003)
       Navigates to Engineering → Runbooks
       Edits "Redis Failover Procedure" — adds step for Redis 7.2

10:01  Outline fires webhook: page.updated
       Webhook Gateway receives, validates, normalizes
       Publishes to Redpanda raw.documents

10:01  Normalizer picks up event
       Computes content hash → differs from current version
       Creates doc version 2 of "Redis Failover Procedure"
       PII scan (classification=internal) → clean

10:01  Chunker → 18 chunks for new version
       Embedding worker → batches to embedding service

10:01  Indexer → Qdrant upsert (version_status=pending)
       Atomic swap: old version → superseded, new version → active

10:02  Dave queries: "How do I failover Redis 7.2?"
       → Retrieves NEW version (version 2) ✅
       → Answer includes the new step Bob just added

10:02  Dave: "Wait, what did the old procedure say about Redis 6.x?"
       → Query with version_mode: "as_of", as_of_date: "yesterday"
       → Retrieves OLD version (version 1) ✅
```

The key moment: Bob edits a wiki page, and 60 seconds later the updated content
is searchable. No cron job. No manual trigger. Just a webhook.

---

## 8GB RAM Budget with Platforms

```
Component           RAM (MB)
──────────────────────────────
Ollama (1.5B only)    2,000
Embedding service       512
PostgreSQL              384
Qdrant                  192
Redpanda                256
MinIO                   192
Keycloak                256
OpenFGA                  96
LiteLLM                 192
Presidio × 2            448
Prometheus              192
Grafana                  96
Jaeger                  128
Traefik                  96
Outline Wiki            250  ← NEW
Gitea                   150  ← NEW
Redis                    40  ← NEW
Webhook Gateway          50  ← NEW
Query API               256
Workers × 4             480
Ingestion API            96
Management API           96
──────────────────────────────
TOTAL              ~6,358
Headroom             1,642
──────────────────────────────
TARGET              8,000
```

Tight but fits. 8B model will NOT fit — only 1.5B model in Ollama.
Smart routing and reranker disabled (no RAM for secondary models).

---

## Discussion Questions

1. **Outline vs BookStack vs Wiki.js?** Three OSS wikis with webhooks. Outline is prettiest
   (looks like Notion), Wiki.js is lighter. Outline has better webhook docs.
   Preference?

2. **Gitea Issues as ticket system — convincing enough?** Or should we add a
   dedicated platform like Zammad/Plane for tickets? Cost: +500MB RAM.

3. **Webhook signature validation**: HMAC-SHA256 for Outline, secret token for Gitea.
   For POC, should we enforce signature validation or make it optional? Production
   would enforce, POC could skip for easier debugging.

4. **Webhook replay**: If webhook-gateway is down when a webhook fires, platform
   retries (Outline retries 6 times over 24 hours). Should the gateway also have
   its own DLQ? If a webhook arrives but Redpanda is down?

5. **Platforms in the demo script**: Should we pre-seed the wiki content and make
   the demo about real-time update, or start from empty and show the full bootstrap?
