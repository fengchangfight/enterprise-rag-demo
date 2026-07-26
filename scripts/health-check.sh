#!/usr/bin/env bash
# health-check.sh — Check all RAG Pipeline services
set -euo pipefail

echo "=== RAG Pipeline Health Check ==="
echo ""

SERVICES=(
    "rag-postgres:pg_isready -U ragadmin -d ragpipeline"
    "rag-redpanda:rpk cluster health"
    "rag-qdrant:curl -sf http://localhost:6333/health"
    "rag-minio:curl -sf http://localhost:9000/minio/health/live"
    "rag-keycloak:curl -sf http://localhost:8080/health/ready"
    "rag-openfga:curl -sf http://localhost:8080/healthz"
    "rag-ollama:curl -sf http://localhost:11434/api/tags"
    "rag-litellm:curl -sf http://localhost:4000/health"
    "rag-presidio-analyzer:curl -sf http://localhost:3000/health"
    "rag-presidio-anonymizer:curl -sf http://localhost:3000/health"
    "rag-ingestion-api:curl -sf http://localhost:8100/health"
    "rag-query-api:curl -sf http://localhost:8200/health"
    "rag-management-api:curl -sf http://localhost:8300/health"
    "rag-embedding-service:curl -sf http://localhost:8400/health"
    "rag-prometheus:curl -sf http://localhost:9090/-/healthy"
    "rag-grafana:curl -sf http://localhost:3000/api/health"
    "rag-jaeger:curl -sf http://localhost:16686/"
)

PASS=0
FAIL=0

for entry in "${SERVICES[@]}"; do
    CONTAINER="${entry%%:*}"
    CHECK_CMD="${entry#*:}"

    if docker exec "$CONTAINER" sh -c "$CHECK_CMD" >/dev/null 2>&1; then
        echo "  ✅ $CONTAINER"
        ((PASS++)) || true
    else
        echo "  ❌ $CONTAINER — FAILED"
        ((FAIL++)) || true
    fi
done

echo ""
echo "=== Results: $PASS passed, $FAIL failed ==="

if [ "$FAIL" -gt 0 ]; then
    echo ""
    echo "Troubleshooting:"
    echo "  docker compose -f infrastructure/docker-compose.yml ps"
    echo "  docker compose -f infrastructure/docker-compose.yml logs <service>"
    exit 1
fi

echo "All services healthy!"
