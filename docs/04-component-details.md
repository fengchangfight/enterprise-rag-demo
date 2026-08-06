# 04 — Component Details

## 1. Traefik (API Gateway)

**Image**: `traefik:v3.0`
**Ports**: 80 (HTTP), 443 (HTTPS), 8080 (dashboard)

### Responsibilities:
- TLS termination
- JWT validation via Keycloak introspection (forward-auth middleware)
- Rate limiting (`RateLimit` middleware: 100 req/s per IP)
- CORS headers
- Request routing to internal services
- StripPrefix / PathPrefix routing

### Configuration:
```yaml
# traefik.yml
providers:
  docker:
    exposedByDefault: false
    network: ragpipeline-net

entryPoints:
  web:
    address: ":80"
  websecure:
    address: ":443"

api:
  dashboard: true

metrics:
  prometheus:
    addEntryPointsLabels: true
    addServicesLabels: true

tracing:
  otlp:
    grpc:
      endpoint: "jaeger:4317"
```

### Middleware Chain (per route):
```
RateLimit → CORS → JWT Validation → Forward to service
```

---

## 2. Redpanda (Message Queue)

**Image**: `docker.redpanda.com/redpandadata/redpanda:v24.1.1`
**Ports**: 9092 (Kafka API), 9644 (Admin API), 8085 (Console)

### Topics (auto-created on startup):

| Topic | Partitions | Purpose |
|-------|-----------|---------|
| `raw.documents` | 2 | Ingested docs before normalization |
| `normalized.documents` | 2 | Parsed, schema-mapped docs |
| `chunked.text` | 4 | Chunked text ready for embedding |
| `embeddings.events` | 4 | Generated vectors with chunk IDs |
| `indexing.events` | 2 | Confirmation of Qdrant indexing |
| `pipeline.events` | 1 | Pipeline state transitions (keyed by doc_id) |
| `audit.events` | 1 | Security audit trail |
| `observability.logs` | 1 | Forwarded structured logs |

### Consumer Groups:
- `normalizer-group` — consumes `raw.documents`
- `chunker-group` — consumes `normalized.documents`
- `embedding-group` — consumes `chunked.text`
- `indexer-group` — consumes `embeddings.events`
- `audit-logger-group` — consumes `audit.events`

### Redpanda Console:
- Web UI at `http://localhost:8085`
- View topics, consumer groups, message contents
- Essential for POC debugging

---

## 3. PostgreSQL 16 (Metadata + Registry)

**Image**: `pgvector/pgvector:pg16`
**Port**: 5432

### Schemas:
1. **`core`**: tenants, documents, chunks, ingestion_jobs, data_sources, source_type_pipelines
2. **`registry`**: model_registry, prompt_registry, pipeline_registry
3. **`audit`**: audit_log, query_log

### Pipeline Registry
- `pipeline_registry.pipeline_type` distinguishes `ingestion` and `query` pipelines.
- Each tenant can have one default pipeline per type.
- `data_sources.pipeline_id` allows a per-source ingestion pipeline override.
- `source_type_pipelines` provides a tenant-wide default ingestion pipeline per source type.

### Key features:
- `pgvector` extension for dense vector ANN (ivfflat index)
- `pg_trgm` for fuzzy text search
- Generated `tsvector` columns with GIN indexes for full-text search
- Row-Level Security (RLS) prepared but not enforced in POC (app-level multi-tenancy)

### Connection pooling:
- Application-side: `asyncpg` connection pool (Python), `pgxpool` (Go)
- Pool size: min=5, max=20 per service

---

## 4. Qdrant (Vector Database)

**Image**: `qdrant/qdrant:v1.9.4`
**Ports**: 6333 (gRPC), 6334 (HTTP REST)

### Collection Design:
Collection 按 **`(tenant_id, vector_space, embedding_model, vector_dimension)`** 划分：
```
rag_{tenant_id}_{vector_space}_{safe_model_name}_{dim}
# 例：rag_00000000_0000_0000_0000_000000000001_general_zhipu_embedding_2_1024
```
- 同一 vector space + 同一 embedding model 的多个数据源（nextcloud / outline / gitea）共享一个 collection，天然跨源检索
- 不同 embedding model / 不同维度必须物理隔离，为未来 email、Teams 等专用模型及模型升级双写留有余地
- Distance: Cosine
- POC 默认维度：**1024**（`zhipu-embedding-2` via Zhipu AI / OpenAI-compatible API）

### Payload Indexes（新 collection 由 indexer-worker 自动创建）：
```
classification: keyword
acl_tags: keyword (array)
source_type: keyword
```

### Quantization (optional for POC):
```yaml
# qdrant/config.yaml
optimizers:
  default_segment_number: 2
  indexing_threshold: 1000
```

### Search Strategy:
- Exact ANN (no quantization for POC, preserves accuracy)
- Pre-filter by `classification` and ACL tags **before** ANN
  - ACL filter: `must: { min_should: [is_empty acl_tags, match any user_groups] }`
- Payload includes `content` field for displaying snippets without PG lookup
- Query API derives searchable collections from active ingestion pipelines:
  - Each `(vector_space, embedding_model)` combination becomes one retrieval target
  - Query vector is generated with the target's embedding model
  - Multiple targets are searched in parallel and fused across collections

---

## 5. MinIO (Object Storage)

**Image**: `minio/minio:RELEASE.2024-07-16T16-08-53Z`
**Ports**: 9000 (S3 API), 9001 (Console)

### Buckets:
- `raw-documents` — original uploads (PDFs, DOCX, etc.)
- `processed-documents` — normalized JSON output (backup)
- `evaluation-datasets` — eval datasets

### Lifecycle Policy:
- `raw-documents`: expire after 90 days (move to `processed-documents` after normalization)
- In production: tier to cold storage

### Access:
- S3 API compatible — any S3 SDK works
- POC uses single access key; production uses IAM policies

---

## 6. Keycloak (SSO / IAM)

**Image**: `quay.io/keycloak/keycloak:25.0.0`
**Port**: 8081 (HTTP)

### Realm: `ragpipeline`

### Tenants as Keycloak Groups:
```
ragpipeline realm
├── tenant-engineering
│   ├── /admin
│   ├── /editor
│   └── /viewer
└── tenant-hr
    ├── /admin
    ├── /editor
    └── /viewer
```

### Roles (realm-level):
- `rag-admin`: manage tenants, sources, global config
- `rag-editor`: upload documents, edit metadata, configure pipelines
- `rag-viewer`: query only

### Clients:
- `rag-api`: confidential client for API access (client credentials + JWT); includes a `tenant_id` user-attribute mapper so service/user tokens carry the tenant claim
- `rag-ui`: public client for web UI (PKCE flow); includes the same `tenant_id` mapper
- `portal`: public client for the admin portal; includes the same `tenant_id` mapper

### Token Claims:
```json
{
  "sub": "user-uuid",
  "preferred_username": "alice",
  "email": "alice@company.com",
  "groups": ["/acmecorp/Engineering/Platform Engineering/admin"],
  "realm_access": {"roles": ["rag-admin"]},
  "tenant_id": "tenant-acmecorp"
}
```

---

## 7. ACL (Tag-Based)

OpenFGA 已在 POC 阶段移除（判定为过度复杂）。当前采用**基于标签的轻量级 ACL**：

### 模型
- 每个 chunk 在 crawl 时被标记 `acl_tags`（JSONB 数组），例如 `["engineering"]`、`["legal"]`
- 无 `acl_tags` 的 chunk 视为公开，所有用户可见
- 用户所属 groups 现在由 `query-api` 从 Keycloak JWT 的 `groups` claim 解析；也可通过 `X-User-Groups` 头或 `QueryRequest.user_groups` 覆盖，便于测试

### 权限规则
- chunk 无 `acl_tags` → 所有人可见
- chunk 有 `acl_tags` → 当且仅当用户 groups 与 chunk tags 存在交集时可见（OR 逻辑）
- 用户无 groups 时仅能看到无标签 chunk（fail-closed）

### 预过滤实现
ACL 直接在检索层过滤，而不是召回后再丢弃：

- **Qdrant dense ANN**：
  ```json
  {
    "filter": {
      "must": [
        {
          "min_should": {
            "min_count": 1,
            "conditions": [
              { "is_empty": { "key": "acl_tags" } },
              { "key": "acl_tags", "match": { "any": ["engineering"] } }
            ]
          }
        }
      ]
    }
  }
  ```
- **PostgreSQL BM25**：
  ```sql
  AND (
      c.acl_tags IS NULL
      OR c.acl_tags = '[]'::jsonb
      OR c.acl_tags ?| $user_groups
  )
  ```
- **二次校验**：`query-api` 中的 `ACLFilter.filter_chunks()` 仍作为本地防御性校验保留。

### 索引
- PostgreSQL: `CREATE INDEX idx_chunks_acl_tags ON chunks USING GIN(acl_tags);`
- Qdrant: `acl_tags` keyword payload index（新 collection 由 indexer-worker 自动创建）

---

## 8. LiteLLM (LLM Gateway)

**Image**: `ghcr.io/berriai/litellm:main-v1.44.0`
**Port**: 4000

### Configuration (`litellm/config.yaml`):
```yaml
general_settings:
  master_key: sk-litellm-master-key-change-me

model_list:
  - model_name: deepseek-small
    litellm_params:
      model: ollama/deepseek-r1:8b
      api_base: http://ollama:11434
      rpm: 100
      timeout: 60

  - model_name: deepseek-large
    litellm_params:
      model: ollama/deepseek-r1:70b
      api_base: http://ollama:11434
      rpm: 30
      timeout: 120

router_settings:
  routing_strategy: "latency-based-routing"
  allowed_fails: 3
  num_retries: 2

litellm_settings:
  drop_params: true
  set_verbose: false
  cache: true
  cache_params:
    type: "redis"
    host: "redis"
    port: 6379
```

### Fallback Chain:
```
deepseek-small → deepseek-large → deepseek-standard
```
Each step tried if previous fails (timeout, OOM, 5xx).

### Smart Redirect / Degradation Logic:
- LiteLLM `latency-based-routing`: picks fastest responding model among available
- Budget tracking: per-user, per-day token limits
- Rate limiting: RPM-based throttling

---

## 9. Ollama (Local LLM)

**Image**: `ollama/ollama:0.2.0`
**Port**: 11434

### Models (pre-pulled on startup):
```bash
ollama pull deepseek-r1:8b      # Primary generation model
ollama pull nomic-embed-text    # Optional: alternative embedding model
```

### Startup script (`scripts/pull-models.sh`):
```bash
#!/bin/bash
echo "Pulling Ollama models... (this may take a few minutes)"
ollama pull deepseek-r1:8b
ollama pull nomic-embed-text
echo "Done."
```

### Note:
- On Windows (Docker Desktop), Ollama runs in CPU mode by default
- 8B model needs ~6GB RAM for inference
- If GPU passthrough not configured, expect slower responses
- This is acceptable for POC

---

## 10. Embedding Service (Custom Python)

**Image**: custom build
**Port**: 8400

### Endpoint:
```
POST /embed
POST /embed/batch
GET  /health
```

### Model:
- Default: `zhipu-embedding-2` (Zhipu AI, OpenAI-compatible API)
- **1024 dimensions**
- Cloud inference — no local GPU needed
- Configurable via environment variables; supports multiple OpenAI-compatible providers

### Configuration
```python
# Register a provider:
EMBED_PROVIDER_NAME=embedding-2
EMBED_MODEL_NAME=embedding-2
EMBED_BASE_URL=https://open.bigmodel.cn/api/paas/v4
EMBED_API_KEY=sk-...
EMBED_DIMS=1024
EMBED_PROVIDER_NAME=zhipuai
```

### Implementation (FastAPI):
```python
from fastapi import FastAPI
from pydantic import BaseModel
import httpx

app = FastAPI()

class EmbedRequest(BaseModel):
    texts: list[str]
    normalize: bool = True
    model: str | None = None  # uses default provider if omitted

class EmbedResponse(BaseModel):
    embeddings: list[list[float]]
    dimensions: int
    model: str
    count: int
    latency_ms: float

@app.post("/embed/batch", response_model=EmbedResponse)
async def embed_batch(req: EmbedRequest):
    # Proxies to configured OpenAI-compatible embedding endpoint
    # (Zhipu, OpenAI, vLLM, etc.)
    ...
    return EmbedResponse(
        embeddings=vectors,
        dimensions=1024,
        model="zhipu-embedding-2",
        count=len(req.texts),
        latency_ms=latency_ms
    )
```

---

## 11. Ingestion Workers (Custom Python)

### Normalizer Worker
- Consumes: `raw.documents`
- Produces: `normalized.documents`
- Logic:
  1. Decode base64 content
  2. Parse format (Unstructured.io: `partition_pdf`, `partition_docx`, etc.)
  3. Extract text, title, metadata
  4. Detect language (langdetect)
  5. Transform to unified Document schema
  6. Publish to `normalized.documents`
- Retry: 3x with exponential backoff
- DLQ: `raw.documents.dlq`

### Chunker Worker
- Consumes: `normalized.documents`
- Produces: `chunked.text`
- Logic:
  1. Element-aware chunking: uses parsed `content_elements` when available; falls back to paragraph-based chunking for legacy documents.
  2. Sliding window: configurable `chunk_size_chars` / `chunk_overlap_chars` from pipeline config.
  3. Respect element boundaries (tables, lists, paragraphs) — never splits inside an element unless it exceeds chunk size.
  4. **Table-aware chunking**: `Table` elements are treated as headers; each `TableRow` is prepended with its header so every table chunk is self-contained (e.g. `Rank | State | Population\n1 | Alabama | 4849377`).
  5. Detect chunk type: `paragraph`, `table`, `list`, `code` and persist it in `chunks.chunk_type`.
  6. Content-hash dedup: reuse existing chunk IDs when content is unchanged across re-crawls.
  7. Enrich with ACL tags from parent doc.
  8. Publish a lightweight doc-level event to `chunked.text` (chunk lists are not sent over Kafka).

### Embedding Worker
- Consumes: `chunked.text`
- Produces: `embeddings.events`
- Logic:
  1. Batch chunks (default: 32 per request)
  2. POST to embedding-service
  3. Attach vectors to chunks
  4. Publish to `embeddings.events`
- Batching: accumulates messages for 200ms or 32 chunks, whichever first

### Indexer Worker
- Consumes: `embeddings.events`
- Produces: `indexing.events`
- Logic:
  1. Qdrant: `upsert_points` with vector + payload
  2. PostgreSQL: INSERT into `chunks` table
  3. PostgreSQL: UPDATE `documents` set `pipeline_status = 'indexed'`
  4. Publish confirmation to `indexing.events`

---

## 12. Reranker Service (Cross-Encoder)

**Image**: custom build  
**Port**: 8500  
**Container**: `rag-reranker-service`

### Endpoint:
```
POST /rerank
GET  /health
```

### Model:
- `cross-encoder/ms-marco-MiniLM-L-6-v2` (configurable via `RERANKER_MODEL`)
- Loaded lazily on first request and cached for the worker lifetime
- Model cache persisted in Docker volume `reranker_model_cache`

### Request/Response:
```json
// POST /rerank
{
  "query": "What is the KTREE transform in RFC 9227?",
  "passages": ["...chunk 1...", "...chunk 2..."],
  "return_passages": false
}

// Response
{
  "model": "cross-encoder/ms-marco-MiniLM-L-6-v2",
  "results": [
    {"index": 0, "score": 8.92},
    {"index": 1, "score": 2.14}
  ],
  "latency_ms": 42.5
}
```

### Integration:
- `query-api` calls the reranker service after hybrid retrieval and ACL pre-filter.
- If the service is unavailable, `query-api` falls back to the previous lightweight MMR heuristic.
- The top reranked chunks are passed to the LLM generator.

---

## 13. Query API Orchestration (Custom Python)

### Pipeline Executor (`orchestration/pipeline.py`)
```python
class RAGPipeline:
    """Orchestrates the full RAG query flow."""

    def __init__(self, config: PipelineConfig):
        self.rewriter = QueryRewriter(config.rewriter)
        self.retriever = HybridRetriever(config.retriever)
        self.reranker = Reranker(config.reranker)
        self.generator = Generator(config.generator)
        self.acl = ACLFilter()
        self.redactor = PresidioRedactor(config.redaction)

    async def execute(self, query: QueryRequest) -> QueryResponse:
        # 1. ACL pre-check
        await self.acl.check_tenant_access(query.user_id, query.tenant_id)

        # 2. Rewrite
        rewritten = await self.rewriter.rewrite(query.query)

        # 3. Retrieve (hybrid: dense + sparse)
        chunks = await self.retriever.retrieve(
            rewritten, query.tenant_id, query.params.filters
        )

        # 4. ACL filter per chunk
        authorized = await self.acl.filter_chunks(query.user_id, chunks)

        # 5. Rerank
        ranked = await self.reranker.rerank(rewritten, authorized)

        # 6. Generate
        response = await self.generator.generate(
            query=rewritten,
            context=ranked,
            stream=query.stream
        )

        # 7. Redact
        response = await self.redactor.redact(response)

        # 8. Audit log
        await self.audit_log(query, response, ranked)

        return response
```

### Components:
- **QueryRewriter**: LLM-based query expansion, acronym resolution
- **HybridRetriever**: Parallel Qdrant ANN + PostgreSQL FTS, RRF / weighted fusion across multiple retrieval targets
- **Reranker**: Dedicated `reranker-service` running `cross-encoder/ms-marco-MiniLM-L-6-v2`; query-api falls back to a lightweight MMR heuristic if the service is unavailable
- **Generator**: LiteLLM client with streaming support, model routing, and fallback chain
- **ACLFilter**: Tag-based ACL pre-filter (Qdrant + PostgreSQL) with local secondary check; groups parsed from Keycloak JWT `groups` claim
- **ConfidenceGate**: Combines retrieval confidence (top reranked scores) and answer confidence (lexical + bigram + numeric overlap) to reject likely hallucinations
- **PresidioRedactor**: Analyzer + Anonymizer for optional PII masking at query time

---

## 14. Presidio (PII Redaction) — Dual-Layer Defense

**Images**:
- `mcr.microsoft.com/presidio-analyzer:2.2`
- `mcr.microsoft.com/presidio-anonymizer:2.2`

**Ports**: 8500 (Analyzer), 8501 (Anonymizer)

### Architecture: Two Defense Layers

```
LAYER 1: Ingest Time (Normalizer Worker)
─────────────────────────────────────────
Raw document text
  → Presidio Analyzer (detect entities)
  → Classification check:
      public/internal   → Presidio Anonymizer → clean text → chunk → embed → index
      confidential/restricted → SKIP (ACL-gated, need searchability)
  → Log to audit.events
  → Embed pii_scan metadata in normalized.documents

LAYER 2: Query Time (Query API Pipeline)
─────────────────────────────────────────
LLM generated response
  → Presidio Analyzer (detect entities)
  → Presidio Anonymizer (replace with [REDACTED])
  → Return clean response to user
  → Safety net for anything missed at Layer 1
```

### Classification-Aware Ingest Decision

| Classification | Ingest (L1) | Query (L2) | Rationale |
|---------------|-------------|------------|-----------|
| public | ✅ Redact | ✅ Redact | Anyone can see it |
| internal | ✅ Redact | ✅ Redact | Broad org access |
| confidential | ❌ Skip | ✅ Redact | ACL-gated, need name search |
| restricted | ❌ Skip | ✅ Redact | ACL-gated, narrow audience |

### Supported Entities (subset):
- PERSON, EMAIL_ADDRESS, PHONE_NUMBER, CREDIT_CARD
- US_SSN, US_PASSPORT, IBAN_CODE, IP_ADDRESS
- DATE_OF_BIRTH, LOCATION

### Configuration:
- Custom recognizers can be added for domain-specific PII (e.g., customer ID formats)
- Threshold: 0.65 confidence for POC (higher in production)
- Ingest-time timeout: 15s per document (Presidio can be slow on CPU)
- Circuit breaker protects Presidio at query time (3 failures → OPEN for 60s)

---

## 15. Observability Stack

### Prometheus (`prom/prometheus:v2.53.0`)
- Scrapes all services at `/metrics` every 15s
- Service discovery via Docker labels
- Metrics exported:
  - `rag_query_latency_ms` (histogram)
  - `rag_retrieval_count` (gauge)
  - `rag_ingestion_docs_processed` (counter)
  - `rag_llm_tokens_total` (counter, by model)
  - `rag_embedding_latency_ms` (histogram)
  - `rag_errors_total` (counter, by type)
  - `rag_dlq_depth` (gauge, per topic)

### Jaeger (`jaegertracing/all-in-one:1.57`)
- OTLP gRPC receiver on port 4317
- Traces end-to-end query: API → Retriever → Reranker → LLM
- Spans auto-instrumented via OpenTelemetry SDK

### Grafana (`grafana/grafana:11.0.0`)
- Dashboards:
  1. **RAG Overview**: query volume, latency, error rate, token usage
  2. **Ingestion Pipeline**: docs per source, processing latency, errors
  3. **LLM Metrics**: tokens/sec, latency by model, fallback rate
  4. **Infrastructure**: CPU, RAM per container, Kafka lag
