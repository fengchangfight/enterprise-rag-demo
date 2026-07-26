# 18 — Implementation Plan & Current Status

## What's Running Now

```
23 services, 1 docker-compose.yml, no overlay files.
LLM: DeepSeek API (cloud). Embedding: ZhipuAI embedding-2 (cloud).
Zero local GPU needed. ~3GB RAM total.
```

| Service | Container | Status | Port |
|---------|----------|--------|------|
| PostgreSQL | rag-postgres | healthy | 5432 |
| Redpanda | rag-redpanda | healthy | 19092 |
| Redpanda Console | rag-redpanda-console | running | 8085 |
| MinIO | rag-minio | healthy | 9000/9001 |
| Qdrant | rag-qdrant | running | 6333/6334 |
| Keycloak | rag-keycloak | running | 8081 |
| Redis | rag-redis | healthy | 6379 |
| OpenFGA | rag-openfga | healthy | 8082/3002 |
| LiteLLM | rag-litellm | healthy | 4000 |
| Presidio Analyzer | rag-presidio-analyzer | healthy | 8500 |
| Presidio Anonymizer | rag-presidio-anonymizer | healthy | 8501 |
| Prometheus | rag-prometheus | running | 9090 |
| Jaeger | rag-jaeger | running | 16686 |
| Grafana | rag-grafana | running | 3000 |
| Traefik | rag-traefik | running | 80/8080 |
| Ingestion API | rag-ingestion-api | healthy | 8100 |
| Query API | rag-query-api | healthy | 8200 |
| Management API | rag-management-api | healthy | 8300 |
| Embedding Service | rag-embedding-service | healthy | 8400 |
| Normalizer Worker | rag-normalizer-worker | running | — |
| Chunker Worker | rag-chunker-worker | running | — |
| Embedding Worker | rag-embedding-worker | running | — |
| Indexer Worker | rag-indexer-worker | running | — |

**+ 2 content platforms:**
| Outline Wiki | rag-outline | running | 3003 |
| Gitea | rag-gitea | running | 3004 |

**+ 2 setup containers (profile: setup):**
| User Generator | rag-user-generator | on-demand | — |
| ACL Seeder | rag-acl-seeder | on-demand | — |

## Data That Exists

| What | Count | Where |
|------|-------|-------|
| Tenants | 3 | PostgreSQL (AcmeCorp, AuditPartners, Platform) |
| Users | 6,070 | PostgreSQL (10K targeted, duplicates deduped) |
| Representative Keycloak users | 28 | Keycloak realm (alice.chen, bob.martinez, dave.thompson, frank.okonkwo, ...) |
| Org groups | 40+ | PostgreSQL (divisions, departments, teams) |
| OpenFGA ACL tuples | 0 | Not yet seeded |
| Documents ingested | 0 | Not yet ingested |
| Qdrant collections | 0 | Created on first ingest |

## What Changed From Original Design

| Original | Current | Why |
|----------|---------|-----|
| Ollama 8B local | DeepSeek API (deepseek-v4-pro) | Save 6GB RAM, better quality |
| all-MiniLM-L6-v2 local embedding | ZhipuAI embedding-2 API | Save 600MB RAM, faster |
| 6 tenants by division | 3 tenants (legal boundaries) | Cross-dept access is normal in companies |
| 12GB/8GB overlay profiles | Single docker-compose.yml | No profiles needed without Ollama |
| Docker named volumes | Bind mounts to ./data/ | Survives `down -v` |
| Traefik Docker provider | Traefik file provider | Docker socket broken on Windows |
| pgvector extension | double precision[] column | pgvector unavailable in image |
| curl-based health checks | Python/tcp-based or removed | Minimal images lack curl |

## Current Startup Command

```bash
cd ragpipeline

# Set API keys
cp infrastructure/.env.example infrastructure/.env
# Edit: DEEPSEEK_API_KEY=sk-...  ZHIPU_API_KEY=...

# Start everything
docker compose -f infrastructure/docker-compose.yml up -d

# First-time setup (run once)
docker compose -f infrastructure/docker-compose.yml --profile setup run --rm user-generator
docker exec -i rag-postgres psql ... < (generated SQL)
docker run --rm --network ragpipeline_ragpipeline-net openfga/openfga migrate ...
docker compose -f infrastructure/docker-compose.yml --profile setup run --rm acl-seeder
```

> **Important**: After `down -v`, OpenFGA migrations must be re-run.
> See troubleshooting section in `05-deployment.md`.

## Production Migration Path

| POC | → | Production | Change |
|-----|---|------------|--------|
| docker-compose.yml | → | K8s manifests / Helm | Deployment layer |
| .env file | → | Vault / K8s Secrets | Secret management |
| DeepSeek API | → | Any LiteLLM-supported provider | Config change |
| ZhipuAI embedding | → | Any embedding API or local model | Config change |
| Keycloak local | → | Okta / Azure AD | OIDC endpoint config |
| PostgreSQL local | → | RDS / Cloud SQL | Connection string |
| Qdrant single node | → | Qdrant Cloud / cluster | Connection string |
| MinIO local | → | AWS S3 | Endpoint config |
| OpenFGA single | → | OpenFGA cluster / Auth0 FGA | Connection string |
| Outline Wiki | → | Confluence | Connector API change |
| Gitea | → | GitHub Enterprise / GitLab | Connector API change |
| Traefik file provider | → | Traefik IngressRoute (K8s CRD) | Config format |
| Bind mounts | → | PVC / EBS | Storage class |

Zero code changes required. Only deployment config and connection strings.

## Next Steps

- [ ] Seed content into Outline Wiki (policies, runbooks, postmortems)
- [ ] Seed content into Gitea (repos, issues, wiki pages)  
- [ ] Run ACL seeder (200K+ OpenFGA tuples)
- [ ] Register data sources via Ingestion API
- [ ] Trigger full ingestion (70+ documents → ~3000 chunks)
- [ ] Verify ACL enforcement (cross-department deny, cross-tenant deny)
- [ ] Verify PII redaction (Layer 1 at ingest, Layer 2 at query)
- [ ] Verify semantic cache (repeat queries 40x faster)
- [ ] Verify hybrid search (BM25 + dense, auto-weight)
- [ ] Build chat UI (React frontend)
- [ ] Full demo dry-run per `09-demo-runbook.md`
