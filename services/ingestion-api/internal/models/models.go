package models

import (
	"time"

	"github.com/google/uuid"
)

// SourceRef identifies a document in its source system.
type SourceRef struct {
	Ref         string    `json:"ref"`
	Name        string    `json:"name"`
	ContentType string    `json:"content_type"`
	SizeBytes   int64     `json:"size_bytes"`
	ModifiedAt  time.Time `json:"modified_at"`
	Metadata    map[string]any `json:"metadata,omitempty"`
}

// RawDocument is a document as retrieved from a source connector.
type RawDocument struct {
	SourceRef
	Content []byte `json:"content"`
	DocID   uuid.UUID `json:"doc_id"`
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
