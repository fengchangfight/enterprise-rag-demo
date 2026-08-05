package handlers

import (
	"encoding/json"
	"errors"
	"net/http"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"github.com/jackc/pgx/v5"
	"github.com/jackc/pgx/v5/pgconn"
	"github.com/ragpipeline/management-api/internal/store"
)

// Handler holds dependencies for the registry endpoints backed by Postgres.
type Handler struct {
	st *store.Store
}

func New(st *store.Store) *Handler {
	return &Handler{st: st}
}

func isUniqueViolation(err error) bool {
	var pgErr *pgconn.PgError
	return errors.As(err, &pgErr) && pgErr.Code == "23505"
}

// --- Model Registry ---

type modelItem struct {
	ID        uuid.UUID       `json:"id"`
	TenantID  uuid.UUID       `json:"tenant_id"`
	ModelName string          `json:"model_name"`
	ModelType string          `json:"model_type"`
	Provider  string          `json:"provider"`
	ModelID   string          `json:"model_id"`
	Config    json.RawMessage `json:"config"`
	CostPer1K *float64        `json:"cost_per_1k"`
	IsActive  bool            `json:"is_active"`
	CreatedAt time.Time       `json:"created_at"`
}

const modelColumns = `id, tenant_id, model_name, model_type, provider, model_id,
	config, cost_per_1k::float8, is_active, created_at`

func scanModel(row pgx.Row) (modelItem, error) {
	var m modelItem
	err := row.Scan(&m.ID, &m.TenantID, &m.ModelName, &m.ModelType, &m.Provider,
		&m.ModelID, &m.Config, &m.CostPer1K, &m.IsActive, &m.CreatedAt)
	return m, err
}

func (h *Handler) ListModels(c *gin.Context) {
	tenantID := c.Query("tenant_id")
	if tenantID == "" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "tenant_id is required"})
		return
	}

	rows, err := h.st.Pool.Query(c.Request.Context(),
		`SELECT `+modelColumns+` FROM model_registry
		 WHERE tenant_id = $1 AND is_active
		 ORDER BY created_at`, tenantID)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	defer rows.Close()

	items := make([]modelItem, 0)
	for rows.Next() {
		m, err := scanModel(rows)
		if err != nil {
			c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
			return
		}
		items = append(items, m)
	}
	if err := rows.Err(); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusOK, gin.H{"items": items, "total": len(items)})
}

func (h *Handler) CreateModel(c *gin.Context) {
	var req struct {
		TenantID  uuid.UUID       `json:"tenant_id"`
		ModelName string          `json:"model_name"`
		ModelType string          `json:"model_type"`
		Provider  string          `json:"provider"`
		ModelID   string          `json:"model_id"`
		Config    json.RawMessage `json:"config"`
		CostPer1K *float64        `json:"cost_per_1k"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}
	if len(req.Config) == 0 {
		req.Config = json.RawMessage("{}")
	}

	m, err := scanModel(h.st.Pool.QueryRow(c.Request.Context(),
		`INSERT INTO model_registry (tenant_id, model_name, model_type, provider, model_id, config, cost_per_1k)
		 VALUES ($1, $2, $3, $4, $5, $6, $7)
		 RETURNING `+modelColumns,
		req.TenantID, req.ModelName, req.ModelType, req.Provider, req.ModelID,
		req.Config, req.CostPer1K))
	if isUniqueViolation(err) {
		c.JSON(http.StatusConflict, gin.H{"error": "model with this name already exists for tenant"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusCreated, m)
}

func (h *Handler) GetModel(c *gin.Context) {
	id, err := uuid.Parse(c.Param("id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid model id"})
		return
	}

	m, err := scanModel(h.st.Pool.QueryRow(c.Request.Context(),
		`SELECT `+modelColumns+` FROM model_registry WHERE id = $1`, id))
	if errors.Is(err, pgx.ErrNoRows) {
		c.JSON(http.StatusNotFound, gin.H{"error": "model not found"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusOK, m)
}

func (h *Handler) UpdateModel(c *gin.Context) {
	id, err := uuid.Parse(c.Param("id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid model id"})
		return
	}

	var req struct {
		ModelName *string          `json:"model_name"`
		ModelType *string          `json:"model_type"`
		Provider  *string          `json:"provider"`
		ModelID   *string          `json:"model_id"`
		Config    *json.RawMessage `json:"config"`
		CostPer1K *float64         `json:"cost_per_1k"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}

	m, err := scanModel(h.st.Pool.QueryRow(c.Request.Context(),
		`UPDATE model_registry SET
			model_name = COALESCE($2, model_name),
			model_type = COALESCE($3, model_type),
			provider   = COALESCE($4, provider),
			model_id   = COALESCE($5, model_id),
			config     = COALESCE($6, config),
			cost_per_1k = COALESCE($7, cost_per_1k)
		 WHERE id = $1
		 RETURNING `+modelColumns,
		id, req.ModelName, req.ModelType, req.Provider, req.ModelID, req.Config, req.CostPer1K))
	if errors.Is(err, pgx.ErrNoRows) {
		c.JSON(http.StatusNotFound, gin.H{"error": "model not found"})
		return
	}
	if isUniqueViolation(err) {
		c.JSON(http.StatusConflict, gin.H{"error": "model with this name already exists for tenant"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusOK, m)
}

func (h *Handler) DeactivateModel(c *gin.Context) {
	id, err := uuid.Parse(c.Param("id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid model id"})
		return
	}

	var deactivated uuid.UUID
	err = h.st.Pool.QueryRow(c.Request.Context(),
		`UPDATE model_registry SET is_active = false WHERE id = $1 RETURNING id`, id).
		Scan(&deactivated)
	if errors.Is(err, pgx.ErrNoRows) {
		c.JSON(http.StatusNotFound, gin.H{"error": "model not found"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusOK, gin.H{"id": deactivated, "is_active": false})
}

// --- Prompt Registry (List backed by PG; the rest are stubs, unchanged) ---

// ListPrompts returns the latest active version of each prompt of the tenant.
func (h *Handler) ListPrompts(c *gin.Context) {
	tenantID := c.Query("tenant_id")
	if tenantID == "" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "tenant_id is required"})
		return
	}

	items, err := h.st.ListPrompts(c.Request.Context(), tenantID)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusOK, gin.H{"items": items, "total": len(items)})
}

func CreatePrompt(c *gin.Context) {
	var req struct {
		TenantID   uuid.UUID `json:"tenant_id"`
		PromptName string    `json:"prompt_name"`
		PromptType string    `json:"prompt_type"`
		Template   string    `json:"template"`
		Variables  []string  `json:"variables"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}

	promptID := uuid.New()
	c.JSON(http.StatusCreated, gin.H{
		"id":          promptID,
		"tenant_id":   req.TenantID,
		"prompt_name": req.PromptName,
		"version":     1,
	})
}

func GetPrompt(c *gin.Context) {
	id := c.Param("id")
	c.JSON(http.StatusOK, gin.H{
		"id":          id,
		"prompt_name": "default-rag-system",
		"version":     1,
	})
}

func UpdatePrompt(c *gin.Context) {
	id := c.Param("id")
	c.JSON(http.StatusOK, gin.H{"id": id, "version": 2, "status": "updated"})
}

func ListPromptVersions(c *gin.Context) {
	id := c.Param("id")
	c.JSON(http.StatusOK, gin.H{
		"prompt_id": id,
		"versions":  []int{1, 2},
	})
}

// --- Pipeline Registry ---

type pipelineItem struct {
	ID             uuid.UUID       `json:"id"`
	TenantID       uuid.UUID       `json:"tenant_id"`
	PipelineName   string          `json:"pipeline_name"`
	PipelineType   string          `json:"pipeline_type"`
	Description    *string         `json:"description"`
	PipelineConfig json.RawMessage `json:"pipeline_config"`
	Version        int             `json:"version"`
	IsDefault      bool            `json:"is_default"`
	IsActive       bool            `json:"is_active"`
	CreatedAt      time.Time       `json:"created_at"`
	UpdatedAt      time.Time       `json:"updated_at"`
}

const pipelineColumns = `id, tenant_id, pipeline_name, pipeline_type, description, pipeline_config,
	version, is_default, is_active, created_at, updated_at`

func scanPipeline(row pgx.Row) (pipelineItem, error) {
	var p pipelineItem
	err := row.Scan(&p.ID, &p.TenantID, &p.PipelineName, &p.PipelineType, &p.Description,
		&p.PipelineConfig, &p.Version, &p.IsDefault, &p.IsActive, &p.CreatedAt, &p.UpdatedAt)
	return p, err
}

func (h *Handler) ListPipelines(c *gin.Context) {
	tenantID := c.Query("tenant_id")
	if tenantID == "" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "tenant_id is required"})
		return
	}

	pipeType := c.Query("pipeline_type")
	if pipeType != "" && pipeType != "ingestion" && pipeType != "query" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "pipeline_type must be 'ingestion' or 'query'"})
		return
	}

	// Only the latest version of each pipeline_name, optionally filtered by type.
	query := `SELECT DISTINCT ON (pipeline_name) ` + pipelineColumns + `
		 FROM pipeline_registry
		 WHERE tenant_id = $1 AND is_active`
	args := []any{tenantID}
	if pipeType != "" {
		query += ` AND pipeline_type = $2`
		args = append(args, pipeType)
	}
	query += ` ORDER BY pipeline_name, version DESC`

	rows, err := h.st.Pool.Query(c.Request.Context(), query, args...)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	defer rows.Close()

	items := make([]pipelineItem, 0)
	for rows.Next() {
		p, err := scanPipeline(rows)
		if err != nil {
			c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
			return
		}
		items = append(items, p)
	}
	if err := rows.Err(); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusOK, gin.H{"items": items, "total": len(items)})
}

func (h *Handler) CreatePipeline(c *gin.Context) {
	var req struct {
		TenantID       uuid.UUID       `json:"tenant_id"`
		PipelineName   string          `json:"pipeline_name"`
		PipelineType   string          `json:"pipeline_type"`
		Description    *string         `json:"description"`
		PipelineConfig json.RawMessage `json:"pipeline_config"`
		IsDefault      bool            `json:"is_default"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}
	if req.PipelineType != "ingestion" && req.PipelineType != "query" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "pipeline_type must be 'ingestion' or 'query'"})
		return
	}
	if len(req.PipelineConfig) == 0 {
		req.PipelineConfig = json.RawMessage("{}")
	}

	ctx := c.Request.Context()
	var cfgMap map[string]any
	if err := json.Unmarshal(req.PipelineConfig, &cfgMap); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": "pipeline_config must be a JSON object"})
		return
	}
	if ferrs := validatePipelineConfig(h.st, ctx, req.TenantID, cfgMap, req.PipelineType); len(ferrs) > 0 {
		c.JSON(http.StatusUnprocessableEntity, gin.H{
			"error":        "pipeline_config validation failed",
			"field_errors": ferrs,
		})
		return
	}

	tx, err := h.st.Pool.Begin(ctx)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	defer tx.Rollback(ctx)

	if req.IsDefault {
		if _, err := tx.Exec(ctx,
			`UPDATE pipeline_registry SET is_default = false, updated_at = now()
			 WHERE tenant_id = $1 AND is_default AND pipeline_type = $2`, req.TenantID, req.PipelineType); err != nil {
			c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
			return
		}
	}

	p, err := scanPipeline(tx.QueryRow(ctx,
		`INSERT INTO pipeline_registry (tenant_id, pipeline_name, pipeline_type, description, pipeline_config, version, is_default)
		 VALUES ($1, $2, $3, $4, $5, 1, $6)
		 RETURNING `+pipelineColumns,
		req.TenantID, req.PipelineName, req.PipelineType, req.Description, req.PipelineConfig, req.IsDefault))
	if isUniqueViolation(err) {
		c.JSON(http.StatusConflict, gin.H{"error": "pipeline with this name already exists for tenant"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	if err := tx.Commit(ctx); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusCreated, p)
}

func (h *Handler) GetPipeline(c *gin.Context) {
	id, err := uuid.Parse(c.Param("id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid pipeline id"})
		return
	}

	p, err := scanPipeline(h.st.Pool.QueryRow(c.Request.Context(),
		`SELECT `+pipelineColumns+` FROM pipeline_registry WHERE id = $1`, id))
	if errors.Is(err, pgx.ErrNoRows) {
		c.JSON(http.StatusNotFound, gin.H{"error": "pipeline not found"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusOK, p)
}

// UpdatePipeline is versioned: the old row is left untouched and a new row
// with version+1 is inserted for the same tenant_id + pipeline_name.
func (h *Handler) UpdatePipeline(c *gin.Context) {
	id, err := uuid.Parse(c.Param("id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid pipeline id"})
		return
	}

	var req struct {
		Description    *string         `json:"description"`
		PipelineConfig json.RawMessage `json:"pipeline_config"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}

	ctx := c.Request.Context()
	tx, err := h.st.Pool.Begin(ctx)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	defer tx.Rollback(ctx)

	old, err := scanPipeline(tx.QueryRow(ctx,
		`SELECT `+pipelineColumns+` FROM pipeline_registry WHERE id = $1 FOR UPDATE`, id))
	if errors.Is(err, pgx.ErrNoRows) {
		c.JSON(http.StatusNotFound, gin.H{"error": "pipeline not found"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	description := old.Description
	if req.Description != nil {
		description = req.Description
	}
	config := old.PipelineConfig
	if len(req.PipelineConfig) != 0 {
		config = req.PipelineConfig
	}

	var cfgMap map[string]any
	if err := json.Unmarshal(config, &cfgMap); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": "pipeline_config must be a JSON object"})
		return
	}
	if ferrs := validatePipelineConfig(h.st, ctx, old.TenantID, cfgMap, old.PipelineType); len(ferrs) > 0 {
		c.JSON(http.StatusUnprocessableEntity, gin.H{
			"error":        "pipeline_config validation failed",
			"field_errors": ferrs,
		})
		return
	}

	p, err := scanPipeline(tx.QueryRow(ctx,
		`INSERT INTO pipeline_registry (tenant_id, pipeline_name, pipeline_type, description, pipeline_config, version, is_default)
		 VALUES ($1, $2, $3, $4, $5,
			(SELECT COALESCE(MAX(version), 0) + 1 FROM pipeline_registry
			 WHERE tenant_id = $1 AND pipeline_name = $2::varchar),
			$6)
		 RETURNING `+pipelineColumns,
		old.TenantID, old.PipelineName, old.PipelineType, description, config, old.IsDefault))
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	if err := tx.Commit(ctx); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusOK, p)
}

// DeletePipeline soft-deletes a pipeline (all versions) and clears any
// references from source-type bindings and data_sources.
func (h *Handler) DeletePipeline(c *gin.Context) {
	id, err := uuid.Parse(c.Param("id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid pipeline id"})
		return
	}

	ctx := c.Request.Context()
	tx, err := h.st.Pool.Begin(ctx)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	defer tx.Rollback(ctx)

	var tenantID uuid.UUID
	var pipeName string
	var pipeType string
	var isDefault bool
	err = tx.QueryRow(ctx,
		`SELECT tenant_id, pipeline_name, pipeline_type, is_default
		 FROM pipeline_registry WHERE id = $1`, id).
		Scan(&tenantID, &pipeName, &pipeType, &isDefault)
	if errors.Is(err, pgx.ErrNoRows) {
		c.JSON(http.StatusNotFound, gin.H{"error": "pipeline not found"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	if isDefault {
		c.JSON(http.StatusConflict, gin.H{"error": "cannot delete the default " + pipeType + " pipeline; set another default first"})
		return
	}

	// Clear per-source overrides pointing to any version of this pipeline.
	if _, err := tx.Exec(ctx,
		`UPDATE data_sources SET pipeline_id = NULL
		 WHERE tenant_id = $1 AND pipeline_id IN (
			SELECT id FROM pipeline_registry WHERE tenant_id = $1 AND pipeline_name = $2
		 )`, tenantID, pipeName); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	// Remove source-type default bindings pointing to this pipeline name.
	if _, err := tx.Exec(ctx,
		`DELETE FROM source_type_pipelines
		 WHERE tenant_id = $1 AND pipeline_name = $2`, tenantID, pipeName); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	// Soft-delete all versions.
	if _, err := tx.Exec(ctx,
		`UPDATE pipeline_registry SET is_active = false, updated_at = now()
		 WHERE tenant_id = $1 AND pipeline_name = $2`, tenantID, pipeName); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	if err := tx.Commit(ctx); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"pipeline_id": id,
		"pipeline_name": pipeName,
		"pipeline_type": pipeType,
		"deleted": true,
	})
}

// RenamePipeline creates a new pipeline under a new name, migrates any
// source-type bindings and per-source overrides, and soft-deletes the old
// pipeline. This is the supported way to change a pipeline_name.
func (h *Handler) RenamePipeline(c *gin.Context) {
	id, err := uuid.Parse(c.Param("id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid pipeline id"})
		return
	}

	var req struct {
		NewName string `json:"new_name" binding:"required"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}
	newName := req.NewName

	ctx := c.Request.Context()
	tx, err := h.st.Pool.Begin(ctx)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	defer tx.Rollback(ctx)

	var tenantID uuid.UUID
	var oldName string
	var pipeType string
	var isDefault bool
	var oldConfig json.RawMessage
	var oldDesc *string
	err = tx.QueryRow(ctx,
		`SELECT tenant_id, pipeline_name, pipeline_type, is_default, pipeline_config, description
		 FROM pipeline_registry WHERE id = $1`, id).
		Scan(&tenantID, &oldName, &pipeType, &isDefault, &oldConfig, &oldDesc)
	if errors.Is(err, pgx.ErrNoRows) {
		c.JSON(http.StatusNotFound, gin.H{"error": "pipeline not found"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	if oldName == newName {
		c.JSON(http.StatusBadRequest, gin.H{"error": "new name is the same as the current name"})
		return
	}

	var nameExists bool
	err = tx.QueryRow(ctx,
		`SELECT EXISTS(SELECT 1 FROM pipeline_registry
					  WHERE tenant_id = $1 AND pipeline_name = $2 AND is_active)`,
		tenantID, newName).Scan(&nameExists)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	if nameExists {
		c.JSON(http.StatusConflict, gin.H{"error": "a pipeline with the new name already exists"})
		return
	}

	// Remove any inactive rows that already use the new name so the unique
	// (tenant_id, pipeline_name, version) constraint is not violated.
	if _, err := tx.Exec(ctx,
		`DELETE FROM pipeline_registry
		 WHERE tenant_id = $1 AND pipeline_name = $2`, tenantID, newName); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	// If the old pipeline was default, clear default for its type so the new
	// pipeline can become the default.
	if isDefault {
		if _, err := tx.Exec(ctx,
			`UPDATE pipeline_registry SET is_default = false, updated_at = now()
			 WHERE tenant_id = $1 AND is_default AND pipeline_type = $2`, tenantID, pipeType); err != nil {
			c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
			return
		}
	}

	// Create the new pipeline (version 1).
	newPipeline, err := scanPipeline(tx.QueryRow(ctx,
		`INSERT INTO pipeline_registry (tenant_id, pipeline_name, pipeline_type, description, pipeline_config, version, is_default)
		 VALUES ($1, $2, $3, $4, $5, 1, $6)
		 RETURNING `+pipelineColumns,
		tenantID, newName, pipeType, oldDesc, oldConfig, isDefault))
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	// Migrate source-type bindings.
	if _, err := tx.Exec(ctx,
		`UPDATE source_type_pipelines SET pipeline_name = $3
		 WHERE tenant_id = $1 AND pipeline_name = $2`, tenantID, oldName, newName); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	// Migrate per-source overrides to the new pipeline id.
	if _, err := tx.Exec(ctx,
		`UPDATE data_sources SET pipeline_id = $3
		 WHERE tenant_id = $1 AND pipeline_id IN (
			SELECT id FROM pipeline_registry WHERE tenant_id = $1 AND pipeline_name = $2
		 )`, tenantID, oldName, newPipeline.ID); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	// Soft-delete the old pipeline (all versions).
	if _, err := tx.Exec(ctx,
		`UPDATE pipeline_registry SET is_active = false, updated_at = now()
		 WHERE tenant_id = $1 AND pipeline_name = $2`, tenantID, oldName); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	if err := tx.Commit(ctx); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"old_name":     oldName,
		"new_name":     newPipeline.PipelineName,
		"pipeline_id":  newPipeline.ID,
		"pipeline_type": pipeType,
		"renamed":      true,
	})
}

// SetDefaultPipeline clears is_default on all pipelines of the tenant and
// sets it on the target, in one transaction.
func (h *Handler) SetDefaultPipeline(c *gin.Context) {
	id, err := uuid.Parse(c.Param("id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid pipeline id"})
		return
	}

	ctx := c.Request.Context()
	tx, err := h.st.Pool.Begin(ctx)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	defer tx.Rollback(ctx)

	var tenantID uuid.UUID
	var pipeType string
	err = tx.QueryRow(ctx,
		`SELECT tenant_id, pipeline_type FROM pipeline_registry WHERE id = $1`, id).Scan(&tenantID, &pipeType)
	if errors.Is(err, pgx.ErrNoRows) {
		c.JSON(http.StatusNotFound, gin.H{"error": "pipeline not found"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	if _, err := tx.Exec(ctx,
		`UPDATE pipeline_registry SET is_default = false, updated_at = now()
		 WHERE tenant_id = $1 AND is_default AND pipeline_type = $2`, tenantID, pipeType); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	if _, err := tx.Exec(ctx,
		`UPDATE pipeline_registry SET is_default = true, updated_at = now()
		 WHERE id = $1`, id); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	if err := tx.Commit(ctx); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"pipeline_id": id,
		"is_default":  true,
		"message":     "Set as default pipeline",
	})
}

// --- Evaluation (stub, unchanged) ---

func TriggerEval(c *gin.Context) {
	var req struct {
		TenantID    uuid.UUID `json:"tenant_id"`
		DatasetID   uuid.UUID `json:"dataset_id"`
		PipelineID  uuid.UUID `json:"pipeline_id"`
		Description string    `json:"description"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}

	runID := uuid.New()
	c.JSON(http.StatusAccepted, gin.H{
		"eval_run_id":  runID,
		"status":       "queued",
		"dataset_size": 50,
		"created_at":   "2026-07-24T00:00:00Z",
	})
}

func ListEvalRuns(c *gin.Context) {
	tenantID := c.Query("tenant_id")
	_ = tenantID
	c.JSON(http.StatusOK, gin.H{
		"items": []gin.H{},
		"total": 0,
	})
}

func GetEvalRun(c *gin.Context) {
	id := c.Param("id")
	c.JSON(http.StatusOK, gin.H{
		"eval_run_id": id,
		"status":      "completed",
		"metrics": gin.H{
			"faithfulness":      0.82,
			"answer_relevancy":  0.76,
			"context_precision": 0.71,
			"context_recall":    0.68,
		},
	})
}

func UploadDataset(c *gin.Context) {
	c.JSON(http.StatusCreated, gin.H{
		"dataset_id": uuid.New(),
		"status":     "uploaded",
		"size":       50,
	})
}
