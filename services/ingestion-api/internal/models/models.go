package models

import (
	"encoding/json"
	"time"

	"github.com/google/uuid"
)

// SourceRef identifies a document in its source system.
type SourceRef struct {
	Ref         string         `json:"ref"`
	Name        string         `json:"name"`
	ContentType string         `json:"content_type"`
	SizeBytes   int64          `json:"size_bytes"`
	ModifiedAt  time.Time      `json:"modified_at"`
	Metadata    map[string]any `json:"metadata,omitempty"`
}

// RawDocument is a document as retrieved from a source connector.
type RawDocument struct {
	SourceRef
	Content  []byte    `json:"content"`
	DocID    uuid.UUID `json:"doc_id"`
	TenantID uuid.UUID `json:"tenant_id"`
}

// IngestionRequest is the API request to trigger ingestion.
type IngestionRequest struct {
	TenantID   uuid.UUID       `json:"tenant_id"`
	SourceID   *uuid.UUID      `json:"source_id,omitempty"`
	SourceType string          `json:"source_type,omitempty"`
	Mode       string          `json:"mode"`
	Document   *ManualDocument `json:"document,omitempty"`
	Metadata   map[string]any  `json:"metadata,omitempty"`
	Filter     map[string]any  `json:"filter,omitempty"`
}

// ManualDocument is a user-uploaded document.
type ManualDocument struct {
	ContentBase64 string `json:"content_base64"`
	ContentType   string `json:"content_type"`
	Filename      string `json:"filename"`
}

// DataSource is a row of the data_sources table.
type DataSource struct {
	ID             uuid.UUID       `json:"source_id"`
	TenantID       uuid.UUID       `json:"tenant_id"`
	SourceType     string          `json:"source_type"`
	Name           string          `json:"name"`
	Config         json.RawMessage `json:"config"`
	PipelineID     *uuid.UUID      `json:"pipeline_id,omitempty"`
	PipelineName   string          `json:"pipeline_name,omitempty"`
	Schedule       string          `json:"schedule,omitempty"`
	Status         string          `json:"status"`
	LastRunAt      *time.Time      `json:"last_run_at,omitempty"`
	LastRunStatus  string          `json:"last_run_status,omitempty"`
	CreatedAt      time.Time       `json:"created_at"`
	UpdatedAt      time.Time       `json:"updated_at"`
}

// JobError is one entry of ingestion_jobs.error_log.
type JobError struct {
	DocID string    `json:"doc_id,omitempty"`
	Stage string    `json:"stage"`
	Error string    `json:"error"`
	Time  time.Time `json:"time"`
}

// IngestionJob is a row of the ingestion_jobs table.
type IngestionJob struct {
	ID            uuid.UUID       `json:"ingestion_job_id"`
	TenantID      uuid.UUID       `json:"tenant_id"`
	SourceType    string          `json:"source_type"`
	SourceConfig  json.RawMessage `json:"source_config"`
	Status        string          `json:"status"`
	TotalDocs     int             `json:"total_docs"`
	ProcessedDocs int             `json:"processed_docs"`
	FailedDocs       int             `json:"failed_docs"`
	StartedAt        *time.Time      `json:"started_at,omitempty"`
	CompletedAt      *time.Time      `json:"completed_at,omitempty"`
	ErrorLog         json.RawMessage `json:"error_log"`
	PipelineSnapshot json.RawMessage `json:"pipeline_snapshot,omitempty"`
	CreatedBy        *string         `json:"created_by"`
	CreatedAt        time.Time       `json:"created_at"`
}

// Document is a row of the documents table (without content_text).
type Document struct {
	ID             uuid.UUID       `json:"doc_id"`
	TenantID       uuid.UUID       `json:"tenant_id"`
	SourceType     string          `json:"source_type"`
	SourceRef      string          `json:"source_ref,omitempty"`
	ContentType    string          `json:"content_type,omitempty"`
	Title          string          `json:"title,omitempty"`
	Language       string          `json:"language,omitempty"`
	FileSizeBytes  int64           `json:"file_size_bytes,omitempty"`
	Classification string          `json:"classification,omitempty"`
	Metadata       json.RawMessage `json:"metadata,omitempty"`
	ACL            json.RawMessage `json:"acl,omitempty"`
	PipelineStatus string          `json:"pipeline_status"`
	ErrorMessage   string          `json:"error_message,omitempty"`
	CreatedAt      time.Time       `json:"created_at"`
	UpdatedAt      time.Time       `json:"updated_at"`
	ChunksCount    int             `json:"chunks_count,omitempty"`
}
