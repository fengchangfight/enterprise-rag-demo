# 01 — Architecture Overview

## 1. Purpose

Enterprise RAG pipeline POC. Full ingestion → query flow with production-grade
components. Docker Compose orchestrated. All open-source. Designed for
easy migration to production (Kubernetes, cloud-native).

## 2. Design Principles

| Principle | Implication |
|-----------|-------------|
| **Event-driven** | Services communicate via Redpanda (Kafka API). No direct RPC between workers. |
| **Schema-first** | All messages follow Pydantic/JSON Schema contracts. Validated on produce and consume. |
| **Multi-tenant from day one** | Every document, query, pipeline scoped to `tenant_id`. Partitioned in Qdrant. |
| **Observable by default** | Every service emits OTel traces, Prometheus metrics, structured logs. |
| **Pluggable LLM** | LiteLLM gateway routes to DeepSeek API (cloud). Swap provider in config only. No local GPU needed. |
| **POC-reasonable scale** | 3-node Redpanda, single Qdrant, single PostgreSQL. No clustering. But architecture supports it. |

## 3. Logical Architecture Layers

```
┌──────────────────────────────────────────────────────────────────┐
│ L0: DATA SOURCES (Content Platforms)                              │
│   Outline Wiki · Nextcloud · Gitea (GitHub stand-in)              │
│   MinIO (static file store) · PostgreSQL (structured data)        │
│                                                                    │
│ L1: CLIENT                                                        │
│   Browser · CLI · API Client · CI/CD                              │
└───────────────────────────┬──────────────────────────────────────┘
                            │ HTTPS (TLS terminated at Traefik)
                            ▼
┌──────────────────────────────────────────────────────────────────┐
│ L2: API GATEWAY (Traefik)                                         │
│   Rate limiting · JWT validation · CORS · TLS · Routing           │
└───────┬───────────────────┬───────────────────┬──────────────────┘
        │                   │                   │
        ▼                   ▼                   ▼
┌───────────────┐   ┌──────────────┐   ┌──────────────────┐
│ L3: INGESTION │   │ L4: QUERY    │   │ L5: MANAGEMENT   │
│ API (Go)      │   │ API (Python) │   │ API (Go)         │
│               │   │              │   │                  │
│ - Source      │   │ - Rewrite    │   │ - Model Registry │
│   registration│   │ - Retrieve   │   │ - Prompt Registry│
│ - On-demand   │   │ - Rerank     │   │ - Pipeline Reg.  │
│   ingestion   │   │ - Generate   │   │ - Eval trigger   │
│ - Status      │   │ - ACL filter │   │ - Tenant admin   │
│               │   │ - PII redact │   │                  │
└───────┬───────┘   └──────┬───────┘   └────────┬─────────┘
        │                  │                    │
        ▼                  │                    │
┌──────────────────────────────────────────────────────────────────┐
│ L6: MESSAGE BUS (Redpanda)                                        │
│                                                                   │
│  raw.documents ──→ normalized.documents ──→ chunked.text          │
│       ──→ embeddings.events ──→ indexing.events                   │
│                                                                   │
│  audit.events  ·  pipeline.events  ·  observability.logs          │
└──┬────────┬──────────┬──────────┬─────────────┬──────────────────┘
   │        │          │          │             │
   ▼        ▼          ▼          ▼             ▼
┌──────┐┌──────┐┌─────────┐┌──────────┐┌──────────────┐
│Norm. ││Chunk.││Embed.   ││Indexer   ││Audit         │
│Worker││Worker││Worker   ││Worker    ││Logger        │
│ (Py) ││ (Py) ││ (Py)    ││ (Py)     ││ (Go sidecar) │
└──┬───┘└──┬───┘└────┬────┘└────┬─────┘└──────┬───────┘
   │       │         │          │             │
   ▼       ▼         ▼          ▼             ▼
┌──────────────────────────────────────────────────────────────────┐
│ L7: STORAGE                                                       │
│                                                                   │
│  ┌──────────┐  ┌──────────┐  ┌──────────────────┐                │
│  │ MinIO    │  │ Qdrant   │  │ PostgreSQL 16    │                │
│  │ Raw docs │  │ Vectors  │  │ Metadata · JSON  │                │
│  │ (S3 API) │  │ (1024d)  │  │ ACL · Registry   │                │
│  └──────────┘  └──────────┘  │ pgvector (sparse)│                │
│                              └──────────────────┘                │
└──────────────────────────────────────────────────────────────────┘
                            │
┌──────────────────────────────────────────────────────────────────┐
│ L8: LLM GATEWAY (LiteLLM)                                         │
│   DeepSeek API (cloud) ← default                                  │
│   OpenAI · Anthropic · vLLM ← config-swappable                    │
└──────────────────────────────────────────────────────────────────┘
┌──────────────────────────────────────────────────────────────────┐
│ L9: GOVERNANCE                                                    │
│   Keycloak (SSO) · Tag-based ACL · Presidio (PII, dual-layer)    │
└──────────────────────────────────────────────────────────────────┘
┌──────────────────────────────────────────────────────────────────┐
│ L10: OBSERVABILITY                                                │
│   Prometheus · Jaeger · Grafana · Loki                            │
└──────────────────────────────────────────────────────────────────┘
```

## 4. Data Flow

### 4.1 Ingestion (Async, Event-Driven)

```
Trigger: POST /api/v1/ingest (manual)
         CronJob (scheduled poll)
         Webhook (source push)

Step 1: CONNECT
  PUSH path: Webhook fires from Outline/Gitea → Webhook Gateway → Redpanda
  PULL path: Connector reads from source (Outline API, Gitea API, MinIO bucket, PG table)
  → Raw bytes + source metadata
  → MinIO is only source of truth for static docs (SEC filings) — NOT for live platforms

Step 2: NORMALIZE + PII SCAN
  Normalizer worker consumes raw.documents
  → Parse format (Unstructured.io for PDF/DOCX/HTML)
  → PII scan: classification-aware (public/internal→redact, confidential/restricted→skip)
  → Transform to unified Document schema (with pii_scan audit block)
  → Publish clean text to normalized.documents

Step 3: CHUNK
  Chunker worker consumes normalized.documents
  → Sliding window (512 tokens, 128 overlap)
  → Preserve section hierarchy
  → Enrich with ACL tags, classification
  → Publish to chunked.text

Step 4: EMBED
  Embedding worker consumes chunked.text
  → Batch POST to embedding-service (default: zhipu-embedding-2)
  → Attach 1024d vectors to chunks
  → Publish to embeddings.events

Step 5: INDEX
  Indexer worker consumes embeddings.events
  → Qdrant: upsert_points (vector + payload)
  → PostgreSQL: INSERT chunk_metadata, UPDATE doc status
  → Publish to indexing.events (confirmation)
  → Backup raw content to MinIO bucket `raw-backup` (DR copy, not source of truth)

Step 6: AUDIT
  Every state transition → audit.events topic
  → Consumed by audit-logger → PostgreSQL audit_log table
```

### 4.2 Query (Sync + Streaming)

```
Trigger: POST /api/v1/query  (sync)
         POST /api/v1/query/stream (SSE)

Step 1: AUTH + RATE LIMIT
  Traefik validates JWT from Keycloak
  → Rate limiter: 3-tier token bucket (user→tenant→global)
  → Extract user_id, tenant_id, roles from claims

Step 2: INPUT GUARD
  → Prompt injection detection (15 patterns)
  → Off-topic classification
  → Block/rewrite/allow decision

Step 3: ACL PRE-CHECK
  Extract user groups from JWT claims / request context
  → Reject if tenant access not allowed (403)

Step 4: REWRITE
  Query rewriter expands the query:
  - Acronym expansion ("ROI" → "Return on Investment")
  - Query decomposition (complex → multiple sub-queries)
  → Enriched query string

Step 5: LOAD QUERY PIPELINE + MULTI-COLLECTION HYBRID RETRIEVE (BM25 + Dense, with circuit breaker)
  Query API loads the tenant's default query pipeline (`pipeline_type = 'query'`)
  or the pipeline specified in the request.
  - Retrieval targets are derived from active ingestion pipelines (`pipeline_type = 'ingestion'`).
  - Only pipelines with `query_enabled: true` (default) are auto-derived.
    Pipelines with `query_enabled: false` are ignored by default (e.g. model
    canary that is still building index).
  - If `retrieval.targets` is configured in the query pipeline, only that
    subset is searched. Explicit targets may include `query_enabled: false`
    pipelines, enabling isolated canary query pipelines.
  - Otherwise, all `query_enabled` ingestion-derived targets are searched in parallel.
  For each target:
  - Generate query vector with the target's embedding model
  - BM25: PostgreSQL ts_rank (plainto_tsquery) → top-50
  - Dense: Qdrant ANN (cosine similarity) on the target collection → top-50
  - Per-target fusion: auto_weight | weighted_score | reciprocal_rank_fusion
  Cross-target fusion (RRF or weighted_score) deduplicates by chunk_id.
  → Circuit breaker protects Qdrant (3 failures → OPEN → HALF_OPEN probe)

Step 6: ACL PRE-FILTER (retrieval layer)
  Both Qdrant dense ANN and PostgreSQL BM25 push the ACL filter down:
  - untagged chunks are visible to everyone
  - tagged chunks require intersection between user groups and chunk.acl_tags
  → Local ACLFilter remains as a defensive secondary check
  → If all denied → return explicit access-denied message

Step 7: DEGRADATION CHECK
  Evaluate system health → auto-escalate if needed
  LIGHT: skip reranker | MODERATE: cache-only | SEVERE: reject new queries

Step 8: RERANK (degradation-aware)
  If enabled: MMR-lite diversity rerank + keyword boost
  → Sort by relevance → top-5
  → Skipped if degradation ≥ LIGHT

Step 9: SEMANTIC CACHE LOOKUP
  Embed query → Qdrant cache collection cosine search
  → HIT (similarity≥0.92): return cached, skip LLM (40x faster)
  → MISS: continue to generation

Step 10: SMART ROUTE + GENERATE (with circuit breaker)
  QueryRouter classifies complexity → cheap/standard/premium model
  LiteLLM proxy → assigned model (with 3-retry + fallback chain)
  → Circuit breaker protects LiteLLM
  → Stream tokens via SSE (if streaming)

Step 11: OUTPUT GUARD (defense-in-depth)
  → Toxicity check → block if found
  → Data leak patterns → auto-redact (SSN, CC, credentials)
  → Hallucination indicators → flag
  → Grounding score vs context → warn if low

Step 12: PII REDACTION — Layer 2 (with circuit breaker)
  Presidio analyzer scans response for PII
  → If PII detected: Presidio anonymizer replaces with [REDACTED]
  → Catches anything missed by ingest-time Layer 1

Step 13: CACHE STORE
  Store (query_embedding, response, sources) in cache collection
  → TTL 24h, max 10K entries, auto-evict oldest

Step 14: AUDIT + STRUCTURED LOG
  Structured JSON log: request_id, user_id, latency, cache_hit, guard_flags,
    acl_denied, model, routing_decision, degradation_level
  → audit.events topic → PostgreSQL
  → Correlation IDs (trace_id, request_id) on every log line
```

## 5. Multi-Tenancy Model

```
Realm: "ragpipeline" (Keycloak)
├── Tenant A: "engineering"
│   ├── Role: admin (manage sources, pipelines, users)
│   ├── Role: editor (upload docs, edit metadata)
│   └── Role: viewer (query only)
├── Tenant B: "hr"
│   ├── Role: admin
│   ├── Role: editor
│   └── Role: viewer
└── Tenant C: "legal"
    └── ...

3 tenants (legal/contractual boundaries only):
  ├── AcmeCorp (8,500 users) — all internal docs, ACL segmentation
  ├── AuditPartners (15 users) — external auditors, cross-tenant read
  └── Platform (200 users) — system operators

Qdrant: each tenant = separate collection (physical vector isolation)
PostgreSQL: tenant_id on every table + Row-Level Security (RLS in prod)
```

## 6. Technology Justification

### Why Redpanda over Kafka
- Single binary (no Zookeeper/JVM overhead)
- Kafka API compatible (franz-go, confluent-kafka work unchanged)
- POC: 3 Redpanda brokers in compose. Production: same API as Kafka.
- Migration path: swap Redpanda → Kafka by changing `KAFKA_BOOTSTRAP_SERVERS`

### Why Qdrant over Milvus
- Milvus standalone needs 4GB+ memory; Qdrant idles at ~50MB
- Qdrant payload indexing supports exact ACL filtering
- Rust binary = fast cold start, fits POC footprint
- Milvus is better at billion-scale; POC is thousand-scale

### ACL: Tag-Based Pre-filter
- Removed OpenFGA for the POC to reduce operational complexity
- Each chunk carries `acl_tags` (e.g. `["engineering"]`) in PostgreSQL and Qdrant payload
- Query-time ACL is pushed down to Qdrant (`min_should` payload filter) and PostgreSQL (`acl_tags ?| $groups`)
- Untagged chunks are public; tagged chunks require group intersection
- A local `ACLFilter` in query-api provides a secondary defense-in-depth check

### Why Keycloak over Authelia/Authentik
- Full OIDC/OAuth2/SAML provider
- Multi-tenant realms, identity brokering
- Admin UI for POC demo
- Industry standard in enterprise

## 7. Network Map

```
                    ┌──────────┐
                    │  Traefik │ :80 (HTTP), :443 (HTTPS), :8080 (dashboard)
                    └────┬─────┘
        ┌────────────────┼────────────────┐
        │                │                │
   ┌────▼────┐    ┌─────▼──────┐   ┌─────▼──────┐
   │ ingest  │    │ query-api  │   │ mgmt-api   │
   │ :8100   │    │ :8200      │   │ :8300      │
   └────┬────┘    └─────┬──────┘   └─────┬──────┘
        │               │               │
        └───────┬───────┘───────────────┘
                │
        ┌───────▼────────┐
        │  Redpanda      │ :9092 (Kafka), :9644 (admin), :8085 (console)
        └───────┬────────┘
    ┌───────────┼───────────┐
    │           │           │
┌───▼───┐ ┌────▼────┐ ┌───▼──────────┐
│workers│ │embed   │ │postgres:5432  │
│ (Py)  │ │:8400   │ │qdrant:6333    │
└───┬───┘ └────────┘ │minio:9000     │
    │                 │keycloak:8081  │
    │                 │litellm:4000   │
    │                 │ollama:11434   │
    │                 │presidio:8500  │
    │                 │prometheus:9090│
    │                 │grafana:3000   │
    │                 │jaeger:16686   │
    │                 └───────────────┘
    │
    └──────────► All storage backends
```

## 8. Failure Modes & Resilience

| Component | Failure Mode | POC Handling | Production Upgrade |
|-----------|-------------|--------------|-------------------|
| Redpanda | Broker down | 3-node cluster, min ISR=2 | Kafka multi-AZ |
| Qdrant | Node down | Single node, restart policy | Qdrant cluster (raft) |
| PostgreSQL | Connection lost | Connection pool + retry | Patroni HA, read replicas |
| Embedding Service | Timeout | Retry with backoff (3x) | HA replicas + circuit breaker |
| DeepSeek API | Rate limit / timeout | LiteLLM fallback to another DeepSeek model | Multi-provider routing |
| Worker crash | Consumer group rebalance | Redpanda auto-rebalance | K8s HPA |
| DLQ | Poison message | DLQ topic + alert | DLQ + remediation automation |

## 9. Security Model

```
┌────────────────────────────────────────────────────────────┐
│                   TRUST BOUNDARIES                          │
│                                                             │
│  Internet ──► Traefik (TLS term) ──► Internal network      │
│                                                             │
│  ┌──────────────── Internal ────────────────────────┐      │
│  │  API services ◄── JWT validation ──► Keycloak    │      │
│  │       │                                          │      │
│  │       ├──► Tag-based ACL (chunks.acl_tags)       │      │
│  │       ├──► Redpanda (SASL/PLAIN in prod)         │      │
│  │       ├──► PostgreSQL (password auth)            │      │
│  │       └──► Presidio (PII scanning)               │      │
│  └──────────────────────────────────────────────────┘      │
└────────────────────────────────────────────────────────────┘

POC shortcuts (NOT for production):
- No TLS on internal traffic (Docker network isolation)
- Hardcoded credentials in .env (prod: Vault/Sealed Secrets)
- No mTLS between services (prod: service mesh)
- Keycloak admin password in .env (prod: bootstrap secret)
```

## 10. Next Steps

After this doc, read:
- `02-data-model.md` — unified schemas and contracts
- `03-api-design.md` — REST API specifications
- `04-component-details.md` — each service internals
- `05-deployment.md` — Docker Compose guide
- `06-evaluation.md` — offline evaluation design

## A. Appendix: Outline Wiki + Keycloak SSO Configuration

### A.1 Architecture

```
Browser                          Docker Network
───────                          ──────────────
                                 ┌──────────────┐
                                 │  outline-proxy│  SSL termination for Outline
                                 │  nginx :3003  │
                                 └──────┬───────┘
                                        │ http://outline:3003
                                 ┌──────▼───────┐
https://localhost:3003 ─────────►│   outline    │  Outline Wiki service
                                 └──────────────┘
                                        │
                                        │ OIDC callback (browser redirects)
                                        ▼
https://localhost ──────────────►┌──────────────┐
:8443 (Traefik)                 │   keycloak   │  Identity provider
                                └──────────────┘
                                        ▲
                                        │ token / userinfo (server-to-server)
                                        │
                                 ┌──────┴───────┐
                                 │  outline      │  Calls Keycloak via
                                 │  host.docker  │  Traefik to keep issuer
                                 │  .internal    │  consistent
                                 └──────────────┘
```

### A.2 Key Fixes Applied

| # | Problem | Root Cause | Solution |
|---|---------|-----------|----------|
| 1 | wiki.js 与 Outline 端口冲突 | 两套 wiki 同时绑定 `3003:3003` | 删除 wiki.js (containers + data + image + DB) |
| 2 | Keycloak redirect URI 拒绝 | Realm 中 outline 客户端的 `redirectUris` 指向 `:8443` | API 更新为 `https://localhost:3003/auth/oidc.callback` |
| 3 | Outline 代理无法连接 | Node.js 默认绑定 IPv6 (`:::3003`)，Docker 容器间 IPv4→IPv6 不通 | `ipv4-patch.js` 通过 `NODE_OPTIONS=--require` 注入，强制 `server.listen(port, '0.0.0.0')` |
| 4 | Keycloak 登录表单 action 用内部主机名 | `KC_HOSTNAME` 与 `KC_HOSTNAME_URL` 互斥，两者同时设置导致 Keycloak 崩溃后用默认主机名 | **互斥**：只用 `KC_HOSTNAME_URL=https://localhost:8443`，删除 `KC_HOSTNAME`；加 `KC_PROXY=edge` + `KC_PROXY_HEADERS=xforwarded` |
| 5 | OIDC 流程中 cookie 丢失 | Keycloak 表单 action 用 `keycloak:8443`，浏览器 cookie domain 不匹配 | 同 #4 修复后，表单 action 正确为 `https://localhost:8443/...` |
| 6 | userinfo 返回 401 / 空响应 | Token issuer (`http://keycloak:8080`) ≠ userinfo 端点请求的 host，Keycloak 拒绝 token | 改用 `https://host.docker.internal:8443/realms/acmecorp/...` 作为 `OIDC_TOKEN_URI` + `OIDC_USERINFO_URI`，走 Traefik 统一 host；加 `NODE_TLS_REJECT_UNAUTHORIZED=0` 忽略自签名证书 |
| 7 | Outline nginx cookie `SameSite=Lax` | localhost 自签名证书环境下浏览器可能拒绝 | nginx 加 `proxy_cookie_flags ~ samesite=none;`，配合已有的 `Secure` 标志允许跨站跳转 |

### A.3 Keycloak Configuration (Critical)

```yaml
# docker-compose.yml — keycloak 服务
environment:
  KC_PROXY: edge                       # 必要: TLS terminated at Traefik
  KC_HOSTNAME_URL: https://localhost:8443  # 必要: 外部访问 URL
  KC_HOSTNAME_ADMIN_URL: http://localhost:8881
  KC_HTTP_ENABLED: "true"
  KC_PROXY_HEADERS: xforwarded          # 必要: 信任代理头
  # ⚠️ 禁止同时设置 KC_HOSTNAME 和 KC_HOSTNAME_URL（互斥，会导致 Keycloak 崩溃）
```

### A.4 Outline OIDC Configuration

```yaml
# docker-compose.yml — outline 服务
environment:
  OIDC_CLIENT_ID: outline
  OIDC_CLIENT_SECRET: outline-oidc-secret-change-in-prod
  OIDC_AUTH_URI: https://localhost:8443/realms/acmecorp/protocol/openid-connect/auth
  # ⚠️ token/userinfo 必须通过 Traefik 走同一个 host，保证 token issuer 一致
  OIDC_TOKEN_URI: https://host.docker.internal:8443/realms/acmecorp/protocol/openid-connect/token
  OIDC_USERINFO_URI: https://host.docker.internal:8443/realms/acmecorp/protocol/openid-connect/userinfo
  OIDC_LOGOUT_URI: https://localhost:8443/realms/acmecorp/protocol/openid-connect/logout
  NODE_TLS_REJECT_UNAUTHORIZED: "0"     # 自签名证书（仅 POC）
  NODE_OPTIONS: --require /patch/ipv4-patch.js  # 强制 IPv4 绑定
```

### A.5 Outline Nginx Proxy

```nginx
# outline-nginx-ssl.conf
server {
    listen 3003 ssl;
    server_name localhost;
    ssl_certificate     /certs/localhost.crt;
    ssl_certificate_key /certs/localhost.key;
    client_max_body_size 100m;
    location / {
        proxy_pass http://outline:3003;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto https;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Host $host;
        proxy_set_header X-Forwarded-Port 3003;
        proxy_read_timeout 120s;
        proxy_connect_timeout 30s;
        proxy_send_timeout 30s;
        proxy_cookie_flags ~ samesite=none;  # 允许跨站 cookie 传递
    }
}
```

### A.6 Keycloak Realm OIDC Client

```json
{
  "clientId": "outline",
  "protocol": "openid-connect",
  "publicClient": false,
  "standardFlowEnabled": true,
  "clientAuthenticatorType": "client-secret",
  "secret": "outline-oidc-secret-change-in-prod",
  "redirectUris": ["https://localhost:3003/auth/oidc.callback"],
  "webOrigins": ["https://localhost:3003"]
}
```

### A.7 Verification Checklist

- [ ] `KC_HOSTNAME_URL` set, `KC_HOSTNAME` NOT set (mutually exclusive)
- [ ] Outline token/userinfo URIs use `host.docker.internal:8443` (same host as issuer)
- [ ] Keycloak realm client `redirectUris` includes `https://localhost:3003/auth/oidc.callback`
- [ ] Outline nginx has `proxy_cookie_flags ~ samesite=none;`
- [ ] Outline `ipv4-patch.js` loaded via `NODE_OPTIONS=--require`
- [ ] `NODE_TLS_REJECT_UNAUTHORIZED=0` for self-signed cert in POC
