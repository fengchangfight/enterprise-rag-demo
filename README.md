# RAG Pipeline — Enterprise POC

Production-grade RAG (Retrieval-Augmented Generation) pipeline prototype.
Full ingestion → query flow with 20+ Docker Compose services.
All open-source enterprise components.

## Architecture

```
Data Sources (MinIO + PostgreSQL)
  → Connectors → Redpanda Message Bus
    → Normalizer → Chunker → Embedding → Indexer
      → Qdrant (vectors) + PostgreSQL (metadata)
        → Query API → LiteLLM → Ollama (DeepSeek)
          → Response + Sources
```

See [docs/01-architecture.md](docs/01-architecture.md) for full architecture.

## Quick Start

### Prerequisites
- Docker 24+ & Docker Compose v2
- 16GB+ RAM, 30GB free disk
- Windows: Docker Desktop with WSL2

### Setup

```bash
# 1. Copy environment
cp infrastructure/.env.example infrastructure/.env

# 2. Start all services
docker compose -f infrastructure/docker-compose.yml up -d

# 3. Wait for services (2-3 min first time)
docker compose -f infrastructure/docker-compose.yml ps

# 4. Pull LLM models
docker exec -it rag-ollama ollama pull deepseek-r1:8b

# 5. Generate sample data
bash scripts/generate-sample-data.sh

# 6. Health check
bash scripts/health-check.sh
```

### Quick Ingestion & Query

```bash
# Get token from Keycloak (POC: use pre-seeded user)
# alice-admin / changeme123

# Ingest from MinIO
curl -X POST http://localhost/api/v1/ingest \
  -H "Content-Type: application/json" \
  -d '{"tenant_id":"00000000-0000-0000-0000-000000000001","source_id":"SOURCE_UUID","mode":"full"}'

# Query
curl -X POST http://localhost/api/v1/query \
  -H "Content-Type: application/json" \
  -d '{
    "tenant_id": "00000000-0000-0000-0000-000000000001",
    "query": "What is the data retention policy?",
    "stream": false
  }'
```

## Tech Stack

| Component | Technology | Port |
|-----------|-----------|------|
| API Gateway | Traefik v3 | 80, 8080 |
| Message Queue | Redpanda (Kafka API) | 19092 |
| Vector DB | Qdrant | 6333/6334 |
| Metadata DB | PostgreSQL 16 + pgvector | 5432 |
| Object Storage | MinIO (S3 API) | 9000/9001 |
| SSO | Keycloak | 8081 |
| ACL | OpenFGA | 8082 |
| LLM Gateway | LiteLLM | 4000 |
| Local LLM | Ollama (DeepSeek) | 11434 |
| PII Redaction | Microsoft Presidio | 8500/8501 |
| Observability | Prometheus, Grafana, Jaeger | 9090, 3000, 16686 |

## Services

| Service | Language | Port | Purpose |
|---------|----------|------|---------|
| ingestion-api | Go | 8100 | Ingestion REST API, connectors |
| query-api | Python | 8200 | RAG query orchestration |
| management-api | Go | 8300 | Model/prompt/pipeline registry |
| embedding-service | Python | 8400 | Sentence-transformers embedding |
| normalizer-worker | Python | — | Parse → unified schema |
| chunker-worker | Python | — | Sliding window chunking |
| embedding-worker | Python | — | Batch embedding calls |
| indexer-worker | Python | — | Qdrant + PG upserts |

## Documentation

- [01 — Architecture](docs/01-architecture.md)
- [02 — Data Model](docs/02-data-model.md)
- [03 — API Design](docs/03-api-design.md)
- [04 — Component Details](docs/04-component-details.md)
- [05 — Deployment](docs/05-deployment.md)
- [06 — Evaluation](docs/06-evaluation.md)

## UI Access

| UI | URL | Credentials |
|----|-----|-------------|
| Traefik Dashboard | http://localhost:8080 | — |
| Redpanda Console | http://localhost:8085 | — |
| MinIO Console | http://localhost:9001 | minioadmin / changeme_minio_2024 |
| Keycloak Admin | http://localhost:8081 | admin / changeme_keycloak_2024 |
| Grafana | http://localhost:3000 | admin / changeme_grafana_2024 |
| Jaeger | http://localhost:16686 | — |

## Project Structure

```
ragpipeline/
├── docs/                     # Design documents
├── infrastructure/           # Docker Compose + configs
│   ├── docker-compose.yml
│   ├── postgres/init/        # SQL schemas + seed data
│   ├── keycloak/             # Realm config
│   ├── openfga/              # Authorization model
│   ├── litellm/              # LLM routing
│   ├── prometheus/           # Metrics config
│   └── grafana/              # Dashboards
├── services/
│   ├── ingestion-api/        # Go REST API
│   ├── query-api/            # Python FastAPI
│   ├── management-api/       # Go REST API
│   ├── embedding-service/    # Python FastAPI
│   └── ingestion-workers/    # Python consumers
├── lib/
│   ├── go-common/            # Go shared models
│   └── py-common/            # Python schemas + Kafka client
├── evaluation/               # RAGAS eval runner
├── scripts/                  # Setup + sample data
└── README.md
```

## Multi-Tenancy

Pre-seeded tenants and users (Keycloak):

| Tenant | User | Role | Password |
|--------|------|------|----------|
| Engineering | alice-admin | Admin | changeme123 |
| Engineering | bob-editor | Editor | changeme123 |
| Engineering | carol-viewer | Viewer | changeme123 |
| HR | dave-hr-admin | Admin | changeme123 |
| HR | eve-hr-viewer | Viewer | changeme123 |

## License

MIT — POC prototype. Not for production without security review.
