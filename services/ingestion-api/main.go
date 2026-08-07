package main

import (
	"context"
	"log"
	"net/http"
	"os"
	"os/signal"
	"strings"
	"syscall"
	"time"

	"github.com/gin-gonic/gin"
	"github.com/minio/minio-go/v7"
	"github.com/minio/minio-go/v7/pkg/credentials"
	"github.com/ragpipeline/ingestion-api/internal/auth"
	"github.com/ragpipeline/ingestion-api/internal/connectors"
	"github.com/ragpipeline/ingestion-api/internal/handlers"
	"github.com/ragpipeline/ingestion-api/internal/jobs"
	"github.com/ragpipeline/ingestion-api/internal/kafka"
	"github.com/ragpipeline/ingestion-api/internal/store"
)

func main() {
	// Config
	port := getEnv("PORT", "8100")
	pgURL := getEnv("POSTGRES_URL", "postgres://ragadmin:changeme_rag_2024@localhost:5432/ragpipeline?sslmode=disable")
	redpandaBrokers := getEnv("REDPANDA_BROKERS", "localhost:19092")
	minioEndpoint := getEnv("MINIO_ENDPOINT", "localhost:9000")
	minioAccessKey := getEnv("MINIO_ACCESS_KEY", "minioadmin")
	minioSecretKey := getEnv("MINIO_SECRET_KEY", "changeme_minio_2024")
	qdrantURL := "http://" + getEnv("QDRANT_HOST", "localhost:6334")

	// Postgres (retry while the container is still coming up)
	st, err := store.ConnectWithRetry(context.Background(), pgURL, 15, 2*time.Second)
	if err != nil {
		log.Fatalf("postgres unavailable: %v", err)
	}
	defer st.Close()
	log.Println("connected to postgres")

	// Kafka producer (raw.documents)
	producer := kafka.NewProducer(strings.Split(redpandaBrokers, ","))
	defer producer.Close()

	// MinIO client (raw document storage)
	minioClient, err := minio.New(minioEndpoint, &minio.Options{
		Creds:  credentials.NewStaticV4(minioAccessKey, minioSecretKey, ""),
		Secure: false,
	})
	if err != nil {
		log.Fatalf("minio client: %v", err)
	}

	// Connector factory (minio/postgres/nextcloud) + job runner
	factory := connectors.NewFactory()
	runner := jobs.NewRunner(st, producer, factory, minioClient)
	h := handlers.NewHandler(st, producer, runner, factory, qdrantURL)

	// Keycloak JWT auth + tenant enforcement for /api/v1
	authMw, err := auth.New(st.Pool(), os.Getenv("KEYCLOAK_URL"), getEnv("AUTH_ENABLED", "true") == "true")
	if err != nil {
		log.Fatalf("auth init: %v", err)
	}

	ginMode := getEnv("GIN_MODE", "release")
	gin.SetMode(ginMode)

	router := gin.New()
	router.Use(gin.Logger(), gin.Recovery())

	// Health
	router.GET("/health", func(c *gin.Context) {
		c.JSON(http.StatusOK, gin.H{"status": "healthy", "service": "ingestion-api"})
	})

	// API v1
	v1 := router.Group("/api/v1", authMw.Handler())
	{
		v1.POST("/sources", h.CreateDataSource)
		v1.GET("/sources", h.ListDataSources)
		v1.GET("/sources/:id", h.GetDataSource)
		v1.PUT("/sources/:id", h.UpdateDataSource)
		v1.POST("/sources/test", h.TestDataSourceConnection)
		v1.DELETE("/sources/:id", h.DeleteDataSource)

		v1.POST("/ingest", h.TriggerIngestion)
		v1.GET("/ingest", h.ListIngestionJobs)
		v1.GET("/ingest/:jobId/status", h.GetIngestionStatus)

		v1.GET("/documents", h.ListDocuments)
		v1.GET("/documents/:docId", h.GetDocument)
		v1.DELETE("/documents/:docId", h.DeleteDocument)
	}

	// Webhooks (no auth — called by data sources with query-param secrets).
	webhooks := router.Group("/api/v1/webhooks")
	{
		webhooks.POST("/outline", h.HandleOutlineWebhook)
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
