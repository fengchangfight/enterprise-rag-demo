package store

import (
	"context"
	"encoding/json"
	"errors"
	"time"

	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/ragpipeline/management-api/internal/catalog"
)

// ErrPipelineNotFound is returned when a binding references a pipeline that
// does not exist (or is inactive) for the tenant.
var ErrPipelineNotFound = errors.New("pipeline not found or inactive")

// Binding is a source_type -> pipeline assignment with the number of
// data_sources instances of that type.
type Binding struct {
	TenantID     uuid.UUID `json:"tenant_id"`
	SourceType   string    `json:"source_type"`
	PipelineName string    `json:"pipeline_name"`
	SourceCount  int       `json:"source_count"`
	UpdatedAt    time.Time `json:"updated_at"`
}

// ListBindings returns all source-type bindings of a tenant, each annotated
// with how many data_sources rows use that source_type.
func (s *Store) ListBindings(ctx context.Context, tenantID string) ([]Binding, error) {
	rows, err := s.Pool.Query(ctx,
		`SELECT b.tenant_id, b.source_type, b.pipeline_name, b.updated_at,
			(SELECT count(*) FROM data_sources d
			  WHERE d.tenant_id = b.tenant_id AND d.source_type = b.source_type) AS source_count
		 FROM source_type_pipelines b
		 WHERE b.tenant_id = $1
		 ORDER BY b.source_type`, tenantID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	items := make([]Binding, 0)
	for rows.Next() {
		var b Binding
		if err := rows.Scan(&b.TenantID, &b.SourceType, &b.PipelineName, &b.UpdatedAt, &b.SourceCount); err != nil {
			return nil, err
		}
		items = append(items, b)
	}
	return items, rows.Err()
}

// PipelineTypeByName returns the pipeline_type of the latest active version of
// a pipeline, or "" if none exists.
func (s *Store) PipelineTypeByName(ctx context.Context, tenantID, pipelineName string) (string, error) {
	var pt string
	err := s.Pool.QueryRow(ctx,
		`SELECT pipeline_type FROM pipeline_registry
		 WHERE tenant_id = $1 AND pipeline_name = $2 AND is_active
		 ORDER BY version DESC LIMIT 1`,
		tenantID, pipelineName).Scan(&pt)
	if errors.Is(err, pgx.ErrNoRows) {
		return "", nil
	}
	return pt, err
}

// UpsertBinding assigns a pipeline to a source type. The pipeline must exist
// and be active for the tenant, otherwise ErrPipelineNotFound is returned.
func (s *Store) UpsertBinding(ctx context.Context, tenantID, sourceType, pipelineName string) error {
	var exists bool
	err := s.Pool.QueryRow(ctx,
		`SELECT EXISTS(SELECT 1 FROM pipeline_registry
			WHERE tenant_id = $1 AND pipeline_name = $2 AND is_active)`,
		tenantID, pipelineName).Scan(&exists)
	if err != nil {
		return err
	}
	if !exists {
		return ErrPipelineNotFound
	}

	_, err = s.Pool.Exec(ctx,
		`INSERT INTO source_type_pipelines (tenant_id, source_type, pipeline_name)
		 VALUES ($1, $2, $3)
		 ON CONFLICT (tenant_id, source_type)
		 DO UPDATE SET pipeline_name = EXCLUDED.pipeline_name, updated_at = now()`,
		tenantID, sourceType, pipelineName)
	return err
}

// RetrievalTarget is one searchable (vector_space, embedding_model) pair.
type RetrievalTarget struct {
	VectorSpace   string `json:"vector_space"`
	EmbeddingModel string `json:"embedding_model"`
	QueryEnabled  bool   `json:"query_enabled"`
}

// ListRetrievalTargets returns all (vector_space, embedding_model) combinations
// from active ingestion pipelines for the tenant.
func (s *Store) ListRetrievalTargets(ctx context.Context, tenantID string) ([]RetrievalTarget, error) {
	rows, err := s.Pool.Query(ctx,
		`SELECT DISTINCT
			COALESCE(pipeline_config->>'vector_space', 'general') AS vector_space,
			pipeline_config->'ingestion'->'embedding'->>'model' AS embedding_model,
			COALESCE(pipeline_config->>'query_enabled', 'true') = 'true' AS query_enabled
		 FROM pipeline_registry
		 WHERE tenant_id = $1
		   AND is_active = true
		   AND pipeline_type = 'ingestion'
		   AND pipeline_config->'ingestion'->'embedding'->>'model' IS NOT NULL`,
		tenantID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	items := make([]RetrievalTarget, 0)
	for rows.Next() {
		var t RetrievalTarget
		if err := rows.Scan(&t.VectorSpace, &t.EmbeddingModel, &t.QueryEnabled); err != nil {
			return nil, err
		}
		items = append(items, t)
	}
	return items, rows.Err()
}

// DeleteBinding removes a source-type binding (the type falls back to the
// tenant default pipeline). Reports whether a row was actually deleted.
func (s *Store) DeleteBinding(ctx context.Context, tenantID, sourceType string) (bool, error) {
	tag, err := s.Pool.Exec(ctx,
		`DELETE FROM source_type_pipelines WHERE tenant_id = $1 AND source_type = $2`,
		tenantID, sourceType)
	if err != nil {
		return false, err
	}
	return tag.RowsAffected() > 0, nil
}

// PromptItem is the latest active version of a prompt_registry entry.
type PromptItem struct {
	ID         uuid.UUID       `json:"id"`
	TenantID   uuid.UUID       `json:"tenant_id"`
	PromptName string          `json:"prompt_name"`
	PromptType string          `json:"prompt_type"`
	Template   string          `json:"template"`
	Variables  json.RawMessage `json:"variables"`
	Version    int             `json:"version"`
	CreatedAt  time.Time       `json:"created_at"`
	UpdatedAt  time.Time       `json:"updated_at"`
}

// ListPrompts returns the latest active version of each prompt of a tenant.
func (s *Store) ListPrompts(ctx context.Context, tenantID string) ([]PromptItem, error) {
	rows, err := s.Pool.Query(ctx,
		`SELECT DISTINCT ON (prompt_name)
			id, tenant_id, prompt_name, prompt_type, template, variables, version, created_at, updated_at
		 FROM prompt_registry
		 WHERE tenant_id = $1 AND is_active
		 ORDER BY prompt_name, version DESC`, tenantID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	items := make([]PromptItem, 0)
	for rows.Next() {
		var p PromptItem
		if err := rows.Scan(&p.ID, &p.TenantID, &p.PromptName, &p.PromptType,
			&p.Template, &p.Variables, &p.Version, &p.CreatedAt, &p.UpdatedAt); err != nil {
			return nil, err
		}
		items = append(items, p)
	}
	return items, rows.Err()
}

// ListCatalogModels returns active models in the compact shape the module
// catalog endpoint exposes.
func (s *Store) ListCatalogModels(ctx context.Context, tenantID string) ([]catalog.ModelRow, error) {
	rows, err := s.Pool.Query(ctx,
		`SELECT model_name, model_type, provider, model_id
		 FROM model_registry
		 WHERE tenant_id = $1 AND is_active
		 ORDER BY created_at`, tenantID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	items := make([]catalog.ModelRow, 0)
	for rows.Next() {
		var m catalog.ModelRow
		if err := rows.Scan(&m.ModelName, &m.ModelType, &m.Provider, &m.ModelID); err != nil {
			return nil, err
		}
		items = append(items, m)
	}
	return items, rows.Err()
}

// ListCatalogPrompts returns the latest active version of each prompt in the
// compact shape the module catalog endpoint exposes.
func (s *Store) ListCatalogPrompts(ctx context.Context, tenantID string) ([]catalog.PromptRow, error) {
	rows, err := s.Pool.Query(ctx,
		`SELECT DISTINCT ON (prompt_name) prompt_name, version
		 FROM prompt_registry
		 WHERE tenant_id = $1 AND is_active
		 ORDER BY prompt_name, version DESC`, tenantID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	items := make([]catalog.PromptRow, 0)
	for rows.Next() {
		var p catalog.PromptRow
		if err := rows.Scan(&p.PromptName, &p.Version); err != nil {
			return nil, err
		}
		items = append(items, p)
	}
	return items, rows.Err()
}

// ActiveModelTypes maps model_name -> model_type for all active models of a
// tenant. Used by pipeline_config validation.
func (s *Store) ActiveModelTypes(ctx context.Context, tenantID uuid.UUID) (map[string]string, error) {
	rows, err := s.Pool.Query(ctx,
		`SELECT model_name, model_type FROM model_registry
		 WHERE tenant_id = $1 AND is_active`, tenantID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	models := map[string]string{}
	for rows.Next() {
		var name, typ string
		if err := rows.Scan(&name, &typ); err != nil {
			return nil, err
		}
		models[name] = typ
	}
	return models, rows.Err()
}

// ActivePromptNames returns the set of active prompt names of a tenant.
func (s *Store) ActivePromptNames(ctx context.Context, tenantID uuid.UUID) (map[string]bool, error) {
	rows, err := s.Pool.Query(ctx,
		`SELECT DISTINCT prompt_name FROM prompt_registry
		 WHERE tenant_id = $1 AND is_active`, tenantID)
	if err != nil {
		return nil, err
	}
	defer rows.Close()

	names := map[string]bool{}
	for rows.Next() {
		var name string
		if err := rows.Scan(&name); err != nil {
			return nil, err
		}
		names[name] = true
	}
	return names, rows.Err()
}
