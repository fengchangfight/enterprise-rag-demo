# 05 — Deployment Guide

## Prerequisites

| Software | Version | Purpose |
|----------|---------|---------|
| Docker | 24+ | Container runtime |
| Docker Compose | v2.20+ | Multi-container orchestration |
| RAM | 4 GB+ | All services (no local LLM) |
| Disk | 10 GB free | Images + data |
| DeepSeek API key | — | LLM provider |

## Quick Start

```bash
# 1. Navigate to project
cd ragpipeline

# 2. Set your DeepSeek API key
cp infrastructure/.env.example infrastructure/.env
# Edit infrastructure/.env → DEEPSEEK_API_KEY=sk-your-key-here

# 3. Start all services (single command, no overlay files)
docker compose -f infrastructure/docker-compose.yml up -d

# 4. Wait for healthy (~2-3 min first time)
docker compose -f infrastructure/docker-compose.yml ps

# 5. Seed enterprise directory (10,000 users + ACL tuples)
docker compose -f infrastructure/docker-compose.yml --profile setup run --rm user-generator
docker compose -f infrastructure/docker-compose.yml --profile setup run --rm acl-seeder

# 6. Health check
curl http://localhost:8200/health
```

## Service List (21 containers)

| Service | Image | Port | Purpose |
|---------|-------|------|---------|
| postgres | pgvector/pgvector:pg16 | 5432 | Metadata, users, registry, audit |
| redpanda | docker.redpanda.com/redpandadata/redpanda | 19092 | Message queue (Kafka API) |
| redpanda-console | docker.redpanda.com/redpandadata/console | 8085 | Kafka UI |
| minio | minio/minio:latest | 9000/9001 | Static docs + raw backup |
| qdrant | qdrant/qdrant | 6333/6334 | Vector database |
| keycloak | quay.io/keycloak/keycloak | 8081 | SSO / IAM |
| redis | redis:7-alpine | 6379 | Caching |
| openfga | openfga/openfga | 8082/3002 | ACL engine |
| litellm | ghcr.io/berriai/litellm | 4000 | LLM gateway (→ DeepSeek API) |
| outline | outlinewiki/outline | 3003 | Wiki platform (Confluence stand-in) |
| gitea | gitea/gitea | 3004 | Git platform (GitHub stand-in) |
| presidio-analyzer | mcr.microsoft.com/presidio-analyzer | 8500 | PII detection |
| presidio-anonymizer | mcr.microsoft.com/presidio-anonymizer | 8501 | PII redaction |
| prometheus | prom/prometheus | 9090 | Metrics |
| jaeger | jaegertracing/all-in-one | 16686/4317 | Tracing |
| grafana | grafana/grafana | 3000 | Dashboards |
| traefik | traefik | 80/8080 | API gateway |
| ingestion-api | custom (Go) | 8100 | Ingestion REST API |
| query-api | custom (Python) | 8200 | RAG query orchestration |
| management-api | custom (Go) | 8300 | Registry CRUD |
| embedding-service | custom (Python) | 8400 | Text → vectors |
| normalizer/chunker/embedding/indexer workers | custom (Python) ×4 | — | Async pipeline workers |

Plus 2 setup-only containers: `user-generator`, `acl-seeder` (profile: setup).

## LLM Configuration

No local GPU needed. LiteLLM routes to DeepSeek API:

```yaml
# infrastructure/litellm/config.yaml
model_list:
  - model_name: deepseek-cheap     # Simple lookups, agent tasks
    litellm_params:
      model: deepseek/deepseek-chat
      api_key: ${DEEPSEEK_API_KEY}

  - model_name: deepseek-standard  # Primary RAG generation
    litellm_params:
      model: deepseek/deepseek-v4-pro
      api_key: ${DEEPSEEK_API_KEY}

  - model_name: gpt-4o-fallback    # Fallback if DeepSeek is down
    litellm_params:
      model: gpt-4o
      api_key: ${OPENAI_API_KEY}
```

Smart router classifies queries: simple → deepseek-chat, standard → deepseek-v4-pro, complex → gpt-4o.

## Data Persistence

All data mounted to `./data/` on host. Survives `docker compose down -v`:

```
./data/
├── postgres/     → All databases (users, docs, registry, audit, Keycloak, OpenFGA)
├── redpanda/     → Kafka messages
├── minio/        → Static files + document backups
├── qdrant/       → Vector embeddings
├── redis/        → Cache (Outline sessions, LiteLLM)
├── prometheus/   → Metrics time-series
└── grafana/      → Dashboard configs
```

## Accessing UIs

| Service | URL | Credentials |
|---------|-----|-------------|
| Query API health | http://localhost:8200/health | — |
| Redpanda Console | http://localhost:8085 | — |
| MinIO Console | http://localhost:9001 | minioadmin / changeme_minio_2024 |
| Keycloak Admin | http://localhost:8081 | admin / changeme_keycloak_2024 |
| Keycloak Account | http://localhost:8081/realms/acmecorp/account | alice.chen / changeme123 |
| OpenFGA Playground | http://localhost:3002/playground | — |
| Grafana | http://localhost:3000 | admin / changeme_grafana_2024 |
| Jaeger | http://localhost:16686 | — |
| Outline Wiki | http://localhost:3003 | admin@acmecorp.com / changeme123 |
| Gitea | http://localhost:3004 | admin / changeme123 |

## Pre-Seeded Users (28 representative accounts)

All passwords: `changeme123`

| User | Department | Role | Tenant |
|------|-----------|------|--------|
| alice.chen | Engineering | admin | AcmeCorp |
| bob.martinez | Engineering | editor | AcmeCorp |
| dave.thompson | HR | admin | AcmeCorp |
| frank.okonkwo | Legal | admin | AcmeCorp |
| eve.nakamura | Operations | admin | AcmeCorp |
| grace.liu | Engineering (AI/ML) | admin | AcmeCorp |
| sarah.mitchell | Legal | admin | AcmeCorp |
| janet.williams | Executive | admin | AcmeCorp |
| admin | Platform Engineering | admin | Platform |
| auditor.smith | External Audit | viewer | AuditPartners |

Full list: 28 users. Full directory: 10,000 users in PostgreSQL.

## Troubleshooting

### DeepSeek API key not set
```
litellm: AuthenticationError: invalid API key
```
**Fix**: Set `DEEPSEEK_API_KEY` in `infrastructure/.env` and restart litellm.

### Presidio image pull fails
```
mcr.microsoft.com/presidio-analyzer:latest: not found
```
**Fix**: Check internet. Presidio images are ~2GB each first pull. Be patient.

### Go build fails
```
go: go.mod requires go >= 1.25
```
**Fix**: `golang:alpine` Docker image includes latest Go. Should auto-resolve.

### Port conflicts
```
bind: address already in use
```
**Fix**: Free ports 80, 443, 3000, 3001, 3003, 3004, 4000, 5432, 6333, 6379, 8080-8085, 8500-8501, 9000-9001, 9090, 11434, 16686, 19092.

### Reset everything
```bash
docker compose -f infrastructure/docker-compose.yml down -v
rm -rf ./data/
```
