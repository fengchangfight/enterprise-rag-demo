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
	"github.com/ragpipeline/management-api/internal/handlers"
)

func main() {
	port := getEnv("PORT", "8300")

	gin.SetMode(getEnv("GIN_MODE", "release"))
	router := gin.New()
	router.Use(gin.Logger(), gin.Recovery())

	router.GET("/health", func(c *gin.Context) {
		c.JSON(http.StatusOK, gin.H{"status": "healthy", "service": "management-api"})
	})

	v1 := router.Group("/api/v1")
	{
		// Models
		v1.GET("/models", handlers.ListModels)
		v1.POST("/models", handlers.CreateModel)
		v1.GET("/models/:id", handlers.GetModel)
		v1.PUT("/models/:id", handlers.UpdateModel)
		v1.DELETE("/models/:id", handlers.DeactivateModel)

		// Prompts
		v1.GET("/prompts", handlers.ListPrompts)
		v1.POST("/prompts", handlers.CreatePrompt)
		v1.GET("/prompts/:id", handlers.GetPrompt)
		v1.PUT("/prompts/:id", handlers.UpdatePrompt)
		v1.GET("/prompts/:id/versions", handlers.ListPromptVersions)

		// Pipelines
		v1.GET("/pipelines", handlers.ListPipelines)
		v1.POST("/pipelines", handlers.CreatePipeline)
		v1.GET("/pipelines/:id", handlers.GetPipeline)
		v1.PUT("/pipelines/:id", handlers.UpdatePipeline)
		v1.POST("/pipelines/:id/default", handlers.SetDefaultPipeline)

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
