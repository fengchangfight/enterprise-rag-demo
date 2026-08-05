-- ============================================================
-- RAG Pipeline Core Schema
-- ============================================================

-- Tenants
CREATE TABLE IF NOT EXISTS tenants (
    id          UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    name        VARCHAR(128) NOT NULL UNIQUE,
    display_name VARCHAR(256),
    realm_id    VARCHAR(128),
    settings    JSONB DEFAULT '{}',
    is_active   BOOLEAN DEFAULT true,
    created_at  TIMESTAMPTZ DEFAULT now(),
    updated_at  TIMESTAMPTZ DEFAULT now()
);

-- Documents
CREATE TABLE IF NOT EXISTS documents (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    source_type     VARCHAR(32) NOT NULL,
    source_ref      TEXT,
    content_type    VARCHAR(128),
    title           TEXT,
    content_text    TEXT,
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
    CONSTRAINT chk_status CHECK (pipeline_status IN (
        'pending','normalizing','normalized','chunking','chunked',
        'embedding','embedded','indexing','indexed','failed'
    ))
);

CREATE INDEX IF NOT EXISTS idx_docs_tenant ON documents(tenant_id);
CREATE INDEX IF NOT EXISTS idx_docs_status ON documents(pipeline_status);
CREATE INDEX IF NOT EXISTS idx_docs_source ON documents(source_type);
CREATE INDEX IF NOT EXISTS idx_docs_classification ON documents(classification);
CREATE INDEX IF NOT EXISTS idx_docs_created ON documents(created_at DESC);

ALTER TABLE documents ADD COLUMN IF NOT EXISTS tsv tsvector
    GENERATED ALWAYS AS (
        setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
        setweight(to_tsvector('english', coalesce(content_text, '')), 'B')
    ) STORED;
CREATE INDEX IF NOT EXISTS idx_docs_fts ON documents USING GIN(tsv);

-- Structured elements from doc-parser (preserved for element-aware chunking).
-- NULL for legacy documents (chunker falls back to content_text).
ALTER TABLE documents ADD COLUMN IF NOT EXISTS content_elements JSONB;

-- Chunks
CREATE TABLE IF NOT EXISTS chunks (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    doc_id          UUID NOT NULL REFERENCES documents(id) ON DELETE CASCADE,
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    chunk_index     INTEGER NOT NULL,
    content         TEXT NOT NULL,
    token_count     INTEGER,
    embedding       double precision[],
    section_title   TEXT,
    section_level   INTEGER,
    page_number     INTEGER,
    chunk_type      VARCHAR(32) DEFAULT 'paragraph',
    classification  VARCHAR(32),
    acl_tags        JSONB DEFAULT '[]',
    metadata        JSONB DEFAULT '{}',
    created_at      TIMESTAMPTZ DEFAULT now(),
    CONSTRAINT chk_chunk_type CHECK (chunk_type IN (
        'paragraph','table','list','code','header','footer'
    ))
);

CREATE INDEX IF NOT EXISTS idx_chunks_doc ON chunks(doc_id);
CREATE INDEX IF NOT EXISTS idx_chunks_tenant ON chunks(tenant_id);

-- Content-hash dedup for incremental embedding (see chunker_worker)
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS content_hash VARCHAR(64);
CREATE INDEX IF NOT EXISTS idx_chunks_doc_hash ON chunks(doc_id, content_hash);

-- Vector space tracking: which Qdrant collection this chunk was indexed into.
-- vector_space is a logical grouping (e.g. 'general', 'email', 'teams');
-- embedding_model is the model name used to produce the embedding;
-- qdrant_collection is the actual collection name (tenant + vector_space + model + dim).
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS vector_space VARCHAR(64) DEFAULT 'general';
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS embedding_model VARCHAR(128);
ALTER TABLE chunks ADD COLUMN IF NOT EXISTS qdrant_collection VARCHAR(256);
CREATE INDEX IF NOT EXISTS idx_chunks_vector_space ON chunks(tenant_id, vector_space, embedding_model);
CREATE INDEX IF NOT EXISTS idx_chunks_qdrant_collection ON chunks(qdrant_collection);

-- Note: ANN search is done in Qdrant. PG stores embeddings for reference/audit only.

ALTER TABLE chunks ADD COLUMN IF NOT EXISTS tsv tsvector
    GENERATED ALWAYS AS (to_tsvector('english', content)) STORED;
CREATE INDEX IF NOT EXISTS idx_chunks_fts ON chunks USING GIN(tsv);

-- ACL pre-filter index: speeds up `acl_tags ?| $groups` and containment checks.
CREATE INDEX IF NOT EXISTS idx_chunks_acl_tags ON chunks USING GIN(acl_tags);

-- Ingestion Jobs
CREATE TABLE IF NOT EXISTS ingestion_jobs (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    source_type     VARCHAR(32) NOT NULL,
    source_config   JSONB NOT NULL,
    status          VARCHAR(32) DEFAULT 'queued',
    total_docs      INTEGER DEFAULT 0,
    processed_docs  INTEGER DEFAULT 0,
    failed_docs     INTEGER DEFAULT 0,
    started_at      TIMESTAMPTZ,
    completed_at    TIMESTAMPTZ,
    error_log       JSONB DEFAULT '[]',
    created_by      TEXT,
    created_at      TIMESTAMPTZ DEFAULT now(),
    CONSTRAINT chk_job_status CHECK (status IN (
        'queued','running','completed','failed','cancelled'
    ))
);

-- Data Sources
CREATE TABLE IF NOT EXISTS data_sources (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    source_type     VARCHAR(32) NOT NULL,
    name            VARCHAR(256) NOT NULL,
    config          JSONB NOT NULL,
    -- Optional per-instance ingestion pipeline override. If NULL, the source
    -- falls back to the source_type default binding (source_type_pipelines)
    -- and then to the tenant's default ingestion pipeline.
    pipeline_id     UUID REFERENCES pipeline_registry(id),
    schedule        VARCHAR(64),
    status          VARCHAR(32) DEFAULT 'active',
    last_run_at     TIMESTAMPTZ,
    last_run_status VARCHAR(32),
    created_at      TIMESTAMPTZ DEFAULT now(),
    updated_at      TIMESTAMPTZ DEFAULT now()
);

-- ============================================================
-- Registry Schema
-- ============================================================

-- Model Registry
CREATE TABLE IF NOT EXISTS model_registry (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    model_name      VARCHAR(128) NOT NULL,
    model_type      VARCHAR(32) NOT NULL,
    provider        VARCHAR(64) NOT NULL,
    model_id        VARCHAR(256) NOT NULL,
    config          JSONB DEFAULT '{}',
    cost_per_1k     DECIMAL(10,6),
    is_active       BOOLEAN DEFAULT true,
    created_at      TIMESTAMPTZ DEFAULT now(),
    UNIQUE(tenant_id, model_name)
);

-- Prompt Registry
CREATE TABLE IF NOT EXISTS prompt_registry (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    prompt_name     VARCHAR(128) NOT NULL,
    prompt_type     VARCHAR(32) NOT NULL,
    template        TEXT NOT NULL,
    variables       JSONB DEFAULT '[]',
    version         INTEGER DEFAULT 1,
    is_active       BOOLEAN DEFAULT true,
    created_at      TIMESTAMPTZ DEFAULT now(),
    updated_at      TIMESTAMPTZ DEFAULT now(),
    UNIQUE(tenant_id, prompt_name, version)
);

-- Pipeline Registry
-- A tenant may have both ingestion pipelines (parse → index) and query
-- pipelines (rewrite → generate). They share this table but are distinguished
-- by pipeline_type.
CREATE TABLE IF NOT EXISTS pipeline_registry (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    pipeline_name   VARCHAR(128) NOT NULL,
    pipeline_type   VARCHAR(32) NOT NULL DEFAULT 'ingestion',
    description     TEXT,
    pipeline_config JSONB NOT NULL,
    version         INTEGER DEFAULT 1,
    is_default      BOOLEAN DEFAULT false,
    is_active       BOOLEAN DEFAULT true,
    created_at      TIMESTAMPTZ DEFAULT now(),
    updated_at      TIMESTAMPTZ DEFAULT now(),
    UNIQUE(tenant_id, pipeline_name, version),
    CONSTRAINT chk_pipeline_type CHECK (pipeline_type IN ('ingestion', 'query'))
);

-- ============================================================
-- Audit Schema
-- ============================================================

CREATE TABLE IF NOT EXISTS audit_log (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID,
    user_id         UUID,
    event_type      VARCHAR(64) NOT NULL,
    resource_type   VARCHAR(32),
    resource_id     UUID,
    action          VARCHAR(32),
    details         JSONB DEFAULT '{}',
    ip_address      INET,
    user_agent      TEXT,
    duration_ms     INTEGER,
    status          VARCHAR(16) DEFAULT 'success',
    created_at      TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_audit_tenant ON audit_log(tenant_id);
CREATE INDEX IF NOT EXISTS idx_audit_user ON audit_log(user_id);
CREATE INDEX IF NOT EXISTS idx_audit_event ON audit_log(event_type);
CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_log(created_at DESC);

CREATE TABLE IF NOT EXISTS query_log (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL,
    user_id         UUID NOT NULL,
    query_text      TEXT NOT NULL,
    rewritten_query TEXT,
    pipeline_id     UUID,
    pipeline_version INTEGER,
    retrieved_chunks JSONB,
    reranked_chunks  JSONB,
    final_context   TEXT,
    generated_response TEXT,
    model_used      VARCHAR(128),
    prompt_version  INTEGER,
    token_count_prompt   INTEGER,
    token_count_completion INTEGER,
    latency_ms      INTEGER,
    pii_detected    BOOLEAN DEFAULT false,
    pii_entities    JSONB DEFAULT '[]',
    feedback        VARCHAR(16),
    created_at      TIMESTAMPTZ DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_query_tenant ON query_log(tenant_id);
CREATE INDEX IF NOT EXISTS idx_query_user ON query_log(user_id);
CREATE INDEX IF NOT EXISTS idx_query_created ON query_log(created_at DESC);

-- Evaluation Runs
CREATE TABLE IF NOT EXISTS eval_runs (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    dataset_id      UUID,
    pipeline_id     UUID,
    description     TEXT,
    status          VARCHAR(32) DEFAULT 'queued',
    metrics         JSONB DEFAULT '{}',
    per_question    JSONB DEFAULT '[]',
    latency_stats   JSONB DEFAULT '{}',
    config_snapshot JSONB DEFAULT '{}',
    started_at      TIMESTAMPTZ,
    completed_at    TIMESTAMPTZ,
    created_at      TIMESTAMPTZ DEFAULT now()
);

CREATE TABLE IF NOT EXISTS eval_datasets (
    id              UUID PRIMARY KEY DEFAULT uuid_generate_v4(),
    tenant_id       UUID NOT NULL REFERENCES tenants(id),
    name            VARCHAR(256) NOT NULL,
    description     TEXT,
    size            INTEGER DEFAULT 0,
    file_path       TEXT,
    metadata        JSONB DEFAULT '{}',
    created_at      TIMESTAMPTZ DEFAULT now()
);
