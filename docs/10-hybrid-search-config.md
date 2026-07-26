# 10 — Hybrid Search Configuration Guide

## Overview

The hybrid retriever combines two search strategies:

| Strategy | Engine | Strengths | Weaknesses |
|----------|--------|-----------|------------|
| **BM25** (sparse) | PostgreSQL `ts_rank` | Exact IDs, codes, names, rare terms | Misses synonyms, paraphrases |
| **Dense** (vector) | Qdrant ANN | Semantic meaning, synonyms, NL questions | Misses exact matches on rare codes |

Three fusion methods, pick per pipeline or per query.

---

## Fusion Methods

### 1. `weighted_score` — Explicit Alpha Control

```
final_score = alpha × dense_normalized + (1-alpha) × sparse_normalized
```

| alpha | Behavior | Use case |
|-------|----------|----------|
| `1.0` | Pure vector | Explain, summarize, NL questions |
| `0.7` | Vector-biased (default) | General-purpose RAG |
| `0.5` | Equal blend | Mixed queries |
| `0.3` | BM25-biased | Code/ticket lookup, error messages |
| `0.0` | Pure BM25 | Exact string match, IDs |

**Pipeline config:**
```json
{
  "retriever": {
    "fusion": {
      "method": "weighted_score",
      "alpha": 0.25,
      "final_k": 20
    }
  }
}
```

**Query-level override (per request):**
```bash
curl -X POST /api/v1/query -d '{
  "query": "ticket SEC-1423",
  "params": {
    "retriever": {
      "fusion": {"method": "weighted_score", "alpha": 0.1}
    }
  }
}'
```

### 2. `reciprocal_rank_fusion` — Rank-Based Merging

```
rrf_score = 1/(k_dense + rank_dense) + 1/(k_sparse + rank_sparse)
```

Lower `k` = higher weight for that side.

| k_dense | k_sparse | Effect |
|---------|----------|--------|
| 60 | 60 | Equal weight (default) |
| 30 | 60 | Dense has ~2× weight |
| 60 | 30 | Sparse has ~2× weight |
| 10 | 60 | Dense dominates heavily |

RRF is more robust when score distributions differ wildly between sides.
Less sensitive to outliers than weighted_score.

**Pipeline config:**
```json
{
  "retriever": {
    "fusion": {
      "method": "reciprocal_rank_fusion",
      "k_dense": 30,
      "k_sparse": 60,
      "final_k": 20
    }
  }
}
```

### 3. `auto_weight` — Automatic Per-Query Decision

The **classifier** analyzes each query and decides alpha.

#### Decision Factors

| Factor | Signal | Effect on alpha |
|--------|--------|-----------------|
| Query length ≤3 words | Short, likely keyword | α −0.15 |
| Query length ≥15 words | Long, likely NL | α +0.15 |
| Ticket IDs (`SEC-1423`, `BUG-9901`) | Exact match needed | α −0.30 |
| Named entities (John Smith) | Person names | α −0.15 |
| Pure numbers (4521) | IDs, amounts | α −0.15 |
| Acronyms (GDPR, SaaS) | Domain terms | α −0.15 |
| Question words (what, how, why) | Natural language | α +0.20 |
| Explain/describe/compare | Reasoning needed | α +0.20 |
| Ends with `?` | Explicit question | α +0.05 |
| Long rare words (>8 chars) | Specific terms | α −0.15 |
| Both keyword AND NL signals | Complex query | α +0.05 |

#### Configurable Parameters

```json
{
  "retriever": {
    "fusion": {
      "method": "auto_weight",
      "final_k": 20,
      "auto_config": {
        "min_alpha": 0.3,           // Never go below 30% vector
        "max_alpha": 0.85,          // Never go above 85% vector
        "default_alpha": 0.6,       // Starting point (slight vector bias)
        "keyword_bias_strength": 0.3 // How strongly keywords push to BM25
      }
    }
  }
}
```

#### Auto-Weight Examples

| Query | Analysis | α (auto) | Result |
|-------|----------|----------|--------|
| `"PTO policy"` | 2 words, acronym | 0.35 | BM25-biased |
| `"SEC-1423"` | Ticket ID | 0.30 | Heavy BM25 |
| `"What is our data retention policy for financial records?"` | 10 words, question, NL | 0.78 | Vector-biased |
| `"explain the GDPR compliance requirements for data breach notification"` | 10 words, explain+GDPR signals | 0.65 | Slight vector |
| `"error code 500 in service-a after deploy v2.3.1"` | Code+version signals | 0.35 | BM25-biased |

---

## Pre-Built Pipelines (Seed Data)

Three pipelines come pre-configured:

| Pipeline | Fusion | Alpha | Best for |
|----------|--------|-------|----------|
| `default-pipeline` | `auto_weight` | dynamic | General purpose (recommended) |
| `keyword-pipeline` | `weighted_score` | 0.25 | Ticket IDs, error codes, exact lookups |
| `semantic-pipeline` | `weighted_score` | 0.85 | NL questions, explanations, comparisons |

**Switch at query time:**
```bash
curl -X POST /api/v1/query -d '{
  "query": "BUG-4521 resolution steps",
  "pipeline_id": "keyword-pipeline-uuid"
}'
```

---

## Per-Scenario Auto-Decision Summary

```
QUERY TYPE              →  BEST FUSION         →  EXAMPLE
────────────────────────────────────────────────────────────────
Ticket/incident lookup  →  BM25-heavy (α≤0.3)  →  "SEC-1423 status"
Error code search       →  BM25-heavy (α≤0.3)  →  "ERR_TIMEOUT_502 fix"
Named entity lookup     →  BM25-mid  (α~0.4)   →  "John Smith contact"
Exact policy lookup     →  Balanced  (α~0.5)   →  "PTO accrual rate"
Definition question     →  Vector-mid (α~0.7)   →  "What does SaaS mean?"
How-to question         →  Vector-mid (α~0.7)   →  "How do I deploy to staging?"
Multi-hop comparison    →  Vector-hi  (α~0.8)   →  "Compare GDPR vs CCPA"
Explanation/analysis    →  Vector-hi  (α≥0.8)   →  "Explain revenue recognition"
General NL question     →  Auto       (dynamic)  →  "What is our policy on..."
```

---

## Monitoring Fusion Quality

Query metadata includes fusion details for every request:

```json
{
  "metadata": {
    "hybrid_fusion": {
      "method": "auto_weight",
      "alpha": 0.65,
      "dense_count": 50,
      "sparse_count": 42,
      "combined_count": 67
    }
  }
}
```

**Grafana dashboard**: Compare per-fusion-method metrics:
- Context recall by fusion method
- Latency by fusion method
- User feedback by alpha range
