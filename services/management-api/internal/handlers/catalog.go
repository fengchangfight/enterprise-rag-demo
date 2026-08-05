package handlers

import (
	"errors"
	"net/http"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
	"github.com/ragpipeline/management-api/internal/catalog"
	"github.com/ragpipeline/management-api/internal/store"
)

// --- Module Catalog ---

// GetModuleCatalog returns the static capability catalog (chains, nodes,
// strategy params_schema) merged with the tenant's active models and prompts.
func (h *Handler) GetModuleCatalog(c *gin.Context) {
	tenantID := c.Query("tenant_id")
	if tenantID == "" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "tenant_id is required"})
		return
	}

	ctx := c.Request.Context()
	models, err := h.st.ListCatalogModels(ctx, tenantID)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	prompts, err := h.st.ListCatalogPrompts(ctx, tenantID)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusOK, catalog.Get(models, prompts))
}

// --- Source-type pipeline bindings ---

// ListBindings returns all source_type -> pipeline bindings of the tenant,
// each with the number of data_sources instances of that type.
func (h *Handler) ListBindings(c *gin.Context) {
	tenantID := c.Query("tenant_id")
	if tenantID == "" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "tenant_id is required"})
		return
	}

	items, err := h.st.ListBindings(c.Request.Context(), tenantID)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusOK, gin.H{"items": items, "total": len(items)})
}

// UpsertBinding assigns an ingestion pipeline to a source type (insert or update).
func (h *Handler) UpsertBinding(c *gin.Context) {
	var req struct {
		TenantID     uuid.UUID `json:"tenant_id"`
		SourceType   string    `json:"source_type"`
		PipelineName string    `json:"pipeline_name"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}
	if req.SourceType == "" || req.PipelineName == "" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "source_type and pipeline_name are required"})
		return
	}

	ctx := c.Request.Context()
	// Verify the target pipeline is an ingestion pipeline.
	pt, err := h.st.PipelineTypeByName(ctx, req.TenantID.String(), req.PipelineName)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	if pt == "" {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": "pipeline not found or inactive for tenant"})
		return
	}
	if pt != "ingestion" {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": "source_type bindings must target an ingestion pipeline"})
		return
	}

	err = h.st.UpsertBinding(ctx, req.TenantID.String(), req.SourceType, req.PipelineName)
	if errors.Is(err, store.ErrPipelineNotFound) {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": "pipeline not found or inactive for tenant"})
		return
	}
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"tenant_id":     req.TenantID,
		"source_type":   req.SourceType,
		"pipeline_name": req.PipelineName,
	})
}

// ListRetrievalTargets returns the searchable (vector_space, embedding_model)
// combinations exposed by the tenant's active ingestion pipelines. Query
// pipelines use this list to populate their retrieval.target picker.
func (h *Handler) ListRetrievalTargets(c *gin.Context) {
	tenantID := c.Query("tenant_id")
	if tenantID == "" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "tenant_id is required"})
		return
	}

	items, err := h.st.ListRetrievalTargets(c.Request.Context(), tenantID)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	c.JSON(http.StatusOK, gin.H{"items": items, "total": len(items)})
}

// DeleteBinding removes a source-type binding; the type then falls back to
// the tenant default pipeline.
func (h *Handler) DeleteBinding(c *gin.Context) {
	tenantID := c.Query("tenant_id")
	sourceType := c.Query("source_type")
	if tenantID == "" || sourceType == "" {
		c.JSON(http.StatusBadRequest, gin.H{"error": "tenant_id and source_type are required"})
		return
	}

	deleted, err := h.st.DeleteBinding(c.Request.Context(), tenantID, sourceType)
	if err != nil {
		c.JSON(http.StatusInternalServerError, gin.H{"error": err.Error()})
		return
	}
	if !deleted {
		c.JSON(http.StatusNotFound, gin.H{"error": "binding not found"})
		return
	}

	c.JSON(http.StatusOK, gin.H{
		"tenant_id":   tenantID,
		"source_type": sourceType,
		"deleted":     true,
	})
}
