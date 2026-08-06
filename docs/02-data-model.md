# 02 — Data Model

## 1. Unified Document Schema

This is the canonical document structure. Every connector normalizes to this.

```json
{
  "$schema": "https://ragpipeline.local/schemas/document-v1.json",
  "doc_id": "uuid",
  "tenant_id": "uuid",
  "source_type": "nextcloud | outline | minio | postgres | manual | webhook",
  "source_ref": "string — URI of original document",
  "ingestion_id": "uuid — batch/task identifier",
  "content_type": "text/plain | text/html | application/pdf | ...",
  "title": "string — extracted or user-provided title",
  "content_raw": "base64-encoded original bytes",
  "content_text": "string — full extracted plain text",
  "content_md": "string — optional markdown conversion",
  "language": "ISO 639-1 (auto-detected)",
  "chunks": [
    {
      "chunk_id": "uuid",
      "chunk_index": 0,
      "content": "chunk text (≤2048 chars)",
      "token_count": 512,
      "embedding": [0.12, -0.34, ...],
      "embedding_model": "zhipu-embedding-2",
      "metadata": {
        "section_title": "Overview",
        "section_level": 1,
        "page_number": 1,
        "chunk_type": "paragraph | table | list | code",
        "position": {"start_char": 0, "end_char": 2048}
      }
    }
  ],
  "metadata": {
    "author": "string",
    "created_at": "ISO8601",
    "modified_at": "ISO8601",
    "file_size_bytes": 102400,
    "page_count": 42,
    "language": "en",
    "classification": "public | internal | confidential | restricted",
    "tags": ["policy", "engineering", "onboarding"],
    "custom_fields": {}
  },
  "acl": {
    "owner_id": "user-uuid",
    "owner_dept": "engineering",
    "viewer_depts": ["engineering", "product"],
    "viewer_roles": ["manager", "director"],
    "editor_ids": ["user-uuid-2"],
    "public": false
  },
  "pipeline_status": "pending | normalizing | normalized | chunking | chunked | embedding | embedded | indexing | indexed | failed",
  "error_message": null,
  "created_at": "ISO8601",
  "updated_at": "ISO8601"
}
```

## 2. PostgreSQL Schema

### 2.1 Extensions

```sql
CREATE EXTENSION IF NOT EXISTS "uuid-ossp";
CREATE EXTENSION IF NOT EXISTS "pgvector";
CREATE EXTENSION IF NOT EXISTS "pg_trgm";     -- fuzzy text search
```

### 2.2 Core Tables

#### tenants

```sql
CREATE TABLE tenants (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    name        VARCHAR(128) NOT NULL UNIQUE,
    display_name VARCHAR(256),
    realm_id    VARCHAR(128),  -- Keycloak realm reference
    settings    JSONB DEFAULT '{}',
    is_active   BOOLEAN DEFAULT true,
    created_at  TIMESTAMPTZ DEFAULT now(),
    updated_at  TIMESTAMPTZ DEFAULT now()
);
```

#### documents

```sql
CREATE TABLE documents (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    source_type     VARCHAR(32) NOT NULL,
    source_ref      TEXT,
    content_type    VARCHAR(128),
    title           TEXT,
    content_text    TEXT,                  -- full extracted text (for keyword search)
    language        VARCHAR(8),
    file_size_bytes BIGINT,
    page_count      INTEGER,
    classification  VARCHAR(32) DEFAULT 'internal',
    owner_id        UUID,
    metadata        JSONB DEFAULT '{}',
    acl             JSONB DEFAULT '{}',
    pipeline_status VARCHAR(32) DEFAULT 'pending',
    error_message   TEXT,
    created_at      TIMESTAMPTZ DEFAULT now(),
    updated_at      TIMESTAMPTZ DEFAULT now(),
    -- Indexes
    CONSTRAINT chk_status CHECK (pipeline_status IN (
        'pending','normalizing','normalized','chunking','chunked',
        'embedding','embedded','indexing','indexed','failed'
    ))
);

CREATE INDEX idx_docs_tenant ON documents(tenant_id);
CREATE INDEX idx_docs_status ON documents(pipeline_status);
CREATE INDEX idx_docs_source ON documents(source_type);
CREATE INDEX idx_docs_classification ON documents(classification);
CREATE INDEX idx_docs_created ON documents(created_at DESC);

-- Full-text search index
ALTER TABLE documents ADD COLUMN tsv tsvector
    GENERATED ALWAYS AS (
        setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
        setweight(to_tsvector('english', coalesce(content_text, '')), 'B')
    ) STORED;
CREATE INDEX idx_docs_fts ON documents USING GIN(tsv);
```

#### chunks

```sql
CREATE TABLE chunks (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    doc_id          UUID NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    chunk_index     INTEGER NOT NULL,
    content         TEXT NOT NULL,
    token_count     INTEGER,
    embedding       vector(1024),          -- pgvector: same dim as Qdrant
    section_title   TEXT,
    section_level   INTEGER,
    page_number     INTEGER,
    chunk_type      VARCHAR(32) DEFAULT 'paragraph',
    classification  VARCHAR(32),
    acl_tags        JSONB DEFAULT '[]',
    metadata        JSONB DEFAULT '{}',
    created_at      TIMESTAMPTZ DEFAULT now(),
    -- Indexes
    CONSTRAINT chk_chunk_type CHECK (chunk_type IN (
        'paragraph','table','list','code','header','footer'
    ))
);

CREATE INDEX idx_chunks_doc ON chunks(doc_id);
CREATE INDEX idx_chunks_tenant ON chunks(tenant_id);

-- pgvector ANN index (for hybrid search)
CREATE INDEX idx_chunks_embedding ON chunks
    USING ivfflat (embedding vector_cosine_ops)
    WITH (lists = 100);

-- Full-text search
ALTER TABLE chunks ADD COLUMN tsv tsvector
    GENERATED ALWAYS AS (to_tsvector('english', content)) STORED;
CREATE INDEX idx_chunks_fts ON chunks USING GIN(tsv);

-- ACL pre-filter index (supports `acl_tags ?| $groups`)
CREATE INDEX idx_chunks_acl_tags ON chunks USING GIN(acl_tags);
```

#### ingestion_jobs

```sql
CREATE TABLE ingestion_jobs (
    id                UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id         UUID NOT NULL REFERENCES tenants(id),
    source_type       VARCHAR(32) NOT NULL,
    source_config     JSONB NOT NULL,        -- connector-specific config
    pipeline_snapshot JSONB,                 -- resolved pipeline config at crawl time
    status            VARCHAR(32) DEFAULT 'queued',
    total_docs      INTEGER DEFAULT 0,
    processed_docs  INTEGER DEFAULT 0,
    failed_docs     INTEGER DEFAULT 0,
    started_at      TIMESTAMPTZ,
    completed_at    TIMESTAMPTZ,
    error_log       JSONB DEFAULT '[]',
    created_by      UUID,
    created_at      TIMESTAMPTZ DEFAULT now(),
    CONSTRAINT chk_job_status CHECK (status IN (
        'queued','running','completed','failed','cancelled'
    ))
);
```

### 2.3 Registry Tables

#### model_registry

```sql
CREATE TABLE model_registry (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    model_name      VARCHAR(128) NOT NULL,
    model_type      VARCHAR(32) NOT NULL,  -- 'embedding', 'generation', 'reranker'
    provider        VARCHAR(64) NOT NULL,  -- 'ollama', 'openai', 'sentence-transformers'
    model_id        VARCHAR(256) NOT NULL, -- provider-specific model identifier
    config          JSONB DEFAULT '{}',     -- temperature, max_tokens, etc.
    cost_per_1k     DECIMAL(10,6),          -- for cost tracking
    is_active       BOOLEAN DEFAULT true,
    created_at      TIMESTAMPTZ DEFAULT now(),
    UNIQUE(tenant_id, model_name)
);
```

#### prompt_registry

```sql
CREATE TABLE prompt_registry (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    prompt_name     VARCHAR(128) NOT NULL,
    prompt_type     VARCHAR(32) NOT NULL,  -- 'system', 'user', 'few_shot'
    template        TEXT NOT NULL,          -- Jinja2 template
    variables       JSONB DEFAULT '[]',     -- expected template variables
    version         INTEGER DEFAULT 1,
    is_active       BOOLEAN DEFAULT true,
    created_at      TIMESTAMPTZ DEFAULT now(),
    updated_at      TIMESTAMPTZ DEFAULT now(),
    UNIQUE(tenant_id, prompt_name, version)
);
```

#### pipeline_registry

```sql
CREATE TABLE pipeline_registry (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    pipeline_name   VARCHAR(128) NOT NULL,
    pipeline_type   VARCHAR(32) NOT NULL DEFAULT 'ingestion',  -- 'ingestion' | 'query'
    description     TEXT,
    pipeline_config JSONB NOT NULL,         -- full pipeline definition
    -- Example config:
    -- {
    --   "rewriter": {"type": "default", "expand_acronyms": true},
    --   "retriever": {"type": "hybrid", "top_k_dense": 50, "top_k_sparse": 50, "final_k": 20},
    --   "reranker": {"model": "ms-marco-MiniLM-L-6-v2", "top_k": 5},
    --   "generator": {"model": "deepseek-r1:8b", "prompt_id": "uuid", "temperature": 0.3}
    -- }
    is_default      BOOLEAN DEFAULT false,
    is_active       BOOLEAN DEFAULT true,
    created_at      TIMESTAMPTZ DEFAULT now(),
    updated_at      TIMESTAMPTZ DEFAULT now(),
    UNIQUE(tenant_id, pipeline_name)
);
```

Pipelines are single-row-per-name: editing a pipeline updates the row in place, so data sources bound to it keep the same `pipeline_id`. Reproducibility is achieved by snapshotting the resolved pipeline config on each `ingestion_jobs` row at crawl time.

### 2.4 Audit & Observability

#### audit_log

```sql
CREATE TABLE audit_log (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID,
    user_id         UUID,
    event_type      VARCHAR(64) NOT NULL,   -- 'query', 'ingest', 'acl_denied', 'pii_detected'
    resource_type   VARCHAR(32),            -- 'document', 'chunk', 'pipeline'
    resource_id     UUID,
    action          VARCHAR(32),            -- 'create', 'read', 'update', 'delete'
    details         JSONB DEFAULT '{}',
    ip_address      INET,
    user_agent      TEXT,
    duration_ms     INTEGER,
    status          VARCHAR(16) DEFAULT 'success',
    created_at      TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX idx_audit_tenant ON audit_log(tenant_id);
CREATE INDEX idx_audit_user ON audit_log(user_id);
CREATE INDEX idx_audit_event ON audit_log(event_type);
CREATE INDEX idx_audit_created ON audit_log(created_at DESC);

-- Partition by month in production
```

#### query_log

```sql
CREATE TABLE query_log (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL,
    user_id         UUID NOT NULL,
    query_text      TEXT NOT NULL,
    rewritten_query TEXT,
    pipeline_id     UUID,
    retrieved_chunks JSONB,                 -- [{chunk_id, score, source}]
    reranked_chunks  JSONB,
    final_context   TEXT,                   -- concatenated context sent to LLM
    generated_response TEXT,
    model_used      VARCHAR(128),
    prompt_version  INTEGER,
    token_count_prompt   INTEGER,
    token_count_completion INTEGER,
    latency_ms      INTEGER,
    pii_detected    BOOLEAN DEFAULT false,
    pii_entities    JSONB DEFAULT '[]',
    feedback        VARCHAR(16),            -- 'thumbs_up', 'thumbs_down', null
    created_at      TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX idx_query_tenant ON query_log(tenant_id);
CREATE INDEX idx_query_user ON query_log(user_id);
CREATE INDEX idx_query_created ON query_log(created_at DESC);
```

### 2.5 Qdrant Collection Schema

```python
# Per-tenant collection: "rag_{tenant_id}_{vector_space}_{model}_{dim}"
# Vector config:
{
    "size": 1024,
    "distance": "Cosine"
}

# Payload schema (per point):
{
    "doc_id": "uuid",
    "chunk_id": "uuid",
    "tenant_id": "uuid",
    "content": "chunk text...",
    "title": "document title",
    "section_title": "section name",
    "page_number": 1,
    "chunk_index": 0,
    "classification": "internal",
    "acl_tags": ["engineering", "legal"],
    "source_type": "outline",
    "source_ref": "7d63c37d-87fb-420b-b637-35e846114157",
    "created_at": "ISO8601"
}

# Payload indexes (for filtering):
# - classification (keyword)
# - acl_tags (keyword array)
# - source_type (keyword)
# - section_title (text, for full-text within Qdrant)
```

## 3. Redpanda Message Schemas

### raw.documents

```json
{
  "event_id": "uuid",
  "event_type": "raw_document_ingested",
  "tenant_id": "uuid",
  "ingestion_job_id": "uuid",
  "timestamp": "ISO8601",
  "payload": {
    "doc_id": "uuid",
    "source_type": "minio",
    "source_ref": "s3://bucket/doc.pdf",
    "content_raw_base64": "...",
    "content_type": "application/pdf",
    "metadata": {}
  }
}
```

### normalized.documents

```json
{
  "event_id": "uuid",
  "event_type": "document_normalized",
  "tenant_id": "uuid",
  "ingestion_job_id": "uuid",
  "timestamp": "ISO8601",
  "payload": {
    "doc_id": "uuid",
    "source_type": "nextcloud | wiki | gitea | sec_filing",
    "source_ref": "URI of original document",
    "title": "extracted title",
    "language": "en",
    "classification": "internal",
    "pii_scan": {
      "scanned": true,
      "classification": "internal",
      "redacted": true,
      "entities_found": 3,
      "redactions_count": 5,
      "entity_types": ["PERSON", "EMAIL_ADDRESS"]
    }
  }
}
```
> **Reference only** — message size <1KB. Parsed text stored in `documents.content_text`.
> Downstream workers read from PG, chunk, and publish chunk references (IDs only, not content).
> Content never travels through Redpanda. Redpanda carries metadata + control flow only.

### chunked.text

```json
{
  "event_id": "uuid",
  "event_type": "document_chunked",
  "tenant_id": "uuid",
  "ingestion_job_id": "uuid",
  "doc_id": "uuid",
  "timestamp": "ISO8601",
  "chunks": [
    {
      "chunk_id": "uuid",
      "chunk_index": 0,
      "token_count": 512
    }
  ]
}
```
> **Reference only** — chunk IDs + metadata. Chunk content stored in `chunks.content`.
> Embedding worker reads chunks from PG by IDs, embeds, stores vectors back.

### embeddings.events

```json
{
  "event_id": "uuid",
  "event_type": "chunks_embedded",
  "tenant_id": "uuid",
  "ingestion_job_id": "uuid",
  "timestamp": "ISO8601",
  "embedding_model": "zhipu-embedding-2",
  "payload": {
    "doc_id": "uuid",
    "chunks": [
      {
        "chunk_id": "uuid",
        "chunk_index": 0,
        "content": "chunk text...",
        "embedding": [0.12, -0.34, ...],
        "metadata": {}
      }
    ]
  }
}
```

### indexing.events

```json
{
  "event_id": "uuid",
  "event_type": "chunks_indexed",
  "tenant_id": "uuid",
  "ingestion_job_id": "uuid",
  "timestamp": "ISO8601",
  "payload": {
    "doc_id": "uuid",
    "status": "indexed",
    "qdrant_points": 42,
    "pg_chunks": 42
  }
}
```

### audit.events

```json
{
  "event_id": "uuid",
  "event_type": "query_executed | acl_denied | pii_detected | pii_redacted_ingest | document_ingested",
  "tenant_id": "uuid",
  "user_id": "uuid",
  "timestamp": "ISO8601",
  "payload": {
    "action": "query",
    "resource": "document",
    "resource_id": "uuid",
    "details": {},
    "status": "success | denied | error",
    "latency_ms": 1234
  }
}
```
