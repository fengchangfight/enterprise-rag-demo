# 03 — API Design

## 1. Conventions

| Aspect | Convention |
|--------|-----------|
| Base path | `/api/v1` |
| Auth | Bearer JWT (Keycloak-issued) |
| Content-Type | `application/json` |
| Streaming | `text/event-stream` (SSE) |
| Errors | RFC 7807 Problem Details |
| Pagination | Cursor-based (`?cursor=xxx&limit=50`) |
| Idempotency | `Idempotency-Key` header for mutating endpoints |
| Tracing | `X-Trace-Id` header propagated through all services |

## 2. Ingestion API (`ingestion-api:8100`)

### 2.1 Register Data Source

```
POST /api/v1/sources
```

```json
// Request — Nextcloud
{
  "tenant_id": "uuid",
  "source_type": "nextcloud",
  "name": "Engineering Nextcloud",
  "config": {
    "base_url": "http://nextcloud:80",
    "username": "rag-service",
    "password": "***",
    "folders": {
      "Engineering": "engineering",
      "Legal": "legal"
    },
    "file_extensions": [".pdf", ".docx", ".txt", ".md"]
  },
  "pipeline_id": "uuid",      // optional: override ingestion pipeline for this source
  "schedule": "0 2 * * *"     // optional: cron for periodic sync
}

// Request — Outline Wiki
{
  "tenant_id": "uuid",
  "source_type": "outline",
  "name": "Outline Wiki",
  "config": {
    "api_base_url": "http://outline:3003",
    "public_url": "http://localhost:6030",
    "api_token": "ol_api_...",
    "collections": {
      "Engineering": "engineering",
      "Legal": "legal"
    }
  },
  "pipeline_id": "uuid"
}

// Response 201
{
  "source_id": "uuid",
  "tenant_id": "uuid",
  "source_type": "outline",
  "name": "Outline Wiki",
  "config": {
    "api_token": "***",
    "collections": {
      "Engineering": "engineering",
      "Legal": "legal"
    }
  },
  "pipeline_id": "uuid",
  "pipeline_name": "default-pipeline",
  "status": "active",
  "created_at": "ISO8601"
}
```

**Pipeline resolution** (at crawl time):
1. `data_sources.pipeline_id` if set on this source instance.
2. `source_type_pipelines` binding for the source type (tenant-wide default).
3. Tenant's default ingestion pipeline (`pipeline_type = 'ingestion'` and `is_default = true`).

### 2.2 Trigger Ingestion

```
POST /api/v1/ingest
```

```json
// Request — source-based
{
  "tenant_id": "uuid",
: "uuid",
  "mode": "full | failed",
  "filter": {
    "modified_after": "ISO8601",
    "file_pattern": "*.pdf"
  }
}

// Request — manual upload
{
  "tenant_id": "uuid",
  "source_type": "manual",
  "document": {
    "content_base64": "...",
    "content_type": "text/plain",
    "filename": "policy.txt"
  },
  "metadata": {
    "title": "Data Retention Policy",
    "classification": "internal",
    "acl": {
      "owner_id": "user-uuid",
      "viewer_depts": ["engineering"]
    }
  }
}

// Response 202
{
  "ingestion_job_id": "uuid",
  "tenant_id": "uuid",
  "source_id": "uuid",
  "status": "queued",
  "created_at": "ISO8601",
  "_links": {
    "status": "/api/v1/ingest/{ingestion_job_id}/status"
  }
}
```

### 2.3 Get Ingestion Status

```
GET /api/v1/ingest/{job_id}/status
```

```json
// Response 200
{
  "ingestion_job_id": "uuid",
  "status": "running",
  "total_docs": 42,
  "processed_docs": 23,
  "failed_docs": 1,
  "errors": [
    {
      "doc_ref": "s3://bucket/broken.pdf",
      "error": "PDF parsing failed: corrupt header"
    }
  ],
  "started_at": "ISO8601",
  "estimated_completion": "ISO8601"
}
```

### 2.4 Get Document Status

```
GET /api/v1/documents/{doc_id}
```

```json
// Response 200
{
  "doc_id": "uuid",
  "tenant_id": "uuid",
  "title": "Data Retention Policy",
  "pipeline_status": "indexed",
  "chunks_count": 42,
  "source_type": "minio",
  "source_ref": "s3://bucket/policies/retention.pdf",
  "classification": "internal",
  "created_at": "ISO8601",
  "updated_at": "ISO8601"
}
```

### 2.5 List Documents

```
GET /api/v1/documents?tenant_id=uuid&status=indexed&cursor=xxx&limit=50
```

```json
// Response 200
{
  "items": [ { ... } ],
  "total": 1042,
  "next_cursor": "base64cursor",
  "has_more": true
}
```

### 2.6 Delete Document

```
DELETE /api/v1/documents/{doc_id}
```

```json
// Response 202
{
  "doc_id": "uuid",
  "status": "deleting",
  "message": "Document queued for deletion from all indexes"
}
```

## 3. Query API (`query-api:8200`)

### 3.1 Sync Query

```
POST /api/v1/query
```

```json
// Request
{
  "tenant_id": "uuid",
  "query": "What is our data retention policy for customer PII?",
  "pipeline_id": "uuid",          // optional: query pipeline id; defaults to tenant default query pipeline
  "params": {                      // optional: overrides pipeline defaults
    "top_k_retrieve": 20,
    "top_k_rerank": 5,
    "temperature": 0.3,
    "max_tokens": 1024,
    "filters": {
      "classification": ["public", "internal"],
      "source_type": ["nextcloud"],
      "date_range": {
        "after": "2024-01-01"
      }
    }
  },
  "stream": false
}

// Response 200
{
  "query_id": "uuid",
  "answer": "Our data retention policy for customer PII requires... [Source 1]",
  "sources": [
    {
      "chunk_id": "uuid",
      "doc_id": "uuid",
      "title": "Data Retention Policy v3",
      "content_snippet": "Customer PII must be retained for...",
      "relevance_score": 0.94,
      "page_number": 12,
      "source_type": "nextcloud",
      "source_ref": "Legal/policies/retention-v3.pdf"
    }
  ],
  "citations": [
    {
      "index": 1,
      "chunk_id": "uuid",
      "doc_id": "uuid",
      "title": "Data Retention Policy v3",
      "content_snippet": "Customer PII must be retained for...",
      "relevance_score": 0.94,
      "page_number": 12,
      "source_type": "nextcloud",
      "source_ref": "Legal/policies/retention-v3.pdf",
      "nextcloud_file_id": "2602",
      "url": "http://localhost:6032/apps/files/files/2602?dir=/Legal/policies&openfile=true"
    }
  ],
  "metadata": {
    "model": "deepseek-r1:8b",
    "retrieval_count": 50,
    "reranked_count": 5,
    "acl_denied_count": 0,
    "retrieval_confidence": 0.82,
    "answer_confidence": 0.91,
    "cache_hit": false,
    "prompt_tokens": 1240,
    "completion_tokens": 156,
    "latency_ms": 2340,
    "trace_id": "opentelemetry-trace-id",
    "retrieval_targets": [
      {"vector_space": "general", "embedding_model": "zhipu-embedding-2"}
    ],
    "collections_searched": ["general/zhipu-embedding-2"]
  }
}
```

### 3.2 Streaming Query (SSE)

```
POST /api/v1/query/stream
```

```
// SSE Events:

event: start
data: {"query_id": "uuid", "pipeline": "default-v3"}

event: retrieval
data: {"count": 50, "latency_ms": 120}

event: rerank
data: {"count": 5, "top_score": 0.94}

event: token
data: {"token": "Our", "index": 0}

event: token
data: {"token": " data", "index": 1}

event: source
data: {"title": "Data Retention Policy v3", "chunk_id": "uuid", "score": 0.94}

event: done
data: {"query_id": "uuid", "total_tokens": 156, "latency_ms": 2340}

event: error
data: {"code": "llm_timeout", "message": "LLM request timed out after 30s"}
```

### 3.3 Multi-Collection Retrieval Configuration

Query pipeline config can optionally restrict or configure cross-collection search:

```json
{
  "pipeline_config": {
    "retriever": {
      "fusion": {
        "method": "auto_weight",
        "final_k": 20
      }
    },
    "retrieval": {
      "targets": [
        { "vector_space": "general", "embedding_model": "zhipu-embedding-2", "weight": 1.0 }
      ],
      "cross_collection_fusion": {
        "method": "rrf",
        "k": 60
      }
    }
  }
}
```

Rules:
- `retrieval.targets` is optional. When omitted, all active ingestion pipeline targets are searched.
- Each target must match a `(vector_space, embedding_model)` combination defined by an active ingestion pipeline; unknown targets are skipped.
- `weight` scales the target's score during cross-collection fusion.

### 3.4 Query History

```
GET /api/v1/queries?tenant_id=uuid&user_id=uuid&cursor=xxx&limit=20
```

```json
// Response 200
{
  "items": [
    {
      "query_id": "uuid",
      "query_text": "What is our data retention policy?",
      "answer_snippet": "Our data retention policy requires...",
      "model_used": "deepseek-r1:8b",
      "latency_ms": 2340,
      "created_at": "ISO8601"
    }
  ],
  "next_cursor": "base64cursor"
}
```

### 3.5 Feedback

```
POST /api/v1/query/{query_id}/feedback
```

```json
// Request
{
  "feedback": "thumbs_up | thumbs_down",
  "comment": "Response was accurate and well-sourced"
}

// Response 200
{
  "query_id": "uuid",
  "feedback": "thumbs_up",
  "message": "Feedback recorded"
}
```

## 4. Management API (`management-api:8300`)

### 4.1 Model Registry

```
GET    /api/v1/models                          # List models for tenant
POST   /api/v1/models                          # Register model
GET    /api/v1/models/{model_id}               # Get model details
PUT    /api/v1/models/{model_id}               # Update model config
DELETE /api/v1/models/{model_id}               # Deactivate model
```

```json
// POST /api/v1/models
{
  "tenant_id": "uuid",
  "model_name": "deepseek-small",
  "model_type": "generation",
  "provider": "ollama",
  "model_id": "deepseek-r1:8b",
  "config": {
    "temperature": 0.7,
    "max_tokens": 4096,
    "context_window": 8192
  },
  "cost_per_1k": 0.0
}
```

### 4.2 Prompt Registry

```
GET    /api/v1/prompts                         # List prompts
POST   /api/v1/prompts                         # Create prompt
GET    /api/v1/prompts/{prompt_id}             # Get prompt
PUT    /api/v1/prompts/{prompt_id}             # Update (creates new version)
GET    /api/v1/prompts/{prompt_id}/versions    # List versions
```

```json
// POST /api/v1/prompts
{
  "tenant_id": "uuid",
  "prompt_name": "default-rag-system",
  "prompt_type": "system",
  "template": "You are an enterprise AI assistant. Answer questions based ONLY on the provided context. If the context does not contain the answer, say 'I cannot find this information in the available documents.'\n\nContext:\n{% for chunk in chunks %}\n---\n[{{ chunk.title }}, page {{ chunk.page_number }}]\n{{ chunk.content }}\n{% endfor %}\n\nUser Question: {{ query }}",
  "variables": ["chunks", "query"],
  "description": "Default RAG system prompt with context injection"
}
```

### 4.3 Pipeline Registry

Pipelines are split into two kinds:
- `ingestion` — parse → chunk → embed → index
- `query` — rewrite → retrieve → rerank → generate

```
GET    /api/v1/pipelines?pipeline_type=ingestion|query  # List pipelines
POST   /api/v1/pipelines                                # Create pipeline
GET    /api/v1/pipelines/{pipeline_id}                  # Get pipeline config
PUT    /api/v1/pipelines/{pipeline_id}                  # Update (new version)
DELETE /api/v1/pipelines/{pipeline_id}                  # Delete pipeline (all versions)
POST   /api/v1/pipelines/{pipeline_id}/rename           # Rename pipeline
POST   /api/v1/pipelines/{pipeline_id}/default          # Set as tenant default (per type)
GET    /api/v1/retrieval-targets                        # List searchable (vector_space, embedding_model) targets
```

```json
// POST /api/v1/pipelines — ingestion example
{
  "tenant_id": "uuid",
  "pipeline_name": "default-pipeline",
  "pipeline_type": "ingestion",
  "description": "Standard ingestion pipeline",
  "pipeline_config": {
    "vector_space": "general",
    "query_enabled": true,
    "ingestion": {
      "parser": { "type": "doc-parser" },
      "chunking": {
        "strategy": "element-aware",
        "chunk_size": 512,
        "overlap": 128
      },
      "embedding": {
        "model": "zhipu-embedding-2",
        "dimensions": 1024
      },
      "redaction": {
        "enabled": true,
        "entities": ["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD", "US_SSN"]
      }
    }
  }
}

// POST /api/v1/pipelines — query example
{
  "tenant_id": "uuid",
  "pipeline_name": "default-query",
  "pipeline_type": "query",
  "description": "Default query pipeline",
  "pipeline_config": {
    "rewriter": {
      "type": "default",
      "expand_acronyms": true,
      "max_sub_queries": 3
    },
    "retriever": {
      "type": "hybrid",
      "dense": { "top_k": 50, "similarity_threshold": 0.5 },
      "sparse": { "top_k": 50, "tsquery_expansion": true },
      "fusion": { "method": "auto_weight", "final_k": 20 }
    },
    "retrieval": {
      "targets": [
        { "vector_space": "general", "embedding_model": "zhipu-embedding-2", "weight": 1.0 }
      ],
      "cross_collection_fusion": { "method": "rrf", "k": 60 }
    },
    "reranker": { "model": "cross-encoder/ms-marco-MiniLM-L-6-v2", "top_k": 5 },
    "generator": {
      "model_name": "deepseek-standard",
      "prompt_name": "default-rag-system"
    }
  }
}
```

The seeded query pipelines are:
- `default-query` — auto-weight hybrid retrieval
- `keyword-query` — BM25-biased (`weighted_score` with low `alpha`)
- `semantic-query` — vector-biased (`weighted_score` with high `alpha`)

**Ingestion + retrieval control fields:**

| Field | Default | Purpose |
|-------|---------|---------|
| `pipeline_type` | — | `ingestion` or `query`. Each tenant has one default of each type. |
| `vector_space` | `"general"` | Logical vector space name; becomes part of the Qdrant collection name. Multiple data sources can share one vector space if they use the same embedding model. |
| `query_enabled` | `true` | When `false`, the `(vector_space, embedding_model)` produced by this ingestion pipeline is **not** auto-included in query retrieval targets. Use this for model canary / index rebuild scenarios. |

When `query_enabled` is omitted or `true`, the pipeline's target is automatically served. When `false`, it can still be queried explicitly via a query pipeline's `retrieval.targets` configuration (e.g. a canary query pipeline).

`GET /api/v1/retrieval-targets` returns all searchable targets derived from active ingestion pipelines. This is used by the Admin Portal to populate the query pipeline target picker.

### 4.4 Evaluation

```
POST   /api/v1/eval/run                        # Trigger eval run
GET    /api/v1/eval/runs                       # List past runs
GET    /api/v1/eval/runs/{run_id}              # Get run results
POST   /api/v1/eval/datasets                   # Upload eval dataset
```

```json
// POST /api/v1/eval/run
{
  "tenant_id": "uuid",
  "dataset_id": "uuid",
  "pipeline_id": "uuid",
  "description": "Baseline eval with default pipeline"
}

// Response 202
{
  "eval_run_id": "uuid",
  "status": "queued",
  "dataset_size": 50,
  "created_at": "ISO8601"
}
```

## 5. Error Response Format (RFC 7807)

```json
{
  "type": "https://ragpipeline.local/errors/authentication-failed",
  "title": "Authentication Failed",
  "status": 401,
  "detail": "JWT token expired at 2026-07-24T10:30:00Z",
  "instance": "/api/v1/query",
  "trace_id": "abc123"
}
```

Standard error types:
- `authentication-failed` (401)
- `authorization-denied` (403)
- `resource-not-found` (404)
- `validation-error` (422)
- `rate-limit-exceeded` (429)
- `ingestion-failed` (500)
- `llm-timeout` (504)
- `service-unavailable` (503)

## 6. Health & Meta

```
GET /api/v1/health
→ 200 {"status": "healthy", "services": {"postgres": "up", "qdrant": "up", "redpanda": "up", "litellm": "up"}}

GET /api/v1/health/ready
→ 200 (all dependencies reachable) or 503

GET /api/v1/info
→ {"version": "0.1.0", "build_sha": "abc123", "build_time": "ISO8601"}
```
