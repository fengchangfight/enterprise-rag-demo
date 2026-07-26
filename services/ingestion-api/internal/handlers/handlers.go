package handlers

import (
	"encoding/json"
	"net/http"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
)

// --- Data Sources ---

func CreateDataSource(c *gin.Context) {
	var req struct {
		TenantID   uuid.UUID       `json:"tenant_id"`
		SourceType string          `json:"source_type"`
		Name       string          `json:"name"`
		Config     json.RawMessage `json:"config"`
		Schedule   string          `json:"schedule,omitempty"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}

	sourceID := uuid.New()
	c.JSON(http.StatusCreated, gin.H{
		"source_id":   sourceID,
		"tenant_id":   req.TenantID,
		"source_type": req.SourceType,
		"name":        req.Name,
		"config":      json.RawMessage(req.Config),
		"schedule":    req.Schedule,
		"status":      "active",
		"created_at":  "2026-07-24T00:00:00Z",
	})
}

func ListDataSources(c *gin.Context) {
	tenantID := c.Query("tenant_id")
	_ = tenantID
	c.JSON(http.StatusOK, gin.H{
		"items": []gin.H{},
		"total": 0,
	})
}

func GetDataSource(c *gin.Context) {
	id := c.Param("id")
	c.JSON(http.StatusOK, gin.H{
		"source_id": id,
		"status":    "active",
	})
}

func DeleteDataSource(c *gin.Context) {
	id := c.Param("id")
	c.JSON(http.StatusAccepted, gin.H{
		"source_id": id,
		"status":    "deleting",
	})
}

// --- Ingestion ---

func TriggerIngestion(c *gin.Context) {
	var req struct {
		TenantID   uuid.UUID       `json:"tenant_id"`
		SourceID   *uuid.UUID      `json:"source_id,omitempty"`
		SourceType string          `json:"source_type,omitempty"`
		Mode       string          `json:"mode"`
		Document   json.RawMessage `json:"document,omitempty"`
		Metadata   json.RawMessage `json:"metadata,omitempty"`
		Filter     json.RawMessage `json:"filter,omitempty"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}

	jobID := uuid.New()
	c.JSON(http.StatusAccepted, gin.H{
		"ingestion_job_id": jobID,
		"tenant_id":        req.TenantID,
		"source_id":        req.SourceID,
		"status":           "queued",
		"created_at":       "2026-07-24T00:00:00Z",
		"_links": gin.H{
			"status": "/api/v1/ingest/" + jobID.String() + "/status",
		},
	})
}

func GetIngestionStatus(c *gin.Context) {
	jobID := c.Param("jobId")
	c.JSON(http.StatusOK, gin.H{
		"ingestion_job_id":   jobID,
		"status":             "running",
		"total_docs":         42,
		"processed_docs":     23,
		"failed_docs":        1,
		"started_at":         "2026-07-24T10:00:00Z",
		"estimated_completion": "2026-07-24T10:05:00Z",
	})
}

// --- Documents ---

func ListDocuments(c *gin.Context) {
	tenantID := c.Query("tenant_id")
	status := c.Query("status")
	_ = tenantID
	_ = status

	c.JSON(http.StatusOK, gin.H{
		"items":       []gin.H{},
		"total":       0,
		"next_cursor": "",
		"has_more":    false,
	})
}

func GetDocument(c *gin.Context) {
	docID := c.Param("docId")
	c.JSON(http.StatusOK, gin.H{
		"doc_id":          docID,
		"pipeline_status": "indexed",
		"chunks_count":    42,
	})
}

func DeleteDocument(c *gin.Context) {
	docID := c.Param("docId")
	c.JSON(http.StatusAccepted, gin.H{
		"doc_id":  docID,
		"status":  "deleting",
		"message": "Document queued for deletion",
	})
}
