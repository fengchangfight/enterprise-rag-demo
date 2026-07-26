package common

import (
	"encoding/json"
	"time"

	"github.com/google/uuid"
)

// Document is the unified document schema shared across all services.
type Document struct {
	DocID          uuid.UUID              `json:"doc_id"`
	TenantID       uuid.UUID              `json:"tenant_id"`
	SourceType     string                 `json:"source_type"`
	SourceRef      string                 `json:"source_ref"`
	IngestionID    *uuid.UUID             `json:"ingestion_id,omitempty"`
	ContentType    string                 `json:"content_type"`
	Title          string                 `json:"title"`
	ContentRaw     string                 `json:"content_raw,omitempty"` // base64
	ContentText    string                 `json:"content_text"`
	ContentMD      string                 `json:"content_md,omitempty"`
	Language       string                 `json:"language"`
	Chunks         []Chunk                `json:"chunks,omitempty"`
	Metadata       DocumentMetadata       `json:"metadata"`
	ACL            ACL                    `json:"acl"`
	PipelineStatus string                 `json:"pipeline_status"`
	ErrorMessage   string                 `json:"error_message,omitempty"`
	CreatedAt      time.Time              `json:"created_at"`
	UpdatedAt      time.Time              `json:"updated_at"`
}

// ACL defines access control for a document.
type ACL struct {
	OwnerID     *uuid.UUID `json:"owner_id,omitempty"`
	OwnerDept   string     `json:"owner_dept,omitempty"`
	ViewerDepts []string   `json:"viewer_depts,omitempty"`
	ViewerRoles []string   `json:"viewer_roles,omitempty"`
	EditorIDs   []uuid.UUID `json:"editor_ids,omitempty"`
	Public      bool       `json:"public"`
}

// DocumentMetadata holds extracted document metadata.
type DocumentMetadata struct {
	Author        string            `json:"author,omitempty"`
	CreatedAt     *time.Time        `json:"created_at,omitempty"`
	ModifiedAt    *time.Time        `json:"modified_at,omitempty"`
	FileSizeBytes int64             `json:"file_size_bytes,omitempty"`
	PageCount     int               `json:"page_count,omitempty"`
	Language      string            `json:"language"`
	Classification string           `json:"classification"`
	Tags          []string          `json:"tags,omitempty"`
	CustomFields  map[string]any    `json:"custom_fields,omitempty"`
}

// Chunk represents a text chunk with its embedding.
type Chunk struct {
	ChunkID        uuid.UUID       `json:"chunk_id"`
	ChunkIndex     int             `json:"chunk_index"`
	Content        string          `json:"content"`
	TokenCount     int             `json:"token_count"`
	Embedding      []float64       `json:"embedding,omitempty"`
	EmbeddingModel string          `json:"embedding_model,omitempty"`
	Metadata       ChunkMetadata   `json:"metadata"`
}

// ChunkMetadata holds chunk-level metadata.
type ChunkMetadata struct {
	SectionTitle string `json:"section_title,omitempty"`
	SectionLevel int    `json:"section_level"`
	PageNumber   int    `json:"page_number,omitempty"`
	ChunkType    string `json:"chunk_type"`
	Position     map[string]int `json:"position,omitempty"`
}

// IngestionJob represents an ingestion task.
type IngestionJob struct {
	ID            uuid.UUID       `json:"id"`
	TenantID      uuid.UUID       `json:"tenant_id"`
	SourceType    string          `json:"source_type"`
	SourceConfig  json.RawMessage `json:"source_config"`
	Status        string          `json:"status"`
	TotalDocs     int             `json:"total_docs"`
	ProcessedDocs int             `json:"processed_docs"`
	FailedDocs    int             `json:"failed_docs"`
	StartedAt     *time.Time      `json:"started_at,omitempty"`
	CompletedAt   *time.Time      `json:"completed_at,omitempty"`
	ErrorLog      []map[string]any `json:"error_log,omitempty"`
	CreatedBy     *uuid.UUID      `json:"created_by,omitempty"`
	CreatedAt     time.Time       `json:"created_at"`
}

// DataSource represents a registered data source.
type DataSource struct {
	ID          uuid.UUID       `json:"id"`
	TenantID    uuid.UUID       `json:"tenant_id"`
	SourceType  string          `json:"source_type"`
	Name        string          `json:"name"`
	Config      json.RawMessage `json:"config"`
	Schedule    string          `json:"schedule,omitempty"`
	Status      string          `json:"status"`
	LastRunAt   *time.Time      `json:"last_run_at,omitempty"`
	LastRunStatus string        `json:"last_run_status,omitempty"`
	CreatedAt   time.Time       `json:"created_at"`
	UpdatedAt   time.Time       `json:"updated_at"`
}

// PipelineConfig defines a RAG pipeline configuration.
type PipelineConfig struct {
	Rewriter  RewriterConfig  `json:"rewriter"`
	Retriever RetrieverConfig `json:"retriever"`
	Reranker  RerankerConfig  `json:"reranker"`
	Generator *GeneratorConfig `json:"generator,omitempty"`
	Redaction RedactionConfig `json:"redaction"`
}

// RewriterConfig configures query rewriting.
type RewriterConfig struct {
	Type            string `json:"type"`
	ExpandAcronyms  bool   `json:"expand_acronyms"`
	MaxSubQueries   int    `json:"max_sub_queries"`
}

// RetrieverConfig configures the retriever.
type RetrieverConfig struct {
	Type   string               `json:"type"`
	Dense  DenseRetrieverConfig `json:"dense"`
	Sparse SparseRetrieverConfig `json:"sparse"`
	Fusion FusionConfig         `json:"fusion"`
}

// DenseRetrieverConfig for vector search.
type DenseRetrieverConfig struct {
	TopK                 int     `json:"top_k"`
	SimilarityThreshold  float64 `json:"similarity_threshold"`
}

// SparseRetrieverConfig for keyword search.
type SparseRetrieverConfig struct {
	TopK              int  `json:"top_k"`
	TSQueryExpansion  bool `json:"tsquery_expansion"`
}

// FusionConfig for combining dense and sparse results.
type FusionConfig struct {
	Method  string `json:"method"`
	K       int    `json:"k"`
	FinalK  int    `json:"final_k"`
}

// RerankerConfig configures the reranker.
type RerankerConfig struct {
	Model string `json:"model"`
	TopK  int    `json:"top_k"`
}

// GeneratorConfig configures the LLM generator.
type GeneratorConfig struct {
	ModelName          string             `json:"model_name"`
	PromptName         string             `json:"prompt_name"`
	Temperature        float64            `json:"temperature"`
	MaxTokens          int                `json:"max_tokens"`
	FallbackModel      string             `json:"fallback_model,omitempty"`
	FallbackConditions FallbackConditions `json:"fallback_conditions"`
}

// FallbackConditions defines when to fall back to another model.
type FallbackConditions struct {
	MaxLatencyMs int `json:"max_latency_ms"`
	MaxRetries   int `json:"max_retries"`
}

// RedactionConfig configures PII redaction.
type RedactionConfig struct {
	Enabled              bool     `json:"enabled"`
	PresidioAnalyzerURL  string   `json:"presidio_analyzer_url"`
	PresidioAnonymizerURL string  `json:"presidio_anonymizer_url"`
	Entities             []string `json:"entities"`
}

// Event envelope for Redpanda messages.
type Event struct {
	EventID   uuid.UUID `json:"event_id"`
	EventType string    `json:"event_type"`
	TenantID  uuid.UUID `json:"tenant_id"`
	Timestamp time.Time `json:"timestamp"`
	Payload   any       `json:"payload"`
}
