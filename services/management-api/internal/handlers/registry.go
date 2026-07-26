package handlers

import (
	"encoding/json"
	"net/http"

	"github.com/gin-gonic/gin"
	"github.com/google/uuid"
)

// --- Model Registry ---

func ListModels(c *gin.Context) {
	tenantID := c.Query("tenant_id")
	_ = tenantID
	c.JSON(http.StatusOK, gin.H{
		"items": []gin.H{},
		"total": 0,
	})
}

func CreateModel(c *gin.Context) {
	var req struct {
		TenantID   uuid.UUID       `json:"tenant_id"`
		ModelName  string          `json:"model_name"`
		ModelType  string          `json:"model_type"`
		Provider   string          `json:"provider"`
		ModelID    string          `json:"model_id"`
		Config     json.RawMessage `json:"config"`
		CostPer1K  float64         `json:"cost_per_1k"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}

	modelID := uuid.New()
	c.JSON(http.StatusCreated, gin.H{
		"id":          modelID,
		"tenant_id":   req.TenantID,
		"model_name":  req.ModelName,
		"model_type":  req.ModelType,
		"provider":    req.Provider,
		"model_id":    req.ModelID,
		"is_active":   true,
	})
}

func GetModel(c *gin.Context) {
	id := c.Param("id")
	c.JSON(http.StatusOK, gin.H{"id": id, "model_name": "deepseek-small"})
}

func UpdateModel(c *gin.Context) {
	id := c.Param("id")
	c.JSON(http.StatusOK, gin.H{"id": id, "status": "updated"})
}

func DeactivateModel(c *gin.Context) {
	id := c.Param("id")
	c.JSON(http.StatusOK, gin.H{"id": id, "is_active": false})
}

// --- Prompt Registry ---

func ListPrompts(c *gin.Context) {
	tenantID := c.Query("tenant_id")
	_ = tenantID
	c.JSON(http.StatusOK, gin.H{
		"items": []gin.H{},
		"total": 0,
	})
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
		"version":      1,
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

func ListPipelines(c *gin.Context) {
	tenantID := c.Query("tenant_id")
	_ = tenantID
	c.JSON(http.StatusOK, gin.H{
		"items": []gin.H{},
		"total": 0,
	})
}

func CreatePipeline(c *gin.Context) {
	var req struct {
		TenantID       uuid.UUID       `json:"tenant_id"`
		PipelineName   string          `json:"pipeline_name"`
		Description    string          `json:"description"`
		PipelineConfig json.RawMessage `json:"pipeline_config"`
	}
	if err := c.ShouldBindJSON(&req); err != nil {
		c.JSON(http.StatusUnprocessableEntity, gin.H{"error": err.Error()})
		return
	}

	pipelineID := uuid.New()
	c.JSON(http.StatusCreated, gin.H{
		"id":            pipelineID,
		"tenant_id":     req.TenantID,
		"pipeline_name": req.PipelineName,
		"version":       1,
	})
}

func GetPipeline(c *gin.Context) {
	id := c.Param("id")
	c.JSON(http.StatusOK, gin.H{
		"id":            id,
		"pipeline_name": "default-pipeline",
		"version":        1,
	})
}

func UpdatePipeline(c *gin.Context) {
	id := c.Param("id")
	c.JSON(http.StatusOK, gin.H{"id": id, "version": 2, "status": "updated"})
}

func SetDefaultPipeline(c *gin.Context) {
	id := c.Param("id")
	c.JSON(http.StatusOK, gin.H{
		"pipeline_id": id,
		"is_default":  true,
		"message":     "Set as default pipeline",
	})
}

// --- Evaluation ---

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
		"dataset_size":  50,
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
