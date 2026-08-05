package main

import (
	"context"
	"log"
	"net/http"
	"os"
	"os/signal"
	"syscall"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/ragpipeline/management-api/internal/auth"
	"github.com/ragpipeline/management-api/internal/handlers"
	"github.com/ragpipeline/management-api/internal/store"
)

func main() {
	port := getEnv("PORT", "8300")
	postgresURL := getEnv("POSTGRES_URL", "postgres://postgres:postgres@localhost:5432/ragpipeline?sslmode=disable")

	st, err := store.New(context.Background(), postgresURL)
	if err != nil {
		log.Fatalf("Failed to connect to postgres: %v", err)
	}
	defer st.Close()
	log.Println("Connected to postgres")

	h := handlers.New(st)

	// Keycloak JWT auth + tenant enforcement for /api/v1
	authMw, err := auth.New(st.Pool, os.Getenv("KEYCLOAK_URL"), getEnv("AUTH_ENABLED", "true") == "true")
	if err != nil {
		log.Fatalf("auth init: %v", err)
	}

	gin.SetMode(getEnv("GIN_MODE", "release"))
	router := gin.New()
	router.Use(gin.Logger(), gin.Recovery())

	router.GET("/health", func(c *gin.Context) {
		c.JSON(http.StatusOK, gin.H{"status": "healthy", "service": "management-api"})
	})

	v1 := router.Group("/api/v1", authMw.Handler())
	{
		// Models
		v1.GET("/models", h.ListModels)
		v1.POST("/models", h.CreateModel)
		v1.GET("/models/:id", h.GetModel)
		v1.PUT("/models/:id", h.UpdateModel)
		v1.DELETE("/models/:id", h.DeactivateModel)

		// Prompts
		v1.GET("/prompts", h.ListPrompts)
		v1.POST("/prompts", handlers.CreatePrompt)
		v1.GET("/prompts/:id", handlers.GetPrompt)
		v1.PUT("/prompts/:id", handlers.UpdatePrompt)
		v1.GET("/prompts/:id/versions", handlers.ListPromptVersions)

		// Pipelines
		v1.GET("/pipelines", h.ListPipelines)
		v1.POST("/pipelines", h.CreatePipeline)
		v1.GET("/pipelines/:id", h.GetPipeline)
		v1.PUT("/pipelines/:id", h.UpdatePipeline)
		v1.DELETE("/pipelines/:id", h.DeletePipeline)
		v1.POST("/pipelines/:id/rename", h.RenamePipeline)
		v1.POST("/pipelines/:id/default", h.SetDefaultPipeline)

		// Module catalog + source-type pipeline bindings + retrieval targets
		v1.GET("/modules/catalog", h.GetModuleCatalog)
		v1.GET("/pipeline-bindings", h.ListBindings)
		v1.PUT("/pipeline-bindings", h.UpsertBinding)
		v1.DELETE("/pipeline-bindings", h.DeleteBinding)
		v1.GET("/retrieval-targets", h.ListRetrievalTargets)

		// Evaluation
		v1.POST("/eval/run", handlers.TriggerEval)
		v1.GET("/eval/runs", handlers.ListEvalRuns)
		v1.GET("/eval/runs/:id", handlers.GetEvalRun)
		v1.POST("/eval/datasets", handlers.UploadDataset)
	}

	srv := &http.Server{Addr: ":" + port, Handler: router}

	go func() {
		quit := make(chan os.Signal, 1)
		signal.Notify(quit, syscall.SIGINT, syscall.SIGTERM)
		<-quit
		log.Println("Shutting down management-api...")
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		srv.Shutdown(ctx)
	}()

	log.Printf("Management API listening on :%s", port)
	if err := srv.ListenAndServe(); err != nil && err != http.ErrServerClosed {
		log.Fatalf("Failed to start: %v", err)
	}
}

func getEnv(key, fallback string) string {
	if v := os.Getenv(key); v != "" {
		return v
	}
	return fallback
}
