#!/usr/bin/env bash
# setup.sh — RAG Pipeline POC setup
# Usage: bash scripts/setup.sh
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT_DIR="$(dirname "$SCRIPT_DIR")"

echo "=== RAG Pipeline POC Setup ==="

# 1. Check prerequisites
echo "[1/6] Checking prerequisites..."
command -v docker >/dev/null 2>&1 || { echo "ERROR: Docker not found. Install Docker first."; exit 1; }
command -v docker compose >/dev/null 2>&1 || { echo "ERROR: Docker Compose v2 not found."; exit 1; }
echo "  Docker: $(docker --version)"
echo "  Docker Compose: $(docker compose version)"

# 2. Copy environment
echo "[2/6] Setting up environment..."
if [ ! -f "$ROOT_DIR/infrastructure/.env" ]; then
    cp "$ROOT_DIR/infrastructure/.env.example" "$ROOT_DIR/infrastructure/.env"
    echo "  Created infrastructure/.env from .env.example"
else
    echo "  infrastructure/.env already exists, skipping"
fi

# 3. Create required directories
echo "[3/6] Creating directories..."
mkdir -p "$ROOT_DIR/infrastructure/postgres/init"
echo "  Directories ready"

# 4. Pull base images
echo "[4/6] Pulling Docker images (this may take a few minutes)..."
cd "$ROOT_DIR"
docker compose -f infrastructure/docker-compose.yml pull --ignore-buildable postgres redpanda qdrant minio keycloak openfga litellm ollama traefik prometheus grafana jaeger presidio-analyzer presidio-anonymizer
echo "  Base images pulled"

# 5. Build custom services
echo "[5/6] Building custom services..."
docker compose -f infrastructure/docker-compose.yml build ingestion-api query-api management-api embedding-service normalizer-worker
echo "  Custom services built"

# 6. Start infrastructure
echo "[6/6] Starting services..."
docker compose -f infrastructure/docker-compose.yml up -d

echo ""
echo "=== Setup Complete ==="
echo ""
echo "Waiting for services to be ready..."
echo "Run: bash scripts/health-check.sh"
echo ""
echo "After services are healthy, pull Ollama models:"
echo "  docker exec -it rag-ollama ollama pull deepseek-r1:8b"
echo ""
echo "Then seed sample data:"
echo "  bash scripts/generate-sample-data.sh"
