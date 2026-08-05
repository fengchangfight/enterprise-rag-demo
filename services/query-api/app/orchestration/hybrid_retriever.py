"""
Hybrid Retriever — BM25 (sparse) + Dense Vector fusion with auto-weight.

Three fusion strategies, controllable per query or auto-decided:

  weighted_score  — alpha × dense_score + (1-alpha) × sparse_score
                    Alpha range [0.0, 1.0]. 1.0 = pure dense, 0.0 = pure BM25.

  reciprocal_rank  — RRF: 1/(k_sparse + rank_sparse) + 1/(k_dense + rank_dense)
                     k values control per-side weight. Lower k = higher weight.

  auto_weight      — Classifier decides alpha per query based on:
                     keyword signals, query length, entity presence, NL patterns.

Configuration in pipeline_config.retriever.fusion:
  {
    "method": "weighted_score | reciprocal_rank_fusion | auto_weight",
    "alpha": 0.7,                    // for weighted_score
    "k_sparse": 60, "k_dense": 60,  // for RRF
    "auto_config": {                 // for auto_weight
      "keyword_bias_strength": 0.3,
      "min_alpha": 0.3, "max_alpha": 0.85,
      "default_alpha": 0.6
    }
  }
"""

import asyncio
import logging
import math
import os
import re
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

import asyncpg

from ..models.schemas import RetrievedChunk

logger = logging.getLogger(__name__)

POSTGRES_URL = os.getenv(
    "POSTGRES_URL",
    "postgresql+asyncpg://ragadmin:changeme_rag_2024@localhost:5432/ragpipeline",
)
# Extract the asyncpg-compatible DSN
PG_DSN = POSTGRES_URL.replace("postgresql+asyncpg://", "postgresql://")

# Score normalization
DENSE_SCORE_MIN = float(os.getenv("HYBRID_DENSE_SCORE_MIN", "0.3"))
DENSE_SCORE_MAX = float(os.getenv("HYBRID_DENSE_SCORE_MAX", "1.0"))


class FusionMethod(Enum):
    WEIGHTED = "weighted_score"
    RRF = "reciprocal_rank_fusion"
    AUTO = "auto_weight"


@dataclass
class FusionConfig:
    method: str = "auto_weight"  # "weighted_score" | "reciprocal_rank_fusion" | "auto_weight"
    # Weighted score params
    alpha: float = 0.7  # dense weight [0,1]. 1=pure dense, 0=pure BM25
    # RRF params
    k_sparse: int = 60
    k_dense: int = 60
    # Auto-weight params
    auto_min_alpha: float = 0.3
    auto_max_alpha: float = 0.85
    auto_default_alpha: float = 0.6
    auto_keyword_bias: float = 0.3  # How strongly keywords push toward BM25
    # Common
    final_k: int = 20

    @classmethod
    def from_dict(cls, d: dict[str, Any] | None) -> "FusionConfig":
        if not d:
            return cls()
        return cls(
            method=d.get("method", "auto_weight"),
            alpha=float(d.get("alpha", 0.7)),
            k_sparse=int(d.get("k_sparse", 60)),
            k_dense=int(d.get("k_dense", 60)),
            auto_min_alpha=float(d.get("auto_config", {}).get("min_alpha", 0.3)),
            auto_max_alpha=float(d.get("auto_config", {}).get("max_alpha", 0.85)),
            auto_default_alpha=float(d.get("auto_config", {}).get("default_alpha", 0.6)),
            auto_keyword_bias=float(d.get("auto_config", {}).get("keyword_bias_strength", 0.3)),
            final_k=int(d.get("final_k", 20)),
        )


# ================================================================
# Auto-Weight Classifier
# ================================================================

# Patterns that signal "this query needs keyword matching" (→ higher BM25 weight)
KEYWORD_SIGNALS = [
    # Named entities, codes, IDs
    r'\b[A-Z]{2,8}[-_]\d+\b',          # ticket IDs: SEC-1423, BUG-9901
    r'\b[A-Z][a-z]+ [A-Z][a-z]+\b',     # person names: John Smith
    r'\b\d{3,}\b',                       # pure numbers: 4521, 9000
    r'\b[A-Z]{3,6}\b',                   # acronyms: GDPR, SaaS, PTO
    # Exact match signals
    r'\b(exact|exactly|specific|precise|verbatim)\b',
    r'\b(code|error|ticket|case|incident|bug|issue)\s+(number|id|#)?\b',
    r'\b(serial|model|part|product|asset)\s+(number|id|code|#)?\b',
    # Version/reference signals
    r'\b(v(er(sion)?)?\s?\d+\.?\d*)\b',
    r'\b(article|section|clause|paragraph)\s+\d+',
]

# Patterns that signal "this is natural language" (→ higher vector weight)
NL_SIGNALS = [
    r'^(what|how|why|when|where|who|can|could|would|should|is|are|do|does)\b',
    r'\b(explain|describe|elaborate|tell\s+me|summarize)\b',
    r'\b(mean(ing)?|definition|define|overview)\b',
    r'\b(compare|contrast|difference|similar|versus|vs\.?)\b',
    r'\b(recommend|suggest|advise|best\s+practice|guidance)\b',
    r'\b(help|assist|guide|walk\s+through|tutorial)\b',
    r'\?$',  # ends with question mark
]


def classify_query_for_weight(query: str, config: FusionConfig) -> float:
    """
    Analyze query and decide the optimal alpha (dense weight).

    Alpha = 1.0 → pure dense vector
    Alpha = 0.0 → pure BM25 keyword

    Heuristic factors:
      - Short query (≤3 words): slight BM25 bias
      - Long query (≥15 words): strong vector bias
      - Keyword signals (ticket IDs, names, codes): BM25 bias
      - NL signals (questions, explanations): vector bias
      - Rare terms (long words, non-common): BM25 bias
    """
    query_clean = query.strip()
    word_count = len(query_clean.split())

    # Start from default
    alpha = config.auto_default_alpha

    # ── Factor 1: Query length ──
    if word_count <= 3:
        alpha -= 0.15  # short → more BM25 (exact match matters more)
    elif word_count <= 6:
        alpha -= 0.05
    elif word_count >= 15:
        alpha += 0.15  # long → more vector (NL understanding matters more)
    elif word_count >= 10:
        alpha += 0.08

    # ── Factor 2: Keyword signals (push toward BM25) ──
    keyword_score = 0.0
    for pattern in KEYWORD_SIGNALS:
        if re.search(pattern, query_clean):
            keyword_score += 1.0
    # Normalize: max 5 keyword hits
    keyword_factor = min(keyword_score / 4.0, 1.0) * config.auto_keyword_bias
    alpha -= keyword_factor

    # ── Factor 3: NL signals (push toward vector) ──
    nl_score = 0.0
    for pattern in NL_SIGNALS:
        if re.search(pattern, query_clean, re.IGNORECASE):
            nl_score += 1.0
    nl_factor = min(nl_score / 3.0, 1.0) * 0.2
    alpha += nl_factor

    # ── Factor 4: Term specificity (rare/long words → BM25) ──
    long_words = [w for w in query_clean.lower().split() if len(w) > 8]
    if long_words:
        alpha -= min(len(long_words) * 0.05, 0.15)

    # ── Factor 5: Mixed signal bonus ──
    # If query has BOTH keyword and NL signals, it's complex → slight vector bias
    if keyword_score > 0 and nl_score > 0:
        alpha += 0.05  # vector better at combining multiple intents

    # Clamp
    alpha = max(config.auto_min_alpha, min(config.auto_max_alpha, alpha))

    logger.info(
        "Auto-weight: α=%.2f | words=%d keyword=%.1f nl=%.1f long=%d → α_final=%.2f",
        config.auto_default_alpha, word_count, keyword_score, nl_score,
        len(long_words), alpha,
    )

    return alpha


# ================================================================
# Normalization utilities
# ================================================================

def _normalize_scores(chunks: list[RetrievedChunk], method: str = "minmax") -> list[RetrievedChunk]:
    """
    Normalize scores to [0, 1] range per side.
    This ensures fair comparison between dense (cosine) and sparse (ts_rank) scores.
    """
    if not chunks:
        return chunks

    scores = [c.score for c in chunks]
    min_s, max_s = min(scores), max(scores)

    if max_s == min_s:
        norm_val = 0.5
        for c in chunks:
            c.score = norm_val
        return chunks

    for c in chunks:
        if method == "minmax":
            c.score = (c.score - min_s) / (max_s - min_s)
        elif method == "zscore":
            mean = sum(scores) / len(scores)
            std = (sum((s - mean) ** 2 for s in scores) / len(scores)) ** 0.5
            c.score = 0.5 + (c.score - mean) / (2 * std + 1e-9)
            c.score = max(0.0, min(1.0, c.score))

    return chunks


# ================================================================
# Hybrid Retriever
# ================================================================

class HybridRetriever:
    """
    BM25 (PostgreSQL ts_rank) + Dense (Qdrant) hybrid retrieval.

    Three fusion methods:
      - weighted_score: alpha-dense + (1-alpha)*sparse
      - reciprocal_rank_fusion: RRF with configurable k per side
      - auto_weight: classifier decides alpha per query

    Usage:
      retriever = HybridRetriever(pg_pool, qdrant_client)
      chunks = await retriever.retrieve(query, tenant_id, fusion_config)
    """

    def __init__(self, pg_pool: asyncpg.Pool | None = None):
        self._pg: asyncpg.Pool | None = pg_pool
        import httpx
        self._http = httpx.AsyncClient(timeout=30.0)

    async def _ensure_pg(self) -> asyncpg.Pool:
        if self._pg is None:
            self._pg = await asyncpg.create_pool(PG_DSN, min_size=2, max_size=10)
        return self._pg

    # ── Sparse: BM25 via PostgreSQL ts_rank ──

    async def _sparse_retrieve(
        self,
        query: str,
        tenant_id: str,
        top_k: int = 50,
        user_groups: list[str] | None = None,
        vector_space: str | None = None,
        embedding_model: str | None = None,
    ) -> list[RetrievedChunk]:
        """
        BM25-style retrieval via PostgreSQL full-text search.

        Uses ts_rank with normalization option 32:
          - Option 1: divide by (log(document_length) + 1)
          - Option 2: divide by mean harmonic distance between extents
        Combined option 32 = 1|32 → length normalization, approximates BM25.

        tsquery: plainto_tsquery for natural language, phraseto_tsquery for
        phrase matching. Uses both with OR for better recall.
        """
        pg = await self._ensure_pg()
        chunks: list[RetrievedChunk] = []

        try:
            async with pg.acquire() as conn:
                # Build tsquery — handle special characters safely
                safe_query = re.sub(r'[^\w\s]', ' ', query)
                safe_query = ' '.join(safe_query.split())  # normalize whitespace

                extra_filters = ""
                params = [safe_query, tenant_id, top_k]
                if user_groups is not None:
                    params.append(user_groups)
                    extra_filters += """
                      AND (
                          c.acl_tags IS NULL
                          OR c.acl_tags = '[]'::jsonb
                          OR c.acl_tags ?| $4::text[]
                      )
                    """
                if vector_space is not None:
                    params.append(vector_space)
                    idx = len(params)
                    extra_filters += f" AND c.vector_space = ${idx}"
                if embedding_model is not None:
                    params.append(embedding_model)
                    idx = len(params)
                    extra_filters += f" AND c.embedding_model = ${idx}"

                rows = await conn.fetch(
                    f"""
                    SELECT
                        c.id AS chunk_id,
                        c.doc_id,
                        c.content,
                        c.chunk_index,
                        c.classification,
                        c.acl_tags,
                        c.metadata,
                        ts_rank(c.tsv, query, 32) AS rank
                    FROM chunks c, plainto_tsquery('english', $1) query
                    WHERE c.tenant_id = $2
                      AND c.tsv @@ query
                    {extra_filters}
                    ORDER BY rank DESC
                    LIMIT $3
                    """,
                    *params,
                )

                for row in rows:
                    meta = row["metadata"] or {}
                    if isinstance(meta, str):
                        import json
                        try:
                            meta = json.loads(meta)
                        except (json.JSONDecodeError, TypeError):
                            meta = {}
                    acl_tags = row["acl_tags"] or []
                    if isinstance(acl_tags, str):
                        import json
                        acl_tags = json.loads(acl_tags)

                    chunks.append(RetrievedChunk(
                        chunk_id=row["chunk_id"],
                        doc_id=row["doc_id"],
                        content=row["content"] or "",
                        title=meta.get("section_title", str(row["doc_id"])),
                        page_number=meta.get("page_number"),
                        classification=row["classification"] or "internal",
                        acl_tags=acl_tags if isinstance(acl_tags, list) else [],
                        score=float(row["rank"]),
                    ))

            logger.debug("BM25 returned %d chunks for tenant=%s", len(chunks), tenant_id)
        except Exception as e:
            logger.warning("BM25 retrieval failed: %s", e)

        return chunks

    # ── Dense: Vector via Qdrant ──

    async def _dense_retrieve(
        self,
        query_vector: list[float],
        tenant_id: str,
        embedding_service_url: str,
        top_k: int = 50,
        score_threshold: float = 0.3,
        filters: dict[str, Any] | None = None,
        vector_space: str = "general",
        embedding_model: str = "zhipu-embedding-2",
        user_groups: list[str] | None = None,
    ) -> list[RetrievedChunk]:
        """
        Dense vector retrieval via Qdrant ANN search.
        query_vector must be pre-computed by the caller.
        """
        import re
        safe_tenant = tenant_id.replace("-", "_")
        safe_space = re.sub(r"[^a-zA-Z0-9_]", "_", vector_space).lower()
        safe_model = re.sub(r"[^a-zA-Z0-9_]", "_", embedding_model).lower()
        # We don't know the vector size here, but the collection name includes it.
        # Query the collection info to get the size, or infer from the query_vector.
        vector_size = len(query_vector) if query_vector else 0
        coll_name = f"rag_{safe_tenant}_{safe_space}_{safe_model}_{vector_size}"
        chunks: list[RetrievedChunk] = {}

        try:
            search_body: dict[str, Any] = {
                "vector": query_vector,
                "limit": top_k,
                "with_payload": True,
                "score_threshold": score_threshold,
            }
            must_filters: list[dict[str, Any]] = []
            if filters:
                if filters.get("classification"):
                    must_filters.append({
                        "key": "classification",
                        "match": {"any": filters["classification"]},
                    })
                if filters.get("source_type"):
                    must_filters.append({
                        "key": "source_type",
                        "match": {"any": filters["source_type"]},
                    })

            if user_groups is not None:
                # ACL pre-filter: untagged chunks are public; otherwise at least one
                # group must match the chunk's acl_tags.
                acl_conditions: list[dict[str, Any]] = [
                    {"is_empty": {"key": "acl_tags"}},
                ]
                if user_groups:
                    acl_conditions.append({
                        "key": "acl_tags",
                        "match": {"any": user_groups},
                    })
                must_filters.append({
                    "min_should": {
                        "min_count": 1,
                        "conditions": acl_conditions,
                    }
                })

            if must_filters:
                search_body["filter"] = {"must": must_filters}

            qdrant_url = os.getenv("QDRANT_URL", "http://localhost:6334")
            dense_resp = await self._http.post(
                f"{qdrant_url}/collections/{coll_name}/points/search",
                json=search_body,
            )

            if dense_resp.status_code == 200:
                for pt in dense_resp.json().get("result", []):
                    cid = uuid.UUID(pt["id"])
                    payload = pt.get("payload", {})
                    chunks[cid] = RetrievedChunk(
                        chunk_id=cid,
                        doc_id=uuid.UUID(payload.get("doc_id", str(uuid.uuid4()))),
                        content=payload.get("content", ""),
                        title=payload.get("section_title", payload.get("doc_id", "")),
                        page_number=payload.get("page_number"),
                        classification=payload.get("classification", "internal"),
                        acl_tags=payload.get("acl_tags", []),
                        score=pt.get("score", 0.0),
                    )
        except Exception as e:
            logger.warning("Dense retrieval failed: %s", e)

        return list(chunks.values())

    # ── Fusion Methods ──

    def _fuse_weighted(
        self,
        dense_chunks: list[RetrievedChunk],
        sparse_chunks: list[RetrievedChunk],
        alpha: float,
    ) -> list[RetrievedChunk]:
        """Alpha × dense_norm + (1-alpha) × sparse_norm."""
        # Normalize each side independently
        dense_norm = _normalize_scores(dense_chunks, "minmax")
        sparse_norm = _normalize_scores(sparse_chunks, "minmax")

        # Build combined dict
        combined: dict[uuid.UUID, RetrievedChunk] = {}
        chunk_id_to_score: dict[uuid.UUID, float] = {}

        # Insert sparse with (1-alpha) weight
        for c in sparse_norm:
            combined[c.chunk_id] = c
            chunk_id_to_score[c.chunk_id] = (1 - alpha) * c.score

        # Add dense with alpha weight
        for c in dense_norm:
            dense_contrib = alpha * c.score
            if c.chunk_id in chunk_id_to_score:
                chunk_id_to_score[c.chunk_id] += dense_contrib
            else:
                chunk_id_to_score[c.chunk_id] = dense_contrib
                combined[c.chunk_id] = c

        # Apply scores and sort
        for cid, score in chunk_id_to_score.items():
            combined[cid].score = score

        ranked = sorted(combined.values(), key=lambda c: c.score, reverse=True)
        logger.info(
            "Fusion(weighted α=%.2f): dense=%d sparse=%d → combined=%d",
            alpha, len(dense_chunks), len(sparse_chunks), len(ranked),
        )
        return ranked

    def _fuse_rrf(
        self,
        dense_chunks: list[RetrievedChunk],
        sparse_chunks: list[RetrievedChunk],
        k_dense: int = 60,
        k_sparse: int = 60,
    ) -> list[RetrievedChunk]:
        """
        Reciprocal Rank Fusion: score = 1/(k + rank).

        Lower k = more weight for that side.
        Equal k → equal contribution.
        k_dense=30, k_sparse=60 → dense has 2× the weight of sparse.
        """
        combined: dict[uuid.UUID, RetrievedChunk] = {}
        rrf_scores: dict[uuid.UUID, float] = {}

        # Dense: rank 0 = best
        for rank, c in enumerate(dense_chunks):
            combined[c.chunk_id] = c
            rrf_scores[c.chunk_id] = 1.0 / (k_dense + rank)

        # Sparse: rank 0 = best
        for rank, c in enumerate(sparse_chunks):
            if c.chunk_id not in combined:
                combined[c.chunk_id] = c
                rrf_scores[c.chunk_id] = 0.0
            rrf_scores[c.chunk_id] += 1.0 / (k_sparse + rank)

        for cid, score in rrf_scores.items():
            combined[cid].score = score

        ranked = sorted(combined.values(), key=lambda c: c.score, reverse=True)
        logger.info(
            "Fusion(RRF k_d=%d k_s=%d): dense=%d sparse=%d → combined=%d",
            k_dense, k_sparse, len(dense_chunks), len(sparse_chunks), len(ranked),
        )
        return ranked

    # ── Main retrieval entry point ──

    async def retrieve(
        self,
        query: str,
        query_vector: list[float],
        tenant_id: str,
        fusion: FusionConfig | None = None,
        dense_top_k: int = 50,
        sparse_top_k: int = 50,
        filters: dict[str, Any] | None = None,
        vector_space: str = "general",
        embedding_model: str = "zhipu-embedding-2",
        user_groups: list[str] | None = None,
    ) -> list[RetrievedChunk]:
        """
        Hybrid retrieval with configurable fusion.

        Args:
          query: raw query string (for BM25)
          query_vector: pre-computed embedding (for dense)
          tenant_id: tenant UUID string
          fusion: fusion configuration (method, weights, etc.)
          dense_top_k: candidates from Qdrant
          sparse_top_k: candidates from PostgreSQL
          filters: optional metadata filters

        Returns:
          Ranked list of RetrievedChunk with combined scores
        """
        if fusion is None:
            fusion = FusionConfig()

        # Run both retrievals in parallel
        dense_chunks, sparse_chunks = await asyncio.gather(
            self._dense_retrieve(
                query_vector, tenant_id,
                os.getenv("EMBEDDING_SERVICE_URL", "http://localhost:8400"),
                dense_top_k, filters=filters,
                vector_space=vector_space,
                embedding_model=embedding_model,
                user_groups=user_groups,
            ),
            self._sparse_retrieve(
                query, tenant_id, sparse_top_k, user_groups=user_groups,
                vector_space=vector_space, embedding_model=embedding_model,
            ),
        )

        # If one side returns nothing, return the other
        if not sparse_chunks:
            logger.info("BM25 returned 0 results — falling back to dense only")
            return sorted(dense_chunks, key=lambda c: c.score, reverse=True)[:fusion.final_k]
        if not dense_chunks:
            logger.info("Dense returned 0 results — falling back to BM25 only")
            return sorted(sparse_chunks, key=lambda c: c.score, reverse=True)[:fusion.final_k]

        # ── Fusion ──
        method = FusionMethod(fusion.method)

        if method == FusionMethod.WEIGHTED:
            ranked = self._fuse_weighted(dense_chunks, sparse_chunks, fusion.alpha)
        elif method == FusionMethod.RRF:
            ranked = self._fuse_rrf(dense_chunks, sparse_chunks, fusion.k_dense, fusion.k_sparse)
        elif method == FusionMethod.AUTO:
            alpha = classify_query_for_weight(query, fusion)
            ranked = self._fuse_weighted(dense_chunks, sparse_chunks, alpha)
        else:
            # Default to auto
            alpha = classify_query_for_weight(query, fusion)
            ranked = self._fuse_weighted(dense_chunks, sparse_chunks, alpha)

        return ranked[:fusion.final_k]

    async def close(self):
        await self._http.aclose()
        if self._pg:
            await self._pg.close()


def fuse_cross_collection(
    chunks_by_target: dict[str, list[RetrievedChunk]],
    method: str = "rrf",
    k: int = 60,
    weights: dict[str, float] | None = None,
) -> list[RetrievedChunk]:
    """
    Fuse ranked chunk lists from multiple vector spaces / embedding models.

    Args:
        chunks_by_target: mapping from target key (e.g. "general/zhipu-embedding-2")
            to a ranked list of RetrievedChunk for that target.
        method: "rrf" or "weighted_score".
        k: RRF constant. Lower k gives more weight to top ranks.
        weights: per-target weight multiplier. Defaults to 1.0 for every target.

    Returns:
        Deduplicated, globally ranked list of RetrievedChunk.
    """
    weights = weights or {}
    merged: dict[uuid.UUID, RetrievedChunk] = {}

    if method == "rrf":
        for target_key, chunks in chunks_by_target.items():
            target_weight = weights.get(target_key, 1.0)
            for rank, chunk in enumerate(chunks):
                score = target_weight * (1.0 / (k + rank))
                existing = merged.get(chunk.chunk_id)
                if existing is None:
                    # Copy so we don't mutate the original list
                    merged[chunk.chunk_id] = RetrievedChunk(
                        chunk_id=chunk.chunk_id,
                        doc_id=chunk.doc_id,
                        content=chunk.content,
                        title=chunk.title,
                        page_number=chunk.page_number,
                        classification=chunk.classification,
                        acl_tags=list(chunk.acl_tags),
                        score=score,
                    )
                else:
                    existing.score += score
    else:
        # weighted_score
        for target_key, chunks in chunks_by_target.items():
            target_weight = weights.get(target_key, 1.0)
            for chunk in chunks:
                score = target_weight * chunk.score
                existing = merged.get(chunk.chunk_id)
                if existing is None:
                    merged[chunk.chunk_id] = RetrievedChunk(
                        chunk_id=chunk.chunk_id,
                        doc_id=chunk.doc_id,
                        content=chunk.content,
                        title=chunk.title,
                        page_number=chunk.page_number,
                        classification=chunk.classification,
                        acl_tags=list(chunk.acl_tags),
                        score=score,
                    )
                else:
                    existing.score += score

    return sorted(merged.values(), key=lambda c: c.score, reverse=True)
