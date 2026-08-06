# 13 — Data Sources Design

## Data Source Categories

Three categories based on where the source of truth lives:

| # | Source | Source of Truth | How it enters | Connector |
|---|--------|----------------|---------------|-----------|
| 1 | **Outline Wiki** | Outline's PostgreSQL | PULL connector (cron / manual trigger) | `outline` connector (Go) |
| 2 | **Nextcloud** | Nextcloud files | PULL connector (manual trigger) | `nextcloud` connector (Go) |
| 3 | **Gitea** | Gitea's PostgreSQL | Webhook (PUSH) + Cron (PULL) | Webhook gateway (planned) |
| 4 | **SEC 10-K Filings** | **MinIO bucket** (static docs, no live platform) | Connector poll (PULL) | S3/MinIO connector |

> **MinIO's role**: Source of truth ONLY for static documents that have no live
> platform (SEC filings downloaded from the internet). For Outline, Nextcloud,
> and Gitea, MinIO stores a **backup copy** of raw content (disaster recovery),
> NOT the authoritative version. The authoritative version lives in each
> platform's own database.

```
┌─────────────────────────────────────────────────────────────────┐
│                    SOURCES OF TRUTH                              │
│                                                                  │
│  ┌──────────────────┐  ┌──────────────┐  ┌──────────────┐      │
│  │  Outline Wiki    │  │  Gitea       │  │  MinIO        │      │
│  │  (PostgreSQL)    │  │  (PostgreSQL)│  │  (S3 bucket)  │      │
│  │                  │  │              │  │               │      │
│  │  Pages, policies,│  │  Runbooks,   │  │  SEC filings, │      │
│  │  postmortems,    │  │  issues,     │  │  static docs  │      │
│  │  onboarding docs │  │  wiki pages  │  │               │      │
│  │                  │  │              │  │               │      │
│  │  ← LIVE, users   │  │  ← LIVE, devs│  │  ← STATIC,    │      │
│  │    edit here     │  │    push here │  │    downloaded │      │
│  └────────┬─────────┘  └──────┬───────┘  └──────┬───────┘      │
│           │                   │                  │               │
│           │  WEBHOOK          │  WEBHOOK         │  POLL         │
│           ▼                   ▼                  ▼               │
│  ┌──────────────────────────────────────────────────────────┐  │
│  │                  Ingestion Pipeline                       │  │
│  │        Normalizer → Chunker → Embed → Index              │  │
│  └──────────────────────────────────────────────────────────┘  │
│                              │                                   │
│                              ▼                                   │
│  ┌──────────────────────────────────────────────────────────┐  │
│  │  MinIO bucket: raw-backup                                 │  │
│  │  Backup copy of ALL raw content (disaster recovery)       │  │
│  │  NOT the source of truth. Stored AFTER parsing.            │  │
│  └──────────────────────────────────────────────────────────┘  │
└─────────────────────────────────────────────────────────────────┘
```

> **Current implementation status**: Outline and Nextcloud connectors are
> implemented and tested. Gitea and SEC connectors are design-phase placeholders.

---

## Source 1: Outline Wiki

### Connector: `outline` (Go)

Implemented in `services/ingestion-api/internal/connectors/outline_connector.go`.

### Discovery & Fetch
- Calls Outline REST API (`collections.list`, `documents.list`, `documents.info`).
- Pages through all documents in configured collections.
- Each page becomes one RawDocument with `content_type: text/markdown`.

### Configuration
```json
{
  "source_type": "outline",
  "name": "Outline Wiki",
  "config": {
    "api_base_url": "http://outline:3003",
    "public_url": "http://localhost:6030",
    "api_token": "ol_api_...",
    "collections": {
      "Engineering": "engineering",
      "Legal": "legal"
    }
  },
  "pipeline_id": "<optional-uuid>"
}
```
- `api_base_url`: internal Docker URL for API calls.
- `public_url`: browser-facing URL used for citation links.
- `collections`: maps Outline collection names to ACL tags.

### ACL Metadata
Each chunk receives `acl_tags` based on the collection it belongs to:
- `Engineering` collection → `["engineering"]`
- `Legal` collection → `["legal"]`

### Document Shape After Extraction
```json
{
  "source_type": "outline",
  "source_ref": "7d63c37d-87fb-420b-b637-35e846114157",
  "content_type": "text/markdown",
  "title": "GDPR Article 99",
  "metadata": {
    "acl_tags": ["legal"],
    "collection_id": "c2e3b8f9-e4aa-4dd1-98f9-51440098f3c0",
    "collection": "Legal",
    "url": "http://localhost:6030/doc/gdpr-article-99-WAoXjyw6mD",
    "classification": "internal"
  }
}
```

### Example Queries This Source Enables
| Query | Retrieval type |
|-------|---------------|
| "What is GDPR Article 99 about?" | Semantic NL question |
| "Explain Kubernetes Resource Quotas" | Semantic NL question |
| "Pod Security Admission enforce vs audit vs warn" | Concept lookup |

---

## Source 2: Nextcloud (Implemented)

### Connector: `nextcloud` (Go)

Implemented in `services/ingestion-api/internal/connectors/nextcloud_connector.go`.

### Discovery & Fetch
- Uses WebDAV to list files under configured group folders.
- Downloads files via WebDAV `GET`.
- ACL tag derived from the folder path (e.g. `Engineering/rfc-pdf/` → `engineering`).

### Configuration
```json
{
  "source_type": "nextcloud",
  "name": "Nextcloud Group Folders",
  "config": {
    "base_url": "http://nextcloud:80",
    "username": "admin",
    "password": "...",
    "folders": {
      "Engineering": "engineering",
      "Legal": "legal"
    }
  }
}
```

### Document Shape After Extraction
```json
{
  "source_type": "nextcloud",
  "source_ref": "Engineering/rfc-pdf/rfc9180.pdf",
  "content_type": "application/pdf",
  "title": "rfc9180.pdf",
  "metadata": {
    "acl_tags": ["engineering"],
    "nextcloud_file_id": "2602",
    "classification": "internal"
  }
}
```

---

### Why
Every US public company files 10-K annually. Content is exactly what enterprise
RAG systems search internally:

| 10-K Section | Maps to enterprise equivalent |
|-------------|------------------------------|
| Business description | Internal wiki, product documentation |
| Risk factors | Risk register, compliance docs |
| MD&A (management discussion) | Internal strategy docs, board decks |
| Financial statements | Financial reports, investor updates |
| Legal proceedings | Legal department records |

Realistic scenario: compliance officer asks "What risks did we disclose about
supply chain disruptions?" — same shape as 10-K risk factors section.

### Concrete Data Plan

```
Source: SEC EDGAR
Documents: 20 × 10-K filings from S&P 500 tech companies
           (AAPL, MSFT, GOOGL, AMZN, META, NVDA, CRM, ADBE, ORCL, IBM,
            CSCO, INTC, QCOM, AMD, UBER, ABNB, SNAP, TWLO, NET, PLTR)
Period: FY2025 filings
Size: ~50-200 pages each, ~10-50 pages of text after cleaning
Total: ~400-2000 pages → ~3,000-12,000 chunks
```

### Download Method

```bash
# Script: scripts/download-sec-filings.sh

# Uses sec-edgar-downloader (Python package)
pip install sec-edgar-downloader

python3 - << 'PYEOF'
from sec_edgar_downloader import Downloader
import os, shutil

dl = Downloader("ragpipeline", "admin@demo.local", "./sec_data")

tickers = [
    "AAPL","MSFT","GOOGL","AMZN","META","NVDA","CRM","ADBE","ORCL","IBM",
    "CSCO","INTC","QCOM","AMD","UBER","ABNB","SNAP","TWLO","NET","PLTR"
]

for ticker in tickers:
    dl.get("10-K", ticker, after="2025-01-01", before="2026-07-01", limit=1)

# Clean: extract text from HTML, strip boilerplate
# Upload to MinIO bucket "corporate-docs"
PYEOF
```

### Document Shape After Extraction

```
Title:          "Apple Inc. — Form 10-K — FY2025"
Content type:   text/plain (HTML stripped to clean text)
Sections:       Business, Risk Factors, MD&A, Financials, Legal
Avg length:     80,000 characters (~20,000 tokens)
Classification: public
Tags:           ["10-K", "SEC", "FY2025", ticker]
```

### Connector Mapping

```python
# s3_connector fetches from MinIO
# Normalizer parses:
{
  "source_type": "minio",
  "source_ref": "s3://corporate-docs/AAPL_10K_2025.txt",
  "content_type": "text/plain",
  "title": "Apple Inc. — Form 10-K — FY2025",
  "content_text": "(extracted full text)",
  "metadata": {
    "ticker": "AAPL",
    "filing_type": "10-K",
    "fiscal_year": 2025,
    "filing_date": "2025-10-31",
    "company_name": "Apple Inc.",
    "sector": "Technology",
    "classification": "public"
  }
}
```

### Example Queries This Source Enables

| Query | Retrieval type |
|-------|---------------|
| "What are Apple's primary risk factors?" | Semantic NL question |
| "AAPL revenue FY2025 vs FY2024" | Exact entity + number lookup |
| "Compare Google's AI strategy with Microsoft's" | Multi-hop, cross-document |
| "List all legal proceedings disclosed by NVIDIA" | Entity-anchored extraction |
| "Which companies disclosed supply chain risks in China?" | Cross-document aggregation |

---

## Source 2: Customer Support Tickets (Structured)

### Why
Every company with customers has a support system. Ticket data is structured,
has both keyword-heavy fields (ticket_id, product_name, error_code) and
natural language (customer description, resolution notes).

### Concrete Data Plan

```
Source: Synthetically generated (script-based, reproducible)
Format: PostgreSQL table `support_tickets`
Columns: id, ticket_id, customer_name, company, product, severity,
         subject, description, resolution, status, assignee,
         created_at, resolved_at, tags, classification
Volume: 500 tickets across 5 products, 3 severity levels, 20 customers
```

### Why Synthetic
Real support ticket datasets exist (Kaggle, data.world) but have licensing
issues and often contain real PII. Synthetic gives us:
- Controllable PII (deliberately insert some for redaction testing)
- Predictable query results (generate tickets with known answers)
- Reproducibility (anyone can run the script)
- Multi-product variety (show cross-product search)

### Generation Script Logic

```python
# scripts/generate-support-tickets.py

PRODUCTS = ["CloudPlatform", "DataPipeline", "AuthService", "MLStudio", "APIGateway"]
CUSTOMERS = ["Acme Corp", "Globex Inc", "Initech", "Umbrella Co", ...]
SEVERITIES = ["critical", "high", "medium", "low"]
TAGS = {
    "CloudPlatform": ["kubernetes", "docker", "networking", "scaling"],
    "DataPipeline": ["etl", "kafka", "redpanda", "schema", "latency"],
    ...
}

# Template-based generation with variation:
templates = [
    {
        "subject": "{product} deployment failing with error {error_code}",
        "description": "We're seeing {error_code} when deploying {product} v{version} "
                       "on {env}. The logs show {log_snippet}. This started after "
                       "{trigger}. Impact: {impact}.",
        "resolution": "Root cause: {root_cause}. Applied {fix}. "
                      "RCA document: {rca_link}. Monitoring for {monitoring_period}.",
    },
    # ... 8-10 templates covering: deployment failure, data inconsistency,
    #     auth issue, performance degradation, billing question, feature request,
    #     access permission, integration problem
]

# Generate with random parameter substitution
# Insert known PII in ~5% of tickets (for redaction testing)
#   e.g. "Customer contact: john.smith@acme.com, +1-555-0123"
```

### Table Schema

```sql
CREATE TABLE support_tickets (
    id              UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    ticket_id       VARCHAR(16) NOT NULL UNIQUE,  -- "TKT-2026-04521"
    customer_name   VARCHAR(128),
    company         VARCHAR(128),
    product         VARCHAR(64),
    severity        VARCHAR(16),
    subject         TEXT,
    description     TEXT,
    resolution      TEXT,
    status          VARCHAR(32) DEFAULT 'resolved',
    assignee        VARCHAR(128),
    tags            TEXT[],
    classification  VARCHAR(32) DEFAULT 'internal',
    created_at      TIMESTAMPTZ DEFAULT now() - INTERVAL '90 days' * random(),
    resolved_at     TIMESTAMPTZ,
    metadata        JSONB DEFAULT '{}'
);

-- Full-text search
ALTER TABLE support_tickets ADD COLUMN tsv tsvector
    GENERATED ALWAYS AS (
        setweight(to_tsvector('english', coalesce(subject, '')), 'A') ||
        setweight(to_tsvector('english', coalesce(description, '')), 'B') ||
        setweight(to_tsvector('english', coalesce(resolution, '')), 'C')
    ) STORED;
CREATE INDEX idx_tickets_fts ON support_tickets USING GIN(tsv);
```

### Connector Mapping

```python
# postgres_connector fetches from support_tickets table
# Normalizer maps to unified schema:
{
  "source_type": "postgres",
  "source_ref": "pg://ragpipeline/support_tickets/TKT-2026-04521",
  "content_type": "application/json",
  "title": "[TKT-2026-04521] CloudPlatform deployment failing with error E5001",
  "content_text": "Subject: CloudPlatform deployment failing...\nDescription: We're seeing E5001...\nResolution: Root cause: DNS misconfiguration...",
  "metadata": {
    "ticket_id": "TKT-2026-04521",
    "product": "CloudPlatform",
    "severity": "critical",
    "customer": "Acme Corp",
    "status": "resolved",
    "assignee": "Bob Martinez",
    "tags": ["kubernetes", "deployment", "networking"],
    "classification": "internal"
  }
}
```

### Example Queries This Source Enables

| Query | Retrieval type |
|-------|---------------|
| "TKT-2026-04521 resolution" | Exact ID lookup (BM25 wins) |
| "E5001 error fix" | Error code — keyword (BM25 wins) |
| "How was the CloudPlatform DNS issue resolved?" | Semantic NL (vector wins) |
| "What critical tickets did Acme Corp file this quarter?" | Entity + filter |
| "deployment failures in kubernetes environment" | Mixed: keyword + semantic |

---

## How Implemented Sources Complement Each Other

Real enterprise query that spans both implemented sources:

```
User: "What are our Kubernetes resource quota policies and where are they documented?"

This query pulls from BOTH sources:
  Source 1 (Outline Wiki): Engineering collection → concept doc "Resource Quotas"
  Source 2 (Nextcloud): Engineering/rfc-pdf/ or runbooks → operational policy PDF

The hybrid retriever searches the shared `general` vector space:
  dense: "Resource Quotas" concept from Outline
  sparse: "quota" / "namespace" / "hard limits" from both sources
  fusion: RRF merges ranks, deduplicates by chunk_id
```

### BM25 vs Dense Split by Source

| Source | BM25 advantage | Dense advantage |
|--------|---------------|-----------------|
| Outline Wiki | Page titles, exact Kubernetes concept names | "explain resource quotas", "how do quotas work" |
| Nextcloud files | File names ("rfc9180.pdf"), error codes, section headers | "what is HPKE", "Pod Security Admission policy" |

This is exactly why auto-weight fusion matters — the same query might need different
alpha values depending on which source it hits.

> **Note**: SEC 10-K and support-ticket sources described below are design-phase
> placeholders and not yet implemented or seeded.

---

## Data Volume & Chunking Estimate (Implemented Sources)

```
Source 1 (Nextcloud):
  ~1,000 files × ~50KB text each = ~50MB raw text
  × ~50 chunks per file = ~50,000 chunks
  Qdrant: ~50,000 × 1024d × 4 bytes = ~200MB vectors

Source 2 (Outline Wiki):
  ~230 pages × ~15KB text each = ~3.5MB raw text
  × ~6 chunks per page = ~1,400 chunks
  Qdrant: ~1,400 × 1024d × 4 bytes = ~5.7MB vectors

Total: ~51,400 chunks, ~206MB vectors
```

> Dimension used in production POC is **1024** (`zhipu-embedding-2`), not 384.
> Still easily fits on a local 8GB machine.

Easily fits on 8GB local machine. Even with 5 versions of SEC filings, total
is < 10MB vectors. System overhead is the bottleneck, not data volume.

---

## Download & Seed Script

### One Script to Rule Them All

```bash
# scripts/seed-all-data.sh
#
# 1. Downloads SEC 10-K filings for 20 companies → ./sec_data/
# 2. Extracts clean text from HTML → ./sec_data_clean/
# 3. Uploads to MinIO: corporate-docs bucket
# 4. Generates 500 synthetic support tickets → PostgreSQL support_tickets table
# 5. Registers both data sources via Management API
# 6. Triggers full ingestion for both sources
#
# All idempotent. Safe to run multiple times.
```

### SEC Download — Reliable Method

Two options:

**Option A: `sec-edgar-downloader` (Python)**
- Simpler, handles EDGAR rate limiting
- Downloads raw HTML, needs cleaning
- Cached in data directory

**Option B: Direct SEC EDGAR API (curl + jq)**
- No Python dependency
- More fragile (SEC rate limits aggressively)
- Need CIK lookup first

**Recommendation**: Option A (sec-edgar-downloader). Python is already in the
stack. The script runs as a one-time setup, not inside Docker.

### Support Ticket Generation — Reproducible

```python
# scripts/generate-tickets.py
# Uses Python's random module with fixed seed for reproducibility
# Output: SQL INSERT statements or direct PG insertion
# Same seed → same tickets every time
# Change seed → fresh dataset

SEED = 42  # Fixed for demo reproducibility
```

### Connector Registration (via API after data is seeded)

```bash
# Register SEC filings source
curl -X POST http://localhost/api/v1/sources -d '{
  "tenant_id": "...",
  "source_type": "minio",
  "name": "SEC 10-K Filings",
  "config": {
    "endpoint": "minio:9000",
    "bucket": "corporate-docs",
    "prefix": "sec-filings/",
    "file_extensions": [".txt"],
    "recursive": true
  }
}'

# Register support tickets source
curl -X POST http://localhost/api/v1/sources -d '{
  "tenant_id": "...",
  "source_type": "postgres",
  "name": "Customer Support Tickets",
  "config": {
    "host": "postgres",
    "port": "5432",
    "dbname": "ragpipeline",
    "user": "ragadmin",
    "password": "changeme_rag_2024",
    "table": "support_tickets",
    "id_column": "id",
    "text_columns": ["subject", "description", "resolution"]
  }
}'
```

---

## Sample Queries for Demo

### Source 1 Demo (SEC Filings)

```bash
# Simple lookup
"What is Apple's revenue for fiscal 2025?"
# → BM25 finds "revenue" + "fiscal 2025", vector finds "net sales" synonym

# Risk analysis
"What cybersecurity risks did tech companies disclose?"
# → Dense vector: "cybersecurity" matches "data breach", "ransomware", "hacking"

# Entity-anchored
"What did NVIDIA say about AI chip export restrictions?"
# → BM25 exact match: "NVIDIA", "export restrictions"
```

### Source 2 Demo (Tickets)

```bash
# Ticket lookup
"What was the resolution for TKT-2026-04521?"
# → BM25 wins: exact ticket ID match

# Error investigation
"E5001 deployment errors in CloudPlatform"
# → BM25: "E5001" exact. Vector: "deployment failing" ≈ "deployment errors"

# Customer history
"Show me all critical incidents for Acme Corp"
# → Metadata filter: severity=critical, customer=Acme Corp
```

### Cross-Source Demo (Agentic)

```bash
"Compare the cloud infrastructure risks disclosed in our vendors' 10-Ks
 with the actual CloudPlatform incidents we experienced this year"
# → Agent decomposes:
#    1. search("cloud infrastructure risk factors 10-K")
#    2. search("CloudPlatform critical incidents 2026")
#    3. synthesize comparison
```

---

## Discussion Questions

1. **SEC filings enough?** 20 tech companies is Silicon Valley-centric. Should we add
   non-tech (JPM, WMT, XOM) for diversity? Their risk factors are very different.

2. **Synthetic ticket quality**: Template-based generation creates realistic-enough
   tickets, but they lack the messiness of real human-written descriptions. Should we
   use a small LLM to "mess them up" (add typos, inconsistent terminology, rambling)?

3. **Third source?** Should we add a third source for demo variety? Options:
   - Internal wiki / runbooks (markdown files) — more unstructured
   - Employee directory (structured) — ACL testing (who can see whose info)
   - Product catalog (semi-structured) — faceted search testing

4. **Data freshness**: Should we bake the download into Docker build (cached layer),
   or always download fresh on `seed-all-data.sh`? SEC filings change annually.
   Cached is faster for demo. Fresh is more realistic.

5. **PII in synthetic data**: We should deliberately insert fake PII (fake emails,
   fake phone numbers) into ~5% of support tickets. This tests:
   - Ingest-time PII redaction (Layer 1)
   - Query-time PII redaction (Layer 2)
   - Frank's audit scenario (PII detection report)
   All using realistic-but-fake data. Good approach?
