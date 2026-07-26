"""
Unified Pydantic schemas for RAG Pipeline.
Shared across all Python services: workers, query-api, embedding-service.
"""

from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from pydantic import BaseModel, Field


# --- Document Schemas ---

class ACL(BaseModel):
    owner_id: UUID | None = None
    owner_dept: str | None = None
    viewer_depts: list[str] = Field(default_factory=list)
    viewer_roles: list[str] = Field(default_factory=list)
    editor_ids: list[UUID] = Field(default_factory=list)
    public: bool = False


class DocumentMetadata(BaseModel):
    author: str | None = None
    created_at: datetime | None = None
    modified_at: datetime | None = None
    file_size_bytes: int | None = None
    page_count: int | None = None
    language: str = "en"
    classification: str = "internal"
    tags: list[str] = Field(default_factory=list)
    custom_fields: dict[str, Any] = Field(default_factory=dict)


class ChunkMetadata(BaseModel):
    section_title: str | None = None
    section_level: int = 1
    page_number: int | None = None
    chunk_type: str = "paragraph"
    position: dict[str, int] = Field(default_factory=dict)


class Chunk(BaseModel):
    chunk_id: UUID = Field(default_factory=uuid4)
    chunk_index: int
    content: str
    token_count: int = 0
    embedding: list[float] | None = None
    embedding_model: str | None = None
    metadata: ChunkMetadata = Field(default_factory=ChunkMetadata)


class Document(BaseModel):
    doc_id: UUID = Field(default_factory=uuid4)
    tenant_id: UUID
    source_type: str  # "minio" | "postgres" | "manual" | "webhook"
    source_ref: str
    ingestion_id: UUID | None = None
    content_type: str = "text/plain"
    title: str = ""
    content_raw: str | None = None  # base64
    content_text: str = ""
    content_md: str | None = None
    language: str = "en"
    chunks: list[Chunk] = Field(default_factory=list)
    metadata: DocumentMetadata = Field(default_factory=DocumentMetadata)
    acl: ACL = Field(default_factory=ACL)
    pipeline_status: str = "pending"
    error_message: str | None = None
    created_at: datetime = Field(default_factory=datetime.utcnow)
    updated_at: datetime = Field(default_factory=datetime.utcnow)


# --- Redpanda Message Schemas ---

class RawDocumentEvent(BaseModel):
    event_id: UUID = Field(default_factory=uuid4)
    event_type: str = "raw_document_ingested"
    tenant_id: UUID
    ingestion_job_id: UUID | None = None
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    payload: Document


class NormalizedDocumentEvent(BaseModel):
    event_id: UUID = Field(default_factory=uuid4)
    event_type: str = "document_normalized"
    tenant_id: UUID
    ingestion_job_id: UUID | None = None
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    payload: Document


class ChunkedTextEvent(BaseModel):
    event_id: UUID = Field(default_factory=uuid4)
    event_type: str = "document_chunked"
    tenant_id: UUID
    ingestion_job_id: UUID | None = None
    doc_id: UUID
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    chunks: list[Chunk]


class EmbeddedChunksEvent(BaseModel):
    event_id: UUID = Field(default_factory=uuid4)
    event_type: str = "chunks_embedded"
    tenant_id: UUID
    ingestion_job_id: UUID | None = None
    doc_id: UUID
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    embedding_model: str
    chunks: list[Chunk]


class IndexedEvent(BaseModel):
    event_id: UUID = Field(default_factory=uuid4)
    event_type: str = "chunks_indexed"
    tenant_id: UUID
    ingestion_job_id: UUID | None = None
    doc_id: UUID
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    status: str
    qdrant_points: int
    pg_chunks: int


class AuditEvent(BaseModel):
    event_id: UUID = Field(default_factory=uuid4)
    event_type: str
    tenant_id: UUID | None = None
    user_id: UUID | None = None
    timestamp: datetime = Field(default_factory=datetime.utcnow)
    payload: dict[str, Any] = Field(default_factory=dict)


# --- Pipeline Config Schemas ---

class RewriterConfig(BaseModel):
    type: str = "default"
    expand_acronyms: bool = True
    max_sub_queries: int = 3


class DenseRetrieverConfig(BaseModel):
    top_k: int = 50
    similarity_threshold: float = 0.5


class SparseRetrieverConfig(BaseModel):
    top_k: int = 50
    tsquery_expansion: bool = True


class FusionConfig(BaseModel):
    method: str = "reciprocal_rank_fusion"
    k: int = 60
    final_k: int = 20


class RetrieverConfig(BaseModel):
    type: str = "hybrid"
    dense: DenseRetrieverConfig = Field(default_factory=DenseRetrieverConfig)
    sparse: SparseRetrieverConfig = Field(default_factory=SparseRetrieverConfig)
    fusion: FusionConfig = Field(default_factory=FusionConfig)


class RerankerConfig(BaseModel):
    model: str = "cross-encoder/ms-marco-MiniLM-L-6-v2"
    top_k: int = 5


class FallbackConditions(BaseModel):
    max_latency_ms: int = 30000
    max_retries: int = 2


class GeneratorConfig(BaseModel):
    model_name: str = "deepseek-small"
    prompt_name: str = "default-rag-system"
    temperature: float = 0.3
    max_tokens: int = 4096
    fallback_model: str | None = None
    fallback_conditions: FallbackConditions = Field(default_factory=FallbackConditions)


class RedactionConfig(BaseModel):
    enabled: bool = True
    presidio_analyzer_url: str = "http://presidio-analyzer:3000"
    presidio_anonymizer_url: str = "http://presidio-anonymizer:3000"
    entities: list[str] = Field(
        default_factory=lambda: [
            "PERSON",
            "EMAIL_ADDRESS",
            "PHONE_NUMBER",
            "CREDIT_CARD",
            "US_SSN",
        ]
    )


class PipelineConfig(BaseModel):
    rewriter: RewriterConfig = Field(default_factory=RewriterConfig)
    retriever: RetrieverConfig = Field(default_factory=RetrieverConfig)
    reranker: RerankerConfig = Field(default_factory=RerankerConfig)
    generator: GeneratorConfig | None = None
    redaction: RedactionConfig = Field(default_factory=RedactionConfig)


# --- API Schemas ---

class QueryFilters(BaseModel):
    classification: list[str] | None = None
    source_type: list[str] | None = None
    date_range: dict[str, str] | None = None


class QueryRequest(BaseModel):
    tenant_id: UUID
    query: str
    pipeline_id: UUID | None = None
    params: dict[str, Any] = Field(default_factory=dict)
    filters: QueryFilters = Field(default_factory=QueryFilters)
    stream: bool = False


class SourceDocument(BaseModel):
    chunk_id: UUID
    doc_id: UUID
    title: str
    content_snippet: str
    relevance_score: float
    page_number: int | None = None


class QueryResponse(BaseModel):
    query_id: UUID
    answer: str
    sources: list[SourceDocument] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class IngestionRequest(BaseModel):
    tenant_id: UUID
    source_id: UUID | None = None
    source_type: str | None = None
    mode: str = "full"  # "full" | "incremental"
    document: dict[str, Any] | None = None  # For manual upload
    metadata: dict[str, Any] = Field(default_factory=dict)
    filter: dict[str, Any] = Field(default_factory=dict)


class IngestionJobStatus(BaseModel):
    ingestion_job_id: UUID
    status: str
    total_docs: int = 0
    processed_docs: int = 0
    failed_docs: int = 0
    errors: list[dict[str, Any]] = Field(default_factory=list)
    started_at: datetime | None = None
    estimated_completion: datetime | None = None
