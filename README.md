# RAG Pipeline — Enterprise POC

Production-grade RAG (Retrieval-Augmented Generation) pipeline prototype.
Full ingestion → query flow with 20+ Docker Compose services.
All open-source enterprise components.

## Architecture

```
Data Sources (Nextcloud group folders)
  → Connector (ingestion-api) → raw files to MinIO, refs to Redpanda
    → Normalizer (parse + PII redact) → Chunker → Embedding → Indexer
      → Qdrant (vectors) + PostgreSQL (metadata + full text)
        → Query API → LiteLLM → DeepSeek API
          → Response + Sources
```

Content never travels through the message bus: the connector uploads raw
files to MinIO (`raw-documents` bucket) and only a `content_ref` envelope
(<1KB) is published to `raw.documents`; downstream topics carry IDs only,
with document/chunk content stored in PostgreSQL.

See [docs/01-architecture.md](docs/01-architecture.md) for full architecture.

## Quick Start (Local Dev)

### Prerequisites
- Docker 24+ & Docker Compose v2
- 16GB+ RAM, 30GB free disk
- Windows: Docker Desktop with WSL2

### Setup

```bash
# 1. Copy environment
cp infrastructure/.env.example infrastructure/.env
#    Fill in DEEPSEEK_API_KEY / ZHIPUAI_API_KEY (cloud LLM + embedding)

# 2. Start all services
docker compose -f infrastructure/docker-compose.yml up -d

# 3. Wait for services (2-3 min first time)
docker compose -f infrastructure/docker-compose.yml ps

# 4. Health check
bash scripts/health-check.sh
```

### Cloud Production

```bash
# On cloud host with domain DNS configured:
cp infrastructure/.env.example infrastructure/.env
# Fill in API keys + DOMAIN + LETSENCRYPT_EMAIL

docker compose -f infrastructure/docker-compose.yml -f infrastructure/docker-compose.prod.yml up -d
```

See [docs/05-deployment.md](docs/05-deployment.md) for full deployment guide.

### Quick Ingestion & Query

All APIs go through the Traefik gateway at `http://localhost:6013` (local) or `https://portal.junshituan.com` (cloud).
The same flows are available in the **RAG Admin** page (see UI Access below).

```bash
TENANT=00000000-0000-0000-0000-000000000001
API=http://localhost:6013/api/v1

# 1. Register a Nextcloud source (group folders; folder boundary = ACL tag)
curl -X POST $API/sources -H "Content-Type: application/json" -d "{
  \"tenant_id\": \"$TENANT\",
  \"source_type\": \"nextcloud\",
  \"name\": \"Nextcloud Group Folders\",
  \"config\": {
    \"base_url\": \"http://nextcloud:80\",
    \"username\": \"admin\",
    \"password\": \"changeme123\",
    \"folders\": {\"Engineering\": \"engineering\", \"Legal\": \"legal\"}
  }
}"

# 2. Trigger a full crawl (async; filter.folder / filter.limit optional)
curl -X POST $API/ingest -H "Content-Type: application/json" -d "{
  \"tenant_id\": \"$TENANT\",
  \"source_id\": \"SOURCE_UUID\",
  \"mode\": \"full\"
}"

# 3. Poll job status
curl $API/ingest/JOB_UUID/status

# 4. Query
curl -X POST $API/query -H "Content-Type: application/json" -d "{
  \"tenant_id\": \"$TENANT\",
  \"query\": \"What is the data retention policy?\",
  \"stream\": false
}"
```

### Ingestion configuration

Chunking / embedding / PII-redaction parameters live in the default
pipeline's `pipeline_config.ingestion` block (PostgreSQL
`pipeline_registry`). The **RAG Admin** page (`/admin.html`, requires
Keycloak login with the `rag-admin` role) provides a visual pipeline
editor: ingestion and query chains rendered as clickable stage cards —
click a node to pick a module and edit its parameters, no raw JSON
needed. Nodes are assembled from *standard modules* only: models come
from the `model_registry` (Module Registry section on the same page),
strategies come from the capability catalog (`GET /api/v1/modules/catalog`).
Saving validates both client-side and server-side (422 with per-node
field errors) and creates a new pipeline version. The admin page
deliberately does not browse individual documents: per-document
ingestion status is inspected via **Adminer** (see UI Access below;
server `postgres`, database `ragpipeline`, tables `documents` /
`chunks` / `ingestion_jobs`).

Pipelines bind to sources with the precedence
**instance override > source-type binding > tenant default**: a source
type (e.g. `nextcloud`) binds one pipeline for all its instances
(`PUT /api/v1/pipeline-bindings`), a single instance may override via
`pipeline_name` in its config, and everything else falls back to the
tenant's default pipeline. Workers reload pipeline config every 60s;
env vars (`CHUNK_SIZE_CHARS`, `CHUNK_OVERLAP_CHARS`,
`EMBEDDING_BATCH_SIZE`, `REDACTION_ENABLED`) override it.

```json
"ingestion": {
  "chunking":  {"chunk_size_chars": 2048, "chunk_overlap_chars": 512},
  "embedding": {"model": "zhipu-embedding-2", "batch_size": 32},
  "redaction": {"enabled": true, "classifications": ["public", "internal"],
                "entities": ["PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "..."]}
}
```

### Access control (ACL)

OpenFGA has been removed (overkill for this POC). ACL is now simple
tag-based filtering, applied as a **pre-filter** at retrieval time:

- **Crawl time**: each Nextcloud group folder maps to an `acl_tags` label
  (e.g. `engineering`, `legal`) stored on every chunk in PostgreSQL
  (`chunks.acl_tags`) and in the Qdrant payload.
- **Query time**: both Qdrant dense ANN and PostgreSQL BM25 apply the ACL
  filter before returning candidates:
  - untagged chunks are visible to everyone;
  - tagged chunks are visible only when the user's groups intersect the
    chunk's tags (OR logic).
- User groups in the POC come from the `X-User-Groups` header or
  `user_groups` in the query body; production should source them from
  Keycloak JWT claims.
- No groups + `ACL_ENABLED=true` (default) → fail-closed: only untagged
  chunks pass. Set `ACL_ENABLED=false` to disable filtering entirely.
- A local `ACLFilter` in `query-api` remains as a defensive secondary check.

## Tech Stack

| Component | Technology | Host Port |
|-----------|-----------|-----------|
| API Gateway | Traefik v3 | 6013 (web), 6015 (dashboard) |
| Message Queue | Redpanda (Kafka API) | 6006 |
| Vector DB | Qdrant | 6002/6003 |
| Metadata DB | PostgreSQL 16 | 6000 |
| Object Storage | MinIO (S3 API) | 6004/6005 |
| SSO | Keycloak | 6010 |
| LLM Gateway | LiteLLM → DeepSeek API | 6016 |
| Embedding | ZhipuAI embedding-2 (cloud) | 8400 (internal) |
| PII Redaction | Microsoft Presidio | 6017/6018 |
| Doc Parsing | Unstructured.io API | 6025 |
| Observability | Prometheus, Grafana, Jaeger | 6019, 6020, 6021 |

## Services

| Service | Language | Port | Purpose |
|---------|----------|------|---------|
| ingestion-api | Go | 8100 | Ingestion REST API + connectors (Nextcloud WebDAV, MinIO, PostgreSQL) |
| query-api | Python | 8200 | RAG query orchestration |
| management-api | Go | 8300 | Model/prompt/pipeline registry |
| embedding-service | Python | 8400 | ZhipuAI embedding proxy |
| normalizer-worker | Python | — | Parse (Unstructured) → PII redact → unified schema |
| chunker-worker | Python | — | Sliding window chunking (configurable) |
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

### Local Dev (http://localhost)

| UI | URL | Credentials |
|----|-----|-------------|
| Portal (Home) | http://localhost:6013 | — |
| RAG Admin | http://localhost:6013/admin.html | Keycloak SSO |
| Chat UI | http://localhost:6013/chat/ | Keycloak SSO |
| Traefik Dashboard | http://localhost:6015 | — |
| Redpanda Console | http://localhost:6008 | — |
| MinIO Console | http://localhost:6005 | minioadmin / changeme_minio_2024 |
| Keycloak Admin | http://localhost:6010 | admin / changeme_keycloak_2024 |
| Grafana | http://localhost:6020 | admin / changeme_grafana_2024 |
| Jaeger | http://localhost:6021 | — |
| Adminer (PostgreSQL) | http://localhost:6024 | ragadmin / changeme_rag_2024 |

### Cloud Prod (https://*.junshituan.com)

| UI | URL | Credentials |
|----|-----|-------------|
| Portal (Home) | https://portal.junshituan.com | — |
| Chat UI | https://copilot.junshituan.com | Keycloak SSO |
| RAG Admin | https://portal.junshituan.com/admin.html | Keycloak SSO |
| Keycloak Admin | https://portal.junshituan.com/admin | admin / changeme_keycloak_2024 |

## Project Structure

```
ragpipeline/
├── docs/                     # Design documents
├── infrastructure/           # Docker Compose + configs
│   ├── docker-compose.yml
│   ├── postgres/init/        # SQL schemas + seed data
│   ├── keycloak/             # Realm config
│   ├── litellm/              # LLM routing
│   ├── prometheus/           # Metrics config
│   └── grafana/              # Dashboards
├── services/
│   ├── ingestion-api/        # Go REST API + connectors
│   ├── query-api/            # Python FastAPI
│   ├── management-api/       # Go REST API
│   ├── embedding-service/    # Python FastAPI
│   ├── ingestion-workers/    # Python consumers
│   ├── crawler/              # Standalone Nextcloud crawler (manual/debug)
│   ├── portal/               # Static portal + RAG Admin page
│   └── chat-ui/              # Static chat UI
├── lib/
│   ├── go-common/            # Go shared models
│   └── py-common/            # Python schemas + Kafka client
├── evaluation/               # RAGAS eval runner
├── scripts/                  # Setup + sample data
└── README.md
```

## Multi-Tenancy

Three pre-seeded tenants (AcmeCorp / AuditPartners / Platform) and 28
representative users in the Keycloak `acmecorp` realm (e.g. alice.chen —
admin). See [docs/16-enterprise-directory.md](docs/16-enterprise-directory.md)
for the full directory model and [docs/17-tenant-model.md](docs/17-tenant-model.md)
for tenant boundaries.

## License

MIT — POC prototype. Not for production without security review.
