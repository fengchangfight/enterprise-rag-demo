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
	"github.com/ragpipeline/ingestion-api/internal/handlers"
)

func main() {
	// Config
	port := getEnv("PORT", "8100")
	pgURL := getEnv("POSTGRES_URL", "postgres://ragadmin:changeme_rag_2024@localhost:5432/ragpipeline?sslmode=disable")
	redpandaBrokers := getEnv("REDPANDA_BROKERS", "localhost:19092")
	_ = pgURL
	_ = redpandaBrokers

	ginMode := getEnv("GIN_MODE", "release")
	gin.SetMode(ginMode)

	router := gin.New()
	router.Use(gin.Logger(), gin.Recovery())

	// Health
	router.GET("/health", func(c *gin.Context) {
		c.JSON(http.StatusOK, gin.H{"status": "healthy", "service": "ingestion-api"})
	})

	// API v1
	v1 := router.Group("/api/v1")
	{
		v1.POST("/sources", handlers.CreateDataSource)
		v1.GET("/sources", handlers.ListDataSources)
		v1.GET("/sources/:id", handlers.GetDataSource)
		v1.DELETE("/sources/:id", handlers.DeleteDataSource)

		v1.POST("/ingest", handlers.TriggerIngestion)
		v1.GET("/ingest/:jobId/status", handlers.GetIngestionStatus)

		v1.GET("/documents", handlers.ListDocuments)
		v1.GET("/documents/:docId", handlers.GetDocument)
		v1.DELETE("/documents/:docId", handlers.DeleteDocument)
	}

	srv := &http.Server{
		Addr:    ":" + port,
		Handler: router,
	}

	// Graceful shutdown
	go func() {
		quit := make(chan os.Signal, 1)
		signal.Notify(quit, syscall.SIGINT, syscall.SIGTERM)
		<-quit
		log.Println("Shutting down ingestion-api...")
		ctx, cancel := context.WithTimeout(context.Background(), 10*time.Second)
		defer cancel()
		srv.Shutdown(ctx)
	}()

	log.Printf("Ingestion API listening on :%s", port)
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
