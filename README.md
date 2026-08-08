<p align="center">
  <img src="docs/screenshots/mainportal.png" alt="RAG Pipeline Portal" width="800">
</p>

# RAG Pipeline — Enterprise POC

**Production-grade RAG (Retrieval-Augmented Generation) pipeline.** Connect heterogeneous data sources → ingest, chunk, embed, index → chat with citations, ACL, and multi-tenant isolation. 20+ services on Docker Compose. Open-source enterprise stack.

<p align="center">
  <a href="#-what-it-does">Features</a> •
  <a href="#-screenshots">Screenshots</a> •
  <a href="#-quick-start">Quick Start</a> •
  <a href="##documentation">Docs</a> •
  <a href="#-tech-stack">Stack</a> •
  <a href="#-deployment">Deploy</a>
</p>

---

## 🧠 What It Does

| Capability | How |
|---|---|
| **Multi-source ingestion** | Nextcloud (WebDAV), Outline Wiki (REST), PostgreSQL, MinIO — one connector interface. Add new source types by implementing `SourceConnector` in Go. |
| **Flexible pipelines** | Per-tenant ingestion + query pipelines: pick chunker, embedding model, reranker, LLM. Chain stages visually in RAG Admin or via API. Binding precedence: instance > source-type > tenant default. |
| **Collection-per-scenario** | Each pipeline can target a separate Qdrant collection — e.g. `legal_docs` for compliance search, `engineering` for code/wiki search — all from the same cluster. |
| **ACL-aware retrieval** | Nextcloud group folders → `acl_tags` on chunks. Query-time pre-filter in Qdrant + BM25: tagged chunks visible only when user groups intersect. Fail-closed when ACL is on. |
| **Full + incremental crawl** | Trigger full crawl via API or let the **live-traffic crawler** intercept file access events from Nextcloud/Outline and re-crawl only changed documents automatically. |
| **PII redaction** | Microsoft Presidio pipeline: detect + redact PERSON, EMAIL, PHONE, IP, CREDIT_CARD, etc. per chunk, configurable per pipeline. |
| **Copilot chat with citations** | Multi-turn conversation with context compaction, inline citations (source type, page, snippet, score), streaming SSE, PostgreSQL-backed persistence. |
| **Citation confidence** | Each citation carries relevance score from reranker. Reranker model configurable per query pipeline. |
| **Multi-embedding** | Register any embedding model (ZhipuAI, OpenAI, local) in model registry. Bind different models to different collections/pipelines. |
| **Multi-tenant** | 3 pre-seeded tenants (AcmeCorp / AuditPartners / Platform), Keycloak SSO, JWT group claims → automatic ACL group resolution. |
| **Enterprise resilience** | Circuit breakers, rate limiting, semantic cache, smart query routing (cheap/standard/premium LLM tiers), structured JSON logging with correlation IDs. |
| **Observability** | Prometheus metrics, Grafana dashboards, Jaeger distributed tracing. Admin dashboard with tenant health snapshot. |

## 📸 Screenshots

### Copilot Chat — Ask your documents

Ask questions across all connected data sources. Inline citations with source type, snippet, and relevance score. Multi-turn with automatic context compaction.

<p align="center">
  <img src="docs/screenshots/copilot.png" alt="Copilot Chat UI" width="700">
</p>

### RAG Admin — Data Sources

Configure connectors for Nextcloud, Outline Wiki, PostgreSQL, and more. Folder-to-ACL-tag mapping. Per-source pipeline binding.

<p align="center">
  <img src="docs/screenshots/ragdatasources.png" alt="RAG Admin Data Sources" width="700">
</p>

### RAG Admin — Ingestion Pipeline

Visual pipeline editor. Click stages to swap chunkers, embedding models, redaction settings. Changes versioned on save.

<p align="center">
  <img src="docs/screenshots/ragingestionpipeline.png" alt="Ingestion Pipeline Config" width="700">
</p>

### RAG Admin — Query Pipeline & Models

Pick retrieval strategy, reranker, generation model. Model registry with multiple embedding + LLM backends.

<p align="center">
  <img src="docs/screenshots/querypipelineandmodel.png" alt="Query Pipeline and Model Config" width="700">
</p>

### Real Data Sources

The pipeline ingests real documents — not demo fixtures.

<table>
<tr>
<td width="50%"><b>Nextcloud</b> — 1,004 documents: RFCs, agent docs, tutorials, PDFs, Excel files, across group folders with ACL boundaries.</td>
<td width="50%"><b>Outline Wiki</b> — 231 documents: GDPR articles, Kubernetes internals, security checklists.</td>
</tr>
<tr>
<td><img src="docs/screenshots/nextcloud.png" alt="Nextcloud"></td>
<td><img src="docs/screenshots/outlinewiki.png" alt="Outline Wiki"></td>
</tr>
</table>

---

## 🚀 Quick Start

### Prerequisites
- Docker 24+ & Docker Compose v2
- 16GB+ RAM, 30GB free disk
- DeepSeek API key (LLM) + ZhipuAI API key (embedding)

### Setup

```bash
cp infrastructure/.env.example infrastructure/.env
# Fill in DEEPSEEK_API_KEY / ZHIPUAI_API_KEY

docker compose -f infrastructure/docker-compose.yml up -d
# Wait 2-3 min first time

bash scripts/health-check.sh
```

Open **http://localhost:6013** — the portal, admin page, and Copilot are all served through Traefik.

```bash
# Quick ingestion cycle
TENANT=00000000-0000-0000-0000-000000000001
API=http://localhost:6013/api/v1

# 1. Register a data source
curl -X POST $API/sources -H "Content-Type: application/json" -d '{
  "tenant_id": "'$TENANT'",
  "source_type": "nextcloud",
  "name": "AcmeCorp Documents",
  "config": {
    "base_url": "http://nextcloud:80",
    "username": "admin", "password": "changeme123",
    "folders": {"Engineering": "engineering", "Legal": "legal"}
  }
}'

# 2. Trigger full crawl
curl -X POST $API/ingest -H "Content-Type: application/json" -d '{
  "tenant_id": "'$TENANT'",
  "source_id": "SOURCE_UUID",
  "mode": "full"
}'

# 3. Query
curl -X POST $API/query -H "Content-Type: application/json" -d '{
  "tenant_id": "'$TENANT'",
  "query": "What is the data retention policy?",
  "stream": false
}'
```

---

### Cloud Deploy

```bash
cp infrastructure/.env.example infrastructure/.env
# Fill in DOMAIN + LETSENCRYPT_EMAIL + API keys

docker compose -f infrastructure/docker-compose.yml -f infrastructure/docker-compose.prod.yml up -d
```

Set DNS: `*.junshituan.com` → cloud host IP. Traefik handles TLS via existing Let's Encrypt certs.

---

## 📁 Architecture

```
Data Sources (Nextcloud, Outline, PostgreSQL, MinIO)
  → Ingestion API (Go) → MinIO (raw) / Redpanda (events)
    → Normalizer (parse + PII redact) → Chunker → Embedding → Indexer
      → Qdrant (vectors) + PostgreSQL (metadata + BM25)
        → Query API (Python) → LiteLLM → DeepSeek
          → Response + Citations (ACL-filtered)
```

Content: object storage & PostgreSQL. Redpanda carries lightweight envelopes (<1KB). Workers are independent consumers — scale each independently.

Full architecture: [docs/01-architecture.md](docs/01-architecture.md)

---

## 📖 Documentation

| Doc | |
|---|---|
| [01 — Architecture](docs/01-architecture.md) | Pipeline design, data flow, component interaction |
| [02 — Data Model](docs/02-data-model.md) | PostgreSQL schemas, Qdrant payloads, MinIO layout |
| [03 — API Design](docs/03-api-design.md) | REST API contracts, auth, error handling |
| [04 — Component Details](docs/04-component-details.md) | Deep-dive per service |
| [05 — Deployment](docs/05-deployment.md) | DevOps playbook, SSL, backup, scaling |
| [06 — Evaluation](docs/06-evaluation.md) | RAGAS benchmarks, eval methodology |

---

## 🔧 Tech Stack

| Layer | Technology |
|---|---|
| Gateway | Traefik v3 (routing, TLS, SSO path proxying) |
| Message Queue | Redpanda (Kafka-compatible, no ZooKeeper) |
| Vector DB | Qdrant (dense ANN + payload filtering) |
| Metadata DB | PostgreSQL 16 (BM25 full-text, document/chunk metadata) |
| Object Store | MinIO (S3-compatible, raw document storage) |
| LLM Gateway | LiteLLM → DeepSeek API |
| Embedding | ZhipuAI embedding-2 (pluggable via model registry) |
| PII Redaction | Microsoft Presidio (entity detection + anonymization) |
| Doc Parsing | Unstructured.io API |
| SSO | Keycloak (OIDC, multi-realm, group-based ACL) |
| Observability | Prometheus + Grafana + Jaeger |

## 🏗️ Project Structure

```
ragpipeline/
├── docs/                    # Design docs + screenshots
├── infrastructure/          # Docker Compose, Traefik, Keycloak, Postgres, Prometheus
├── services/
│   ├── ingestion-api/       # Go REST API + source connectors
│   ├── query-api/           # Python FastAPI — RAG orchestration + chat
│   ├── management-api/      # Go REST API — model/pipeline/tenant registry
│   ├── embedding-service/   # Python FastAPI — embedding proxy
│   ├── ingestion-workers/   # Python consumers (normalize, chunk, embed, index)
│   ├── portal/              # Static portal + RAG Admin SPA
│   └── chat-ui/             # Copilot chat SPA
├── lib/                     # Shared Go + Python libraries
├── evaluation/              # RAGAS eval suite
├── scripts/                 # Health checks, seed data
└── README.md
```

## 🔐 UI Access

| UI | Local URL | Prod URL |
|---|---|---|
| Portal | http://localhost:6013 | https://portal.junshituan.com |
| Copilot Chat | http://localhost:6013/copilot | https://copilot.junshituan.com |
| RAG Admin | http://localhost:6013/admin.html | https://portal.junshituan.com/admin.html |
| Keycloak | http://localhost:6010 | https://auth.junshituan.com |
| Adminer (DB) | http://localhost:6024 | — |
| Grafana | http://localhost:6020 | — |
| Jaeger | http://localhost:6021 | — |

---

## 📄 License

MIT — POC prototype. Not for production without security review.
