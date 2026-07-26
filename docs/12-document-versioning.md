# 12 — Document Versioning Design

## Problem

Current design: document re-ingestion silently overwrites old chunks. This breaks:

| Scenario | Failure |
|----------|---------|
| Auditor asks "What did the retention policy say in January?" | Old text gone. Can't answer. |
| New policy version has errors, need to roll back | Old chunks deleted. Can't revert. |
| Eve the SRE queries "When did this document last change?" | No version history. |
| Grace evaluates pipeline: "Did chunking change improve recall on doc X?" | Can't compare same doc across versions. |
| Frank's compliance: "Show me all versions of the GDPR policy" | Only current version exists. |

## Design

### Core principle: Keep old versions, cap the count

```
Document "retention-policy.txt"

Version 1 (Jan 2026)        Version 2 (Mar 2026)       Version 3 (Jul 2026)
┌─────────────────┐        ┌─────────────────┐        ┌─────────────────┐
│ status: archived │        │ status: superseded│       │ status: active   │
│ chunks: 12       │        │ chunks: 15       │        │ chunks: 14       │
│ hash: abc123     │        │ hash: def456     │        │ hash: ghi789     │
└─────────────────┘        └─────────────────┘        └─────────────────┘
     ▲                          ▲                          ▲
     │                          │                          │
     └──────────────────────────┼──────────────────────────┘
                                │
                     KEPT (up to max_versions=5)

Version 4 arrives → Version 1 deleted (oldest, limit reached)
```

### Schema Changes

#### `documents` table — add version columns

```sql
ALTER TABLE documents ADD COLUMN doc_version INTEGER NOT NULL DEFAULT 1;
ALTER TABLE documents ADD COLUMN content_hash VARCHAR(64);
ALTER TABLE documents ADD COLUMN version_status VARCHAR(16) DEFAULT 'active';
  -- 'active' | 'superseded' | 'archived'
ALTER TABLE documents ADD COLUMN superseded_at TIMESTAMPTZ;
ALTER TABLE documents ADD COLUMN version_metadata JSONB DEFAULT '{}';
  -- {superseded_by: "doc_id_v2", change_summary: "...", ...}

-- A document is identified by (source_ref, tenant_id) for versioning purposes
CREATE UNIQUE INDEX idx_docs_version ON documents(source_ref, tenant_id, doc_version);
-- Latest version lookup
CREATE INDEX idx_docs_latest ON documents(source_ref, tenant_id, doc_version DESC);
```

#### `chunks` table — add version

```sql
ALTER TABLE chunks ADD COLUMN doc_version INTEGER NOT NULL DEFAULT 1;
-- Chunk identity is now (doc_id, chunk_index, doc_version)
CREATE UNIQUE INDEX idx_chunks_version ON chunks(doc_id, chunk_index, doc_version);
```

#### Qdrant payload — add version

Each Qdrant point already has `doc_id` in payload. Add `doc_version`:
```json
{
  "doc_id": "uuid-v2",
  "doc_version": 3,
  "version_status": "active",
  ...
}
```

Payload index on `version_status` for fast filtering:
```
version_status: keyword
```

### Ingest Flow with Versioning

```
Document arrives from connector
       │
       ▼
┌──────────────────────────────────────────────┐
│ 1. Compute content hash (SHA-256)             │
│    hash = sha256(content_bytes)               │
└──────────────────────┬───────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────┐
│ 2. Check: does document already exist?        │
│    SELECT doc_version, content_hash            │
│    FROM documents                              │
│    WHERE source_ref = $ref AND tenant_id = $tid│
│    ORDER BY doc_version DESC LIMIT 1           │
│                                                │
│    NO MATCH → NEW document → version 1         │
│    HASH MATCH → DUPLICATE → skip (dedup)      │
│    HASH DIFFERS → NEW version → version N+1   │
└──────────────────────┬───────────────────────┘
                       │ (new version needed)
                       ▼
┌──────────────────────────────────────────────┐
│ 3. Mark old version as superseded             │
│    UPDATE documents                            │
│    SET version_status = 'superseded',          │
│        superseded_at = NOW()                   │
│    WHERE source_ref = $ref                     │
│      AND version_status = 'active'             │
└──────────────────────┬───────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────┐
│ 4. Create new document row (version N+1)      │
│    INSERT INTO documents (...)                 │
│    doc_version = N+1, version_status = 'active'│
└──────────────────────┬───────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────┐
│ 5. Normalize → chunk → embed → index          │
│    (same as current flow)                      │
│    All chunks tagged with doc_version = N+1   │
└──────────────────────┬───────────────────────┘
                       │
                       ▼
┌──────────────────────────────────────────────┐
│ 6. Enforce version limit                      │
│    SELECT COUNT(*) FROM documents              │
│    WHERE source_ref = $ref                     │
│    IF count > max_versions:                    │
│      DELETE oldest version (lowest doc_version)│
│      → Delete chunks from PG                   │
│      → Delete points from Qdrant               │
│      (by filter: doc_id=X AND doc_version=1)  │
│      → Log deletion to audit trail             │
└──────────────────────────────────────────────┘
```

### Query Flow with Versioning

```
Default behavior: search ONLY active versions
```

**Qdrant query** (default):
```json
{
  "vector": [...],
  "filter": {
    "must": [
      {"key": "version_status", "match": {"value": "active"}}
    ]
  },
  "limit": 50
}
```

**PostgreSQL query** (default):
```sql
SELECT ... FROM chunks c
JOIN documents d ON c.doc_id = d.id
WHERE c.tenant_id = $1
  AND c.tsv @@ query
  AND d.version_status = 'active'  -- ← only latest version
ORDER BY ts_rank(c.tsv, query, 32) DESC
LIMIT 50
```

**Time-travel query** (admin/audit):
```bash
# "What did the retention policy say on March 1, 2026?"
curl -X POST /api/v1/query -d '{
  "query": "data retention policy for financial records",
  "params": {
    "version_mode": "as_of",
    "as_of_date": "2026-03-01T00:00:00Z"
  }
}'
```

Implementation: find the document version where `created_at <= as_of_date AND (superseded_at > as_of_date OR superseded_at IS NULL)`, search only that version.

```sql
-- Which document version was active on date X?
SELECT id, doc_version FROM documents
WHERE source_ref = $ref
  AND created_at <= $as_of_date
  AND (superseded_at > $as_of_date OR superseded_at IS NULL)
ORDER BY doc_version DESC
LIMIT 1
```

**All-versions query** (admin/compliance):
```bash
# "Show me all versions of the GDPR policy"
curl -X POST /api/v1/query -d '{
  "query": "GDPR breach notification requirements",
  "params": {
    "version_mode": "all",
    "include_superseded": true
  }
}'
```

When `include_superseded: true`, skip the `version_status = 'active'` filter. Results include chunks from all versions, with `doc_version` in metadata so the user can see which version each chunk came from.

### Version Limit & Cleanup

```bash
# POC default: keep 5 versions
DOC_MAX_VERSIONS=5

# Production: compliance tenants may need more
# Per-tenant override in tenants.settings JSON:
# {"doc_max_versions": 10}
```

**Cleanup algorithm** (runs after each new version is indexed):

```
1. Count versions for this document
2. IF count <= max_versions → done
3. Find oldest version(s) to delete:
   - Sort by doc_version ASC
   - Take (count - max_versions) oldest
   - NEVER delete the "active" version (shouldn't happen, but guard)
4. For each version to delete:
   a. DELETE FROM chunks WHERE doc_id = $id AND doc_version = $v
   b. DELETE points FROM Qdrant WHERE doc_id = $id AND doc_version = $v
      (Qdrant: delete by payload filter)
   c. UPDATE documents SET version_status = 'archived', deleted_at = NOW()
      (keep the row for audit, mark as deleted)
   d. INSERT INTO audit_log:
      event_type: 'version_purged'
      details: {doc_ref, doc_version, reason: 'version_limit', max_versions: 5}
```

Soft-delete from Qdrant first (mark as archived), hard-delete from PG after 30-day grace period (configurable).

### What Happens During Re-Index?

User queries during re-index see a consistent state:

```
T0: Version 2 starts ingesting
    → Version 1 still "active"
    → All queries return Version 1 chunks ✅

T1: Version 2 chunks start indexing
    → Version 1 still "active"
    → New Version 2 chunks are created with version_status='pending'
    → Queries filter WHERE version_status='active'
    → Only Version 1 chunks returned ✅

T2: Version 2 fully indexed
    → BEGIN TRANSACTION:
        UPDATE version 1 SET version_status='superseded'
        UPDATE version 2 SET version_status='active'
      COMMIT
    → Atomic swap ✅
    → Queries now return Version 2 chunks

T3: Old version cleanup (if over limit)
    → Version 1 deleted from Qdrant + PG
```

The atomic swap (T2) ensures no window where 0 chunks are active.

### Version Metadata in Query Response

Every source citation includes version info:

```json
{
  "sources": [
    {
      "chunk_id": "...",
      "doc_id": "...",
      "title": "Data Retention Policy",
      "doc_version": 3,
      "version_status": "active",
      "content_snippet": "Financial records: 7 years...",
      "relevance_score": 0.94
    }
  ],
  "metadata": {
    "version_mode": "latest",
    "versions_available": {
      "total": 3,
      "active": 3,
      "superseded": 2
    }
  }
}
```

### Configuration

```json
{
  "pipeline_config": {
    "versioning": {
      "enabled": true,
      "max_versions": 5,
      "cleanup_grace_days": 30,
      "default_query_mode": "latest",
      "hash_algorithm": "sha256"
    }
  }
}
```

Per-tenant override in `tenants.settings`:
```json
{
  "versioning": {
    "max_versions": 10  // Legal tenant keeps more history
  }
}
```

### Edge Cases

| Edge case | Handling |
|-----------|----------|
| Document deleted by user | Mark all versions as `archived`. Keep 30 days for undo. Then purge. |
| Same content, different filename | Content hash match → dedup, NOT a new version. |
| Content changed but same filename | Hash differs → new version. Correct. |
| Mid-ingestion crash | New version stays `pending`. Old version stays `active`. Retry or cleanup. |
| Version limit = 1 | No history kept. Old version deleted immediately on update. (Not recommended.) |
| 100 versions of a doc in one day | Rate limit: max 1 new version per document per hour (configurable). Beyond that: skip or queue. |

### Impact on Other Components

| Component | Change |
|-----------|--------|
| **Normalizer** | Compute content hash. Check for existing doc. Assign version number. |
| **Chunker** | Tag chunks with `doc_version`. No other change. |
| **Indexer** | Qdrant points + PG rows include `doc_version` and `version_status`. Atomic swap on completion. Version cleanup after limit exceeded. |
| **Query API** | Default filter: `version_status=active`. New params: `version_mode`, `as_of_date`, `include_superseded`. |
| **Semantic cache** | Cache key includes `version_mode`. "latest" queries cache separately from "as_of" queries. |
| **Eval** | Eval datasets can pin document versions for reproducibility. |
| **Audit** | `version_purged` event type. Query log includes version info. |

### Storage Cost Estimate

With 5 versions per document, worst-case storage:

| Resource | 1 version | 5 versions | Delta |
|----------|-----------|-----------|-------|
| PG chunks rows | 100K | 500K | 5× |
| Qdrant points | 100K | 500K | 5× |
| Qdrant RAM (384d) | ~150MB | ~750MB | 5× |
| MinIO raw docs | 1GB | 5GB | 5× |

For an 8GB POC with 1,000 documents averaging 15 chunks each: ~3MB vectors. Even 5× is 15MB — negligible. Storage cost is not the bottleneck; search latency with more points might be. Qdrant ANN scales sub-linearly with point count.

### Discussion Questions

1. **Atomic swap granularity**: One transaction per document, or batch all documents in an ingestion job? Per-document is safer (smaller transactions). But if 100 docs updated in one job, 100 individual swaps.

2. **Version-aware semantic cache**: If version 2 of a doc changes the answer, should we invalidate cache entries that cited version 1? Or let TTL handle it? The cache `invalidate()` method could take a `doc_id` and clear all entries that reference it.

3. **Per-version chunk count differences**: V1 has 12 chunks, V2 has 15 chunks. The "same" paragraph might have different chunk_index between versions. Can't rely on chunk_index for cross-version comparison. Use content hash of individual chunks?

4. **Branching/merge?** Simple linear versions (1→2→3). No branching. If someone uploads a "fork" (alternative version), it's a different document (different source_ref).

5. **Version diff for audit?** Should we compute and store a diff between versions? "Version 3 added section 4.2 about email retention." Useful for auditors. But expensive to compute. Defer to post-POC.
