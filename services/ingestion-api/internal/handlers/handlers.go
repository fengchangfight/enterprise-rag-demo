package handlers

import (
	"bytes"
	"context"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net/http"
	"strings"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"github.com/ragpipeline/ingestion-api/internal/connectors"
	"github.com/ragpipeline/ingestion-api/internal/jobs"
	"github.com/ragpipeline/ingestion-api/internal/kafka"
	"github.com/ragpipeline/ingestion-api/internal/store"
)

// Handler holds the dependencies of the ingestion API endpoints.
type Handler struct {
	store     *store.Store
	producer  *kafka.Producer
	runner    *jobs.Runner
	factory   *connectors.Factory
	qdrantURL string
}

// NewHandler creates a Handler.
func NewHandler(st *store.Store, producer *kafka.Producer, runner *jobs.Runner, factory *connectors.Factory, qdrantURL string) *Handler {
	return &Handler{
		store:     st,
		producer:  producer,
		runner:    runner,
		factory:   factory,
		qdrantURL: strings.TrimRight(qdrantURL, "/"),
	}
}

// maskedValue is the placeholder that replaces credentials in API responses.
const maskedValue = "***"

// sensitiveConfigKeys are config fields masked in API responses.
var sensitiveConfigKeys = []string{"password", "secret_key", "api_token", "token"}

// maskConfig returns a copy of config with sensitive values replaced by "***".
// It only affects API responses; the stored config is never touched.
func maskConfig(config json.RawMessage) json.RawMessage {
	if len(config) == 0 {
		return config
	}
	m := map[string]any{}
	if err := json.Unmarshal(config, &m); err != nil {
		return config
	}
	changed := false
	for _, key := range sensitiveConfigKeys {
		if v, ok := m[key]; ok && v != maskedValue {
			m[key] = maskedValue
			changed = true
		}
	}
	if !changed {
		return config
	}
	out, err := json.Marshal(m)
	if err != nil {
		return config
	}
	return out
}

// mergeMaskedConfig replaces "***" placeholder values in newConfig with the
// corresponding values from oldConfig, so an update can keep the stored
// credentials without resending them. Returns the merged config to persist.
func mergeMaskedConfig(newConfig, oldConfig json.RawMessage) json.RawMessage {
	newMap := map[string]any{}
	if err := json.Unmarshal(newConfig, &newMap); err != nil {
		return newConfig
	}
	oldMap := map[string]any{}
	_ = json.Unmarshal(oldConfig, &oldMap)
	changed := false
	for _, key := range sensitiveConfigKeys {
		if v, ok := newMap[key]; ok && v == maskedValue {
			if old, ok := oldMap[key]; ok {
				newMap[key] = old
			} else {
				delete(newMap, key)
			}
			changed = true
		}
	}
	if !changed {
		return newConfig
	}
	out, err := json.Marshal(newMap)
	if err != nil {
		return newConfig
	}
	return out
}

// truncateError shortens an error message for API responses.
func truncateError(msg string, max int) string {
	if len(msg) > max {
		return msg[:max]
	}
	return msg
}

// authUsername returns the caller identity set by the auth middleware
// ("anonymous" when auth is disabled), or "unknown" when unset.
func authUsername(c *gin.Context) string {
	if v, ok := c.Get("auth_username"); ok {
		if s, ok := v.(string); ok && s != "" {
			return s
		}
	}
	return "unknown"
}

// --- Data Sources ---

func (h *Handler) CreateDataSource(c *gin.Context) {
	var req struct {
		TenantID   uuid.UUID       `json:"tenant_id" binding:"required"`
		SourceType string          `json:"source_type" binding:"required"`
		Name       string          `json:"name" binding:"required"`
		Config     json.RawMessage `json:"config"`
		PipelineID *uuid.UUID      `json:"pipeline_id,omitempty"`
		Schedule   string          `json:"schedule,omitempty"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}
	if _, err := h.factory.Create(req.SourceType); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}

	ctx := c.Request.Context()
	existing, err := h.store.GetDataSourceByName(ctx, req.TenantID, req.SourceType, req.Name)
	if err != nil && !errors.Is(err, store.ErrNotFound) {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	if existing != nil {
		c.JSON(http.StatusConflict, gin.H{"error": fmt.Sprintf("source '%s' of type '%s' already exists", req.Name, req.SourceType)})
		return
	}

	ds, err := h.store.CreateDataSource(ctx, req.TenantID, req.SourceType, req.Name, req.Config, req.PipelineID, req.Schedule)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	ds.Config = maskConfig(ds.Config)
	c.JSON(http.StatusCreated, ds)
}

func (h *Handler) ListDataSources(c *gin.Context) {
	tenantID, err := uuid.Parse(c.Query("tenant_id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "tenant_id query parameter is required and must be a UUID"})
		return
	}

	items, err := h.store.ListDataSources(c.Request.Context(), tenantID)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	for i := range items {
		items[i].Config = maskConfig(items[i].Config)
	}
	c.JSON(http.StatusOK, gin.H{"items": items, "total": len(items)})
}

func (h *Handler) GetDataSource(c *gin.Context) {
	id, err := uuid.Parse(c.Param("id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid source id"})
		return
	}
	ds, err := h.store.GetDataSource(c.Request.Context(), id)
	if errors.Is(err, store.ErrNotFound) {
		c.JSON(http.StatusNotFound, gin.H{"error": "data source not found"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	ds.Config = maskConfig(ds.Config)
	c.JSON(http.StatusOK, ds)
}

// UpdateDataSource replaces the name and/or config of a data source.
// source_type is immutable; a config value of "***" for password/secret_key
// keeps the previously stored value.
func (h *Handler) UpdateDataSource(c *gin.Context) {
	id, err := uuid.Parse(c.Param("id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid source id"})
		return
	}
	var req struct {
		Name       *string         `json:"name,omitempty"`
		Config     json.RawMessage `json:"config,omitempty"`
		PipelineID *uuid.UUID      `json:"pipeline_id,omitempty"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}

	ctx := c.Request.Context()
	ds, err := h.store.GetDataSource(ctx, id)
	if errors.Is(err, store.ErrNotFound) {
		c.JSON(http.StatusNotFound, gin.H{"error": "data source not found"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	name := ds.Name
	if req.Name != nil {
		name = strings.TrimSpace(*req.Name)
		if name == "" {
			c.JSON(http.StatusUnprocessableEntity, gin.H{"error": "name must not be empty"})
			return
		}
		if name != ds.Name {
			existing, err := h.store.GetDataSourceByName(ctx, ds.TenantID, ds.SourceType, name)
			if err != nil && !errors.Is(err, store.ErrNotFound) {
				c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
				return
			}
			if existing != nil && existing.ID != id {
				c.JSON(http.StatusConflict, gin.H{"error": fmt.Sprintf("source '%s' of type '%s' already exists", name, ds.SourceType)})
				return
			}
		}
	}

	config := ds.Config
	if len(req.Config) > 0 {
		config = mergeMaskedConfig(req.Config, ds.Config)
	}

	updated, err := h.store.UpdateDataSource(ctx, id, name, config, req.PipelineID)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	updated.Config = maskConfig(updated.Config)
	c.JSON(http.StatusOK, updated)
}

// TestDataSourceConnection creates a connector for the given source_type,
// connects with the provided config and lists one item to verify reachability.
// Connection failures are reported as ok:false, not as 5xx.
func (h *Handler) TestDataSourceConnection(c *gin.Context) {
	var req struct {
		SourceType string          `json:"source_type" binding:"required"`
		Config     json.RawMessage `json:"config"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}

	conn, err := h.factory.Create(req.SourceType)
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": err.Error()})
		return
	}
	defer conn.Close()

	cfg := map[string]any{}
	if len(req.Config) > 0 {
		if err := json.Unmarshal(req.Config, &cfg); err != nil {
			c.JSON(http.StatusUnprocessableEntity, gin.H{"error": "invalid config: " + err.Error()})
			return
		}
	}

	ctx, cancel := context.WithTimeout(c.Request.Context(), 30*time.Second)
	defer cancel()

	fail := func(err error) {
		c.JSON(http.StatusOK, gin.H{"ok": false, "message": truncateError(err.Error(), 200)})
	}

	if err := conn.Connect(ctx, cfg); err != nil {
		fail(err)
		return
	}
	refs, err := conn.ListDiscover(ctx, map[string]any{"limit": 1})
	if err != nil {
		fail(err)
		return
	}

	var sample any
	if len(refs) > 0 {
		sample = refs[0]
	}
	c.JSON(http.StatusOK, gin.H{"ok": true, "message": "connection ok", "sample": sample})
}

func (h *Handler) DeleteDataSource(c *gin.Context) {
	id, err := uuid.Parse(c.Param("id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid source id"})
		return
	}
	err = h.store.DeleteDataSource(c.Request.Context(), id)
	if errors.Is(err, store.ErrNotFound) {
		c.JSON(http.StatusNotFound, gin.H{"error": "data source not found"})
		return
	}
	if errors.Is(err, store.ErrSourceBusy) {
		c.JSON(http.StatusConflict, gin.H{"error": "data source has a queued or running ingestion job"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	c.JSON(http.StatusOK, gin.H{"source_id": id, "status": "deleted"})
}

// --- Ingestion ---

func (h *Handler) TriggerIngestion(c *gin.Context) {
	var req struct {
		TenantID   uuid.UUID       `json:"tenant_id" binding:"required"`
		SourceID   *uuid.UUID      `json:"source_id,omitempty"`
		SourceType string          `json:"source_type,omitempty"`
		Mode       string          `json:"mode"`
		Config     json.RawMessage `json:"config,omitempty"`
		Filter     map[string]any  `json:"filter,omitempty"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}
	if req.Mode != "" && req.Mode != "full" && req.Mode != "failed" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "only modes \"full\" and \"failed\" are supported"})
		return
	}

	ctx := c.Request.Context()

	var sourceType string
	var sourceConfig json.RawMessage
	var sourceKey string

	if req.SourceID != nil {
		ds, err := h.store.GetDataSource(ctx, *req.SourceID)
		if errors.Is(err, store.ErrNotFound) {
			c.JSON(http.StatusNotFound, gin.H{"error": "data source not found"})
			return
		}
		if err != nil {
			c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
			return
		}
		if ds.TenantID != req.TenantID {
			c.JSON(http.StatusBadRequest, gin.H{"error": "source does not belong to tenant_id"})
			return
		}
		sourceType = ds.SourceType
		sourceConfig = jobs.SourceConfigSnapshot(ds.ID.String(), ds.Name, ds.PipelineID, ds.Config)
		sourceKey = "source:" + ds.ID.String()

		// DB-level dedup: the runner's in-memory lock is released once the
		// crawl finishes publishing to the MQ, but the job stays running until
		// everything is indexed — and the lock is lost on restart. Refuse a
		// second trigger while a queued/running job references this source.
		active, err := h.store.FindActiveJobForSource(ctx, req.TenantID, ds.ID)
		if err != nil {
			c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
			return
		}
		if active != nil {
			c.JSON(http.StatusConflict, gin.H{
				"error":             "source already has an active crawl job",
				"active_job_id":     active.ID,
				"active_job_status": active.Status,
			})
			return
		}
	} else {
		if req.SourceType == "" {
			c.JSON(http.StatusUnprocessableEntity, gin.H{"error": "source_id or source_type is required"})
			return
		}
		sourceType = req.SourceType
		sourceConfig = jobs.SourceConfigSnapshot("", "", nil, req.Config)
		sourceKey = "inline:" + req.TenantID.String() + ":" + req.SourceType
	}

	// Resolve the effective pipeline config at job creation time so the job
	// remains reproducible even if the pipeline is edited later.
	var cfgMap map[string]any
	_ = json.Unmarshal(sourceConfig, &cfgMap)
	pipelineSnapshot := jobs.ResolvePipelineSnapshot(ctx, h.store, req.TenantID, sourceType, cfgMap)

	if _, err := h.factory.Create(sourceType); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}

	job, err := h.store.CreateJob(ctx, req.TenantID, sourceType, sourceConfig, pipelineSnapshot, authUsername(c))
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	if err := h.runner.Trigger(ctx, job, sourceType, cfgMap, sourceKey, req.Mode, req.Filter); err != nil {
		if errors.Is(err, jobs.ErrSourceBusy) {
			// The job row was already inserted; cancel it so it does not stay queued forever.
			_ = h.store.UpdateJobStatus(ctx, job.ID, "cancelled")
			c.JSON(http.StatusConflict, gin.H{"error": "an ingestion job is already running for this source", "ingestion_job_id": job.ID})
			return
		}
		if errors.Is(err, jobs.ErrModeUnsupported) {
			c.JSON(http.StatusBadRequest, gin.H{"error": err.Error()})
			return
		}
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusAccepted, gin.H{
		"ingestion_job_id": job.ID,
		"tenant_id":        job.TenantID,
		"source_id":        req.SourceID,
		"status":           job.Status,
		"created_at":       job.CreatedAt,
		"_links": gin.H{
			"status": "/api/v1/ingest/" + job.ID.String() + "/status",
		},
	})
}

// ListIngestionJobs lists ingestion jobs for a tenant, newest first.
func (h *Handler) ListIngestionJobs(c *gin.Context) {
	tenantID, err := uuid.Parse(c.Query("tenant_id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "tenant_id query parameter is required and must be a UUID"})
		return
	}
	limit := 0
	if v := c.Query("limit"); v != "" {
		if _, err := fmt.Sscanf(v, "%d", &limit); err != nil {
			c.JSON(http.StatusBadRequest, gin.H{"error": "invalid limit"})
			return
		}
	}

	items, total, err := h.store.ListJobs(c.Request.Context(), tenantID, limit)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	for i := range items {
		items[i].SourceConfig = maskConfig(items[i].SourceConfig)
	}
	c.JSON(http.StatusOK, gin.H{"items": items, "total": total})
}

func (h *Handler) GetIngestionStatus(c *gin.Context) {
	jobID, err := uuid.Parse(c.Param("jobId"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid job id"})
		return
	}
	job, err := h.store.GetJob(c.Request.Context(), jobID)
	if errors.Is(err, store.ErrNotFound) {
		c.JSON(http.StatusNotFound, gin.H{"error": "ingestion job not found"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	c.JSON(http.StatusOK, job)
}

// --- Documents ---

func (h *Handler) ListDocuments(c *gin.Context) {
	tenantID, err := uuid.Parse(c.Query("tenant_id"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "tenant_id query parameter is required and must be a UUID"})
		return
	}
	limit := 0
	if v := c.Query("limit"); v != "" {
		if _, err := fmt.Sscanf(v, "%d", &limit); err != nil {
			c.JSON(http.StatusBadRequest, gin.H{"error": "invalid limit"})
			return
		}
	}

	page, err := h.store.ListDocuments(c.Request.Context(), tenantID, c.Query("status"), c.Query("cursor"), limit)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	c.JSON(http.StatusOK, gin.H{
		"items":       page.Items,
		"total":       page.Total,
		"next_cursor": page.NextCursor,
		"has_more":    page.HasMore,
	})
}

func (h *Handler) GetDocument(c *gin.Context) {
	docID, err := uuid.Parse(c.Param("docId"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid document id"})
		return
	}
	doc, err := h.store.GetDocument(c.Request.Context(), docID)
	if errors.Is(err, store.ErrNotFound) {
		c.JSON(http.StatusNotFound, gin.H{"error": "document not found"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	c.JSON(http.StatusOK, doc)
}

func (h *Handler) DeleteDocument(c *gin.Context) {
	docID, err := uuid.Parse(c.Param("docId"))
	if err != nil {
		c.JSON(http.StatusBadRequest, gin.H{"error": "invalid document id"})
		return
	}
	ctx := c.Request.Context()

	doc, err := h.store.GetDocument(ctx, docID)
	if errors.Is(err, store.ErrNotFound) {
		c.JSON(http.StatusNotFound, gin.H{"error": "document not found"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	if err := h.store.DeleteDocument(ctx, docID); err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	h.deleteFromQdrant(doc.TenantID, docID)

	c.JSON(http.StatusOK, gin.H{
		"doc_id":  docID,
		"status":  "deleted",
		"message": "Document deleted (chunks cascaded; vector cleanup is best-effort)",
	})
}

// deleteFromQdrant removes the document's points from every Qdrant collection
// the document was indexed into. A doc may exist in multiple collections when
// dual-write/canary indexing is enabled. Failures are logged only — PG is the
// source of truth for deletion.
func (h *Handler) deleteFromQdrant(tenantID, docID uuid.UUID) {
	ctx, cancel := context.WithTimeout(context.Background(), 5*time.Second)
	defer cancel()

	rows, err := h.store.Pool().Query(ctx,
		"SELECT DISTINCT qdrant_collection FROM chunks WHERE doc_id = $1 AND qdrant_collection IS NOT NULL",
		docID)
	if err != nil {
		log.Printf("qdrant cleanup %s: failed to list collections: %v", docID, err)
		return
	}
	defer rows.Close()

	var collections []string
	for rows.Next() {
		var coll string
		if err := rows.Scan(&coll); err == nil && coll != "" {
			collections = append(collections, coll)
		}
	}
	if err := rows.Err(); err != nil {
		log.Printf("qdrant cleanup %s: error reading collections: %v", docID, err)
	}

	if len(collections) == 0 {
		// Fallback to the legacy tenant-only collection name for docs indexed
		// before vector_space tracking was introduced.
		collections = append(collections, "rag_"+strings.ReplaceAll(tenantID.String(), "-", "_"))
	}

	body, _ := json.Marshal(map[string]any{
		"filter": map[string]any{
			"must": []map[string]any{
				{"key": "doc_id", "match": map[string]any{"value": docID.String()}},
			},
		},
	})

	for _, collection := range collections {
		req, err := http.NewRequestWithContext(ctx, http.MethodPost,
			fmt.Sprintf("%s/collections/%s/points/delete", h.qdrantURL, collection),
			bytes.NewReader(body))
		if err != nil {
			log.Printf("qdrant cleanup %s from %s: %v", docID, collection, err)
			continue
		}
		req.Header.Set("Content-Type", "application/json")

		resp, err := http.DefaultClient.Do(req)
		if err != nil {
			log.Printf("qdrant cleanup %s from %s: %v", docID, collection, err)
			continue
		}
		resp.Body.Close()
		if resp.StatusCode >= 400 {
			log.Printf("qdrant cleanup %s from %s: status %d", docID, collection, resp.StatusCode)
		}
	}
}
