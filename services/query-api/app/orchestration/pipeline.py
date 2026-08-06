"""
RAG Pipeline Orchestrator — Enterprise Edition.

Full flow with resilience, routing, and observability:
  rate limit → input guard → rewrite → retrieve(cb) → ACL filter → degradation check
  → rerank(optional) → cache lookup → smart route → generate(cb) → output guard
  → redact(cb) → cache store → structured log → respond

Resilience:
  - Rate limiter: 3-tier (user→tenant→global) token bucket
  - Circuit breakers: litellm, qdrant, embedding, presidio
  - Degradation manager: auto-escalate LIGHT→MODERATE→SEVERE

Smart routing:
  - Classify query complexity → route to cheap/standard/premium model
  - Simple lookups: 1.5B model. Complex reasoning: 8B/70B model.
"""

import asyncio
import json
import logging
import os
import re
import time
import uuid
from typing import Any, AsyncGenerator

import httpx

from ..auth.acl import ACL_ENABLED, ACLFilter
from ..cache.semantic_cache import SemanticCache
from ..guardrails.guard import GuardAction, GuardReport, InputGuard, OutputGuard
from ..log_utils import RequestContext, get_context, log_query_summary
from ..generation import BaseGenerator, GenerationRequest, get_generator
from ..orchestration.confidence import (
    FALLBACK_ANSWER,
    ANSWER_CONFIDENCE_THRESHOLD,
    RETRIEVAL_CONFIDENCE_THRESHOLD,
    ConfidenceScores,
    compute_answer_confidence,
    compute_retrieval_confidence,
)
from ..models.schemas import (
    Citation,
    QueryRequest,
    QueryResponse,
    RetrievedChunk,
    SourceDocument,
)
from ..orchestration.hybrid_retriever import FusionConfig, HybridRetriever, fuse_cross_collection
from ..registry import PipelineRegistryStore, RetrievalTarget
from ..resilience.resilience import (
    CircuitBreakerOpenError,
    DegradationLevel,
    RateLimiter,
    get_resilience,
)
from ..routing.router import QueryRouter

logger = logging.getLogger(__name__)

# --- Configuration ---
QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6334")
LITELLM_URL = os.getenv("LITELLM_URL", "http://localhost:4000")
PRESIDIO_ANALYZER_URL = os.getenv("PRESIDIO_ANALYZER_URL", "http://localhost:8500")
PRESIDIO_ANONYMIZER_URL = os.getenv("PRESIDIO_ANONYMIZER_URL", "http://localhost:8501")
EMBEDDING_SERVICE_URL = os.getenv("EMBEDDING_SERVICE_URL", "http://localhost:8400")
RERANKER_SERVICE_URL = os.getenv("RERANKER_SERVICE_URL", "http://localhost:8500")
EMBEDDING_DIM = int(os.getenv("EMBEDDING_DIM", "0"))  # 0 = auto-detect
DEFAULT_MODEL = os.getenv("DEFAULT_MODEL", "deepseek-standard")
RERANKER_ENABLED = os.getenv("RERANKER_ENABLED", "true").lower() == "true"
OUTPUT_REDACTION_ENABLED = os.getenv("OUTPUT_REDACTION_ENABLED", "true").lower() == "true"


class RAGPipeline:
    """
    Full enterprise RAG pipeline with resilience, routing, and observability.

    Flow:
      rate_limit → input_guard → rewrite → hybrid_retrieve(dense+BM25 fusion) →
      acl_filter → degradation_check → rerank(if enabled) → cache_lookup →
      smart_route → generate(cb) → output_guard → redact(cb) →
      cache_store → structured_log → respond
    """

    def __init__(self, generator: BaseGenerator | None = None):
        self.http = httpx.AsyncClient(timeout=30.0)
        self.generator = generator or get_generator()
        self.acl = ACLFilter()
        self.input_guard = InputGuard()
        self.output_guard = OutputGuard()
        self.cache = SemanticCache()
        self.resilience = get_resilience()
        self.router = QueryRouter()
        self.hybrid_retriever = HybridRetriever()
        self.registry_store = PipelineRegistryStore()

    async def check_ready(self) -> bool:
        """Check critical dependencies are reachable."""
        checks = []
        services = [
            ("Qdrant", f"{QDRANT_URL}/health"),
            ("LiteLLM", f"{LITELLM_URL}/health"),
            ("Embedding", f"{EMBEDDING_SERVICE_URL}/health"),
        ]
        for name, url in services:
            try:
                r = await self.http.get(url, timeout=5.0)
                ok = r.status_code in (200, 401, 404)
                checks.append(ok)
            except Exception:
                checks.append(False)
        return all(checks)

    # ================================================================
    # Public API
    # ================================================================

    async def execute(self, req: QueryRequest) -> QueryResponse:
        """Execute the full RAG pipeline with all resilience mechanisms."""
        ctx = get_or_create_ctx(req)
        start_time = time.perf_counter()
        guard_report = GuardReport(input_result=self.input_guard.check(req.query))
        user_id = getattr(req, "user_id", "anonymous")
        # Groups for ACL filtering: explicit QueryRequest.user_groups wins over
        # the X-User-Groups header carried in the request context. POC only —
        # production should source groups from Keycloak JWT claims.
        user_groups = req.user_groups or ctx.user_groups or None
        tenant_id_str = str(req.tenant_id)
        is_error = False

        with ctx:
            # ── Step 0a: Rate Limit Check ──
            allowed, retry_after = self.resilience.check_rate_limit(user_id, tenant_id_str)
            if not allowed:
                return QueryResponse(
                    query_id=uuid.uuid4(),
                    answer=f"Rate limit exceeded. Retry in {retry_after:.1f}s.",
                    sources=[],
                    metadata={
                        "model": "rate_limited",
                        "retry_after_sec": round(retry_after, 1),
                        "latency_ms": round((time.perf_counter() - start_time) * 1000, 2),
                    },
                )

            # ── Step 0b: Degradation — reject all queries ──
            degradation = self.resilience.evaluate_health()
            restrictions = self.resilience.degradation.active_restrictions
            if restrictions["all_queries_rejected"]:
                return QueryResponse(
                    query_id=uuid.uuid4(),
                    answer=self.resilience.degradation.user_message() or "System unavailable.",
                    sources=[],
                    metadata={
                        "model": "degraded",
                        "degradation_level": degradation.name,
                        "latency_ms": 0,
                    },
                )

            # ── Step 0c: Input Guard ──
            if guard_report.input_result.blocked:
                latency_ms = (time.perf_counter() - start_time) * 1000
                log_query_summary(
                    ctx.request_id, user_id, tenant_id_str, req.query,
                    "BLOCKED", latency_ms, False, True, 0, "guard_blocked", degradation.name,
                )
                return QueryResponse(
                    query_id=uuid.uuid4(),
                    answer=f"Query blocked: {guard_report.input_result.reason}",
                    sources=[],
                    metadata={
                        "model": "guard_blocked",
                        "guard": guard_report.summary,
                        "latency_ms": round(latency_ms, 2),
                    },
                )

            # ── Step 1: Rewrite ──
            rewritten = await self._rewrite(req.query)

            # ── Step 2: Load query pipeline and resolve retrieval targets ──
            pipeline_config = await self.registry_store.get_pipeline_config(
                tenant_id_str,
                str(req.pipeline_id) if req.pipeline_id else None,
            ) or {}
            pipeline_params = self._merge_params(req.params, pipeline_config)

            # ── Step 3: Multi-Target Hybrid Retrieve (BM25+dense per collection) ──
            retrieval_targets: list[RetrievalTarget] = []
            try:
                chunks, retrieval_targets = await self.resilience.circuit_breakers["qdrant"].acall(
                    self._multi_retrieve,
                    rewritten, req.tenant_id, pipeline_config, req.filters, pipeline_params, user_groups,
                )
            except CircuitBreakerOpenError:
                chunks = []
                retrieval_targets = []
                logger.warning("Qdrant circuit breaker OPEN — returning empty retrieval")

            # ── Step 3: ACL Filter ──
            authorized = await self.acl.filter_chunks(user_id, chunks, user_groups=user_groups)
            acl_denied = len(chunks) - len(authorized)

            if not authorized:
                latency_ms = (time.perf_counter() - start_time) * 1000
                log_query_summary(
                    ctx.request_id, user_id, tenant_id_str, req.query,
                    "ALL_ACL_DENIED", latency_ms, False, False, acl_denied, "acl_blocked", degradation.name,
                )
                return QueryResponse(
                    query_id=uuid.uuid4(),
                    answer="Access denied: you do not have permission to view any documents matching this query.",
                    sources=[],
                    metadata={
                        "model": "acl_blocked",
                        "retrieval_count": len(chunks),
                        "acl_denied_count": acl_denied,
                        "latency_ms": round(latency_ms, 2),
                        "retrieval_targets": [
                            {"vector_space": t.vector_space, "embedding_model": t.embedding_model}
                            for t in retrieval_targets
                        ],
                        "collections_searched": [t.collection_suffix for t in retrieval_targets],
                    },
                )

            # ── Step 4: Rerank (degradation-aware) ──
            if RERANKER_ENABLED and restrictions["reranker_enabled"]:
                ranked = await self._rerank(rewritten, authorized)
            else:
                ranked = sorted(authorized, key=lambda c: c.score, reverse=True)[:5]
                if not restrictions["reranker_enabled"]:
                    logger.info("Reranker disabled by degradation level %s", degradation.name)

            # ── Step 5: Semantic Cache Lookup ──
            cache_result = await self.cache.lookup(req.query, req.tenant_id)
            guard_report.cache_hit = cache_result.hit

            if cache_result.hit and cache_result.entry:
                answer = cache_result.entry.answer
                sources_raw = (
                    json.loads(cache_result.entry.sources)
                    if isinstance(cache_result.entry.sources, str)
                    else cache_result.entry.sources
                )
                answer, citations = self._extract_citations(answer, ranked)
                latency_ms = (time.perf_counter() - start_time) * 1000
                log_query_summary(
                    ctx.request_id, user_id, tenant_id_str, req.query,
                    answer[:200], latency_ms, True, False, acl_denied,
                    cache_result.entry.model, degradation.name,
                )
                return self._build_response(
                    uuid.uuid4(), answer, ranked, chunks, authorized, acl_denied, True, guard_report,
                    {
                        "cache_similarity": round(cache_result.match_similarity, 4),
                        "latency_ms": round(latency_ms, 2),
                        "retrieval_targets": [
                            {"vector_space": t.vector_space, "embedding_model": t.embedding_model}
                            for t in retrieval_targets
                        ],
                        "collections_searched": [t.collection_suffix for t in retrieval_targets],
                    },
                    citations=citations,
                )

            # ── Step 5.5: Degradation — cache-only mode ──
            if restrictions["cache_only_mode"]:
                latency_ms = (time.perf_counter() - start_time) * 1000
                msg = self.resilience.degradation.user_message() or "Live generation disabled. No cached response found."
                log_query_summary(
                    ctx.request_id, user_id, tenant_id_str, req.query,
                    "CACHE_ONLY_MISS", latency_ms, False, False, acl_denied,
                    "none", degradation.name,
                )
                return QueryResponse(
                    query_id=uuid.uuid4(),
                    answer=msg,
                    sources=[],
                    metadata={"model": "cache_only_miss", "latency_ms": round(latency_ms, 2)},
                )

            # ── Step 6: Smart Route ──
            routing = self.router.classify(
                req.query,
                num_retrieved_chunks=len(authorized),
                avg_chunk_score=sum(c.score for c in ranked[:5]) / max(len(ranked[:5]), 1),
            )
            ctx.model = routing.model

            # ── Step 7: Generate (with circuit breaker + degradation fallback) ──
            context = ranked[:5]
            try:
                answer = await self.resilience.circuit_breakers["litellm"].acall(
                    self._generate_with_model,
                    rewritten, context, routing.model, routing.temperature, routing.max_tokens,
                )
            except CircuitBreakerOpenError:
                # Try fallback model
                fallback_model = "ollama-chat" if routing.model != "ollama-chat" else "deepseek-small"
                logger.warning("LiteLLM CB open — trying fallback model %s", fallback_model)
                try:
                    answer = await self._generate_with_model(rewritten, context, fallback_model, 0.3, 4096)
                except Exception as e:
                    answer = f"I apologize, but the language model service is currently unavailable. Please try again later. (Error: {e})"
                    is_error = True

            # ── Step 8: Output Guard ──
            context_texts = [c.content for c in context]
            output_guard_result = self.output_guard.check(answer, context_texts)
            guard_report.output_result = output_guard_result

            if output_guard_result.blocked:
                answer = f"Response blocked by safety filter: {output_guard_result.reason}"
            elif output_guard_result.action == GuardAction.REWRITE and output_guard_result.rewritten_text:
                answer = output_guard_result.rewritten_text

            # ── Step 8.5: Confidence Gate ──
            confidence_scores = ConfidenceScores(
                retrieval_confidence=compute_retrieval_confidence(ranked),
                answer_confidence=compute_answer_confidence(answer, context_texts, output_guard_result.grounding_score),
                retrieval_count=len(chunks),
                reranked_count=len(ranked),
            )
            if not confidence_scores.passed:
                latency_ms = (time.perf_counter() - start_time) * 1000
                self.resilience.record_query_metrics(latency_ms, is_error=False)
                log_query_summary(
                    ctx.request_id, user_id, tenant_id_str, req.query,
                    FALLBACK_ANSWER[:200], latency_ms, False,
                    guard_report.input_result.blocked or output_guard_result.blocked,
                    acl_denied, routing.model, degradation.name,
                    retrieval_confidence=confidence_scores.retrieval_confidence,
                    answer_confidence=confidence_scores.answer_confidence,
                    confidence_gate="rejected",
                )
                return QueryResponse(
                    query_id=uuid.uuid4(),
                    answer=FALLBACK_ANSWER,
                    sources=[],
                    metadata={
                        "model": routing.model,
                        "retrieval_confidence": confidence_scores.retrieval_confidence,
                        "answer_confidence": confidence_scores.answer_confidence,
                        "retrieval_confidence_threshold": RETRIEVAL_CONFIDENCE_THRESHOLD,
                        "answer_confidence_threshold": ANSWER_CONFIDENCE_THRESHOLD,
                        "retrieval_count": len(chunks),
                        "reranked_count": len(ranked),
                        "acl_denied_count": acl_denied,
                        "cache_hit": False,
                        "guard": guard_report.summary,
                        "degradation_level": degradation.name,
                        "latency_ms": round(latency_ms, 2),
                        "retrieval_targets": [
                            {"vector_space": t.vector_space, "embedding_model": t.embedding_model}
                            for t in retrieval_targets
                        ],
                        "collections_searched": [t.collection_suffix for t in retrieval_targets],
                    },
                )

            # ── Step 9: PII Redaction (with circuit breaker) ──
            if OUTPUT_REDACTION_ENABLED:
                try:
                    answer = await self.resilience.circuit_breakers["presidio"].acall(
                        self._redact, answer
                    )
                except CircuitBreakerOpenError:
                    logger.warning("Presidio CB open — skipping PII redaction")

            # ── Step 9.5: Citation Parsing ──
            answer, citations = self._extract_citations(answer, ranked)

            # ── Step 10: Store in Semantic Cache ──
            sources_for_cache = [
                {
                    "chunk_id": str(c.chunk_id),
                    "doc_id": str(c.doc_id),
                    "title": c.title,
                    "content_snippet": c.content[:200],
                    "relevance_score": c.score,
                }
                for c in ranked[:5]
            ]
            await self.cache.store(req.query, answer, sources_for_cache, routing.model, req.tenant_id)

            # ── Metrics & Logging ──
            latency_ms = (time.perf_counter() - start_time) * 1000
            self.resilience.record_query_metrics(latency_ms, is_error)

            log_query_summary(
                ctx.request_id, user_id, tenant_id_str, req.query,
                answer[:200], latency_ms, False,
                guard_report.input_result.blocked or output_guard_result.blocked,
                acl_denied, routing.model, degradation.name,
                routing_confidence=routing.confidence,
                routing_reason=routing.reasoning,
                retrieval_confidence=confidence_scores.retrieval_confidence,
                answer_confidence=confidence_scores.answer_confidence,
                citation_count=len(citations),
                degradation_restrictions=json.dumps(restrictions),
            )

            return self._build_response(
                uuid.uuid4(), answer, ranked, chunks, authorized, acl_denied, False, guard_report,
                {
                    "model": routing.model,
                    "routing": {
                        "complexity": routing.complexity.value,
                        "confidence": routing.confidence,
                        "reason": routing.reasoning,
                    },
                    "retrieval_count": len(chunks),
                    "reranked_count": len(ranked),
                    "acl_denied_count": acl_denied,
                    "cache_hit": False,
                    "guard": guard_report.summary,
                    "degradation_level": degradation.name,
                    "retrieval_confidence": confidence_scores.retrieval_confidence,
                    "answer_confidence": confidence_scores.answer_confidence,
                    "prompt_tokens": len("\n".join(context_texts)) // 4,
                    "completion_tokens": len(answer) // 4,
                    "latency_ms": round(latency_ms, 2),
                    "retrieval_targets": [
                        {"vector_space": t.vector_space, "embedding_model": t.embedding_model}
                        for t in retrieval_targets
                    ],
                    "collections_searched": [t.collection_suffix for t in retrieval_targets],
                },
                citations=citations,
            )

    # ── Public helpers for streaming route ──

    async def retrieve(self, req: QueryRequest) -> list[RetrievedChunk]:
        rewritten = await self._rewrite(req.query)
        user_id = getattr(req, "user_id", "anonymous")
        # Same group resolution as execute(): request field > X-User-Groups header
        # (POC; production should use Keycloak JWT claims).
        ctx = get_context()
        user_groups = req.user_groups or (ctx.user_groups if ctx else None) or None
        tenant_id_str = str(req.tenant_id)

        # Load query pipeline config and resolve multi-collection targets.
        pipeline_config = await self.registry_store.get_pipeline_config(
            tenant_id_str,
            str(req.pipeline_id) if req.pipeline_id else None,
        ) or {}
        pipeline_params = self._merge_params(req.params, pipeline_config)

        chunks = await self._multi_retrieve(
            rewritten, req.tenant_id, pipeline_config, req.filters, pipeline_params, user_groups
        )
        return await self.acl.filter_chunks(user_id, chunks, user_groups=user_groups)

    async def rerank(self, query: str, chunks: list[RetrievedChunk]) -> list[RetrievedChunk]:
        return await self._rerank(query, chunks) if RERANKER_ENABLED else sorted(chunks, key=lambda c: c.score, reverse=True)[:5]

    async def generate_stream(self, query: str, context_chunks: list[RetrievedChunk]) -> AsyncGenerator[str, None]:
        routing = self.router.classify(query)
        prompt = self._build_prompt(query, context_chunks)
        async for token in self._generate_stream(prompt, routing.model, routing.temperature, routing.max_tokens):
            yield token

    # ================================================================
    # Internal Pipeline Steps
    # ================================================================

    async def _rewrite(self, query: str) -> str:
        acronyms = {
            "PTO": "paid time off", "GDPR": "General Data Protection Regulation",
            "R&D": "research and development", "PII": "personally identifiable information",
            "ROI": "return on investment", "SLA": "service level agreement",
            "SaaS": "Software as a Service", "IPO": "initial public offering",
            "M&A": "mergers and acquisitions", "KPI": "key performance indicator",
        }
        rewritten = query
        for acronym, expansion in acronyms.items():
            if acronym in rewritten.split() or acronym in rewritten:
                rewritten += f" ({expansion})"
                break
        return rewritten

    async def _retrieve(
        self,
        query: str,
        tenant_id: uuid.UUID,
        filters: Any,
        pipeline_params: dict[str, Any] | None = None,
        user_groups: list[str] | None = None,
    ) -> list[RetrievedChunk]:
        """Hybrid retrieval: BM25 (PG ts_rank) + Dense (Qdrant) with configurable fusion.

        ACL pre-filter: pushes group restrictions down to Qdrant and PostgreSQL
        so the retrievers only return chunks the user is allowed to see.
        """
        # Resolve vector space and embedding model from pipeline params.
        # In the future this can also be loaded from pipeline_registry.
        vector_space = "general"
        embedding_model = "zhipu-embedding-2"
        if pipeline_params:
            vector_space = pipeline_params.get("vector_space") or vector_space
            embedding_model = (
                pipeline_params.get("embedding", {}).get("model")
                or pipeline_params.get("retriever", {}).get("dense", {}).get("model")
                or embedding_model
            )

        # Compute query embedding (must use the same model as the indexed chunks)
        try:
            emb_resp = await self.http.post(
                f"{EMBEDDING_SERVICE_URL}/embed",
                params={"text": query, "normalize": "true", "model": embedding_model},
            )
            emb_resp.raise_for_status()
            query_vector = emb_resp.json()["embeddings"][0]
        except Exception as e:
            logger.error("Query embedding failed: %s", e)
            query_vector = [0.0] * EMBEDDING_DIM

        # Build fusion config from pipeline params or defaults
        fusion_config = FusionConfig()
        if pipeline_params:
            fusion_dict = pipeline_params.get("retriever", {}).get("fusion", {})
            fusion_config = FusionConfig.from_dict(fusion_dict)

        # Extract metadata filters
        filter_dict: dict[str, Any] = {}
        if filters and hasattr(filters, "classification") and filters.classification:
            filter_dict["classification"] = filters.classification
        if filters and hasattr(filters, "source_type") and filters.source_type:
            filter_dict["source_type"] = filters.source_type

        # Hybrid retrieval (BM25 + dense in parallel)
        # ACL pre-filter: only send group info to the retrievers when ACL is enabled.
        acl_groups = user_groups if ACL_ENABLED else None
        chunks = await self.hybrid_retriever.retrieve(
            query=query,
            query_vector=query_vector,
            tenant_id=str(tenant_id),
            fusion=fusion_config,
            dense_top_k=pipeline_params.get("retriever", {}).get("dense", {}).get("top_k", 50) if pipeline_params else 50,
            sparse_top_k=pipeline_params.get("retriever", {}).get("sparse", {}).get("top_k", 50) if pipeline_params else 50,
            filters=filter_dict if filter_dict else None,
            vector_space=vector_space,
            embedding_model=embedding_model,
            user_groups=acl_groups,
        )

        logger.info(
            "Hybrid retrieve: fusion=%s returned=%d chunks",
            fusion_config.method, len(chunks),
        )
        return chunks

    # ================================================================
    # Multi-Target Retrieval
    # ================================================================

    def _merge_params(
        self, req_params: dict[str, Any], pipeline_config: dict[str, Any]
    ) -> dict[str, Any]:
        """Merge request-level params over pipeline config defaults."""
        merged: dict[str, Any] = {}
        if pipeline_config:
            merged.update(pipeline_config.get("retriever", {}) or {})
            merged.update(pipeline_config.get("params", {}) or {})
        if req_params:
            # Deep-merge retriever sub-dicts to avoid overwriting the whole block.
            merged_retriever = merged.get("retriever", {})
            req_retriever = req_params.get("retriever", {})
            if req_retriever:
                merged_retriever = {**merged_retriever, **req_retriever}
                for key in ("dense", "sparse", "fusion"):
                    if key in req_retriever and key in merged_retriever:
                        merged_retriever[key] = {
                            **merged_retriever.get(key, {}),
                            **req_retriever[key],
                        }
            merged = {**merged, **req_params, "retriever": merged_retriever}
        return merged

    async def _resolve_retrieval_targets(
        self, tenant_id: str, pipeline_config: dict[str, Any]
    ) -> list[RetrievalTarget]:
        """Resolve retrieval targets from pipeline config or ingestion pipelines."""
        configured = pipeline_config.get("retrieval", {}).get("targets") if pipeline_config else None
        return await self.registry_store.validate_and_resolve_targets(tenant_id, configured)

    async def _embed_for_targets(
        self, query: str, targets: list[RetrievalTarget]
    ) -> dict[str, list[float]]:
        """Generate query embeddings for each unique embedding model in targets."""
        unique_models = sorted({t.embedding_model for t in targets})
        vectors_by_model: dict[str, list[float]] = {}

        async def _fetch(model: str) -> None:
            try:
                resp = await self.http.post(
                    f"{EMBEDDING_SERVICE_URL}/embed",
                    params={"text": query, "normalize": "true", "model": model},
                )
                resp.raise_for_status()
                vectors_by_model[model] = resp.json()["embeddings"][0]
            except Exception as e:
                logger.error("Query embedding failed for model %s: %s", model, e)
                vectors_by_model[model] = [0.0] * EMBEDDING_DIM

        await asyncio.gather(*(_fetch(m) for m in unique_models))
        return vectors_by_model

    async def _multi_retrieve(
        self,
        query: str,
        tenant_id: uuid.UUID,
        pipeline_config: dict[str, Any],
        filters: Any,
        pipeline_params: dict[str, Any] | None,
        user_groups: list[str] | None,
    ) -> tuple[list[RetrievedChunk], list[RetrievalTarget]]:
        """
        Retrieve across multiple (vector_space, embedding_model) collections and
        fuse the results.

        Returns the fused chunks plus the list of targets that were searched,
        so callers can surface retrieval provenance in response metadata.
        """
        tenant_id_str = str(tenant_id)
        targets = await self._resolve_retrieval_targets(tenant_id_str, pipeline_config)
        if not targets:
            return [], []

        vectors_by_model = await self._embed_for_targets(query, targets)

        # Extract metadata filters
        filter_dict: dict[str, Any] = {}
        if filters and hasattr(filters, "classification") and filters.classification:
            filter_dict["classification"] = filters.classification
        if filters and hasattr(filters, "source_type") and filters.source_type:
            filter_dict["source_type"] = filters.source_type

        fusion_config = FusionConfig()
        if pipeline_params:
            fusion_dict = pipeline_params.get("retriever", {}).get("fusion", {})
            fusion_config = FusionConfig.from_dict(fusion_dict)

        acl_groups = user_groups if ACL_ENABLED else None
        dense_top_k = pipeline_params.get("retriever", {}).get("dense", {}).get("top_k", 50) if pipeline_params else 50
        sparse_top_k = pipeline_params.get("retriever", {}).get("sparse", {}).get("top_k", 50) if pipeline_params else 50

        async def _search_target(target: RetrievalTarget) -> tuple[str, list[RetrievedChunk]]:
            query_vector = vectors_by_model.get(target.embedding_model) or [0.0] * EMBEDDING_DIM
            chunks = await self.hybrid_retriever.retrieve(
                query=query,
                query_vector=query_vector,
                tenant_id=tenant_id_str,
                fusion=fusion_config,
                dense_top_k=dense_top_k,
                sparse_top_k=sparse_top_k,
                filters=filter_dict if filter_dict else None,
                vector_space=target.vector_space,
                embedding_model=target.embedding_model,
                user_groups=acl_groups,
            )
            return target.collection_suffix, chunks

        results = await asyncio.gather(*(_search_target(t) for t in targets))
        chunks_by_target = {key: chunks for key, chunks in results}

        # Single target: preserve the per-target fusion scores. Re-running RRF
        # here would collapse scores to ~1/k and break the confidence gate.
        if len(targets) == 1:
            key = targets[0].collection_suffix
            fused = list(chunks_by_target.get(key, []))
            logger.info(
                "Single-target retrieve: target=%s chunks=%d",
                key, len(fused),
            )
        else:
            cross_fusion = (pipeline_config or {}).get("retrieval", {}).get("cross_collection_fusion") or {}
            method = cross_fusion.get("method", "rrf")
            k = cross_fusion.get("k", 60)
            weights = {target.collection_suffix: target.weight for target in targets}
            fused = fuse_cross_collection(chunks_by_target, method=method, k=k, weights=weights)
            logger.info(
                "Multi-target retrieve: targets=%d fused_chunks=%d method=%s",
                len(targets), len(fused), method,
            )
        return fused[: fusion_config.final_k], targets

    async def _rerank(self, query: str, chunks: list[RetrievedChunk]) -> list[RetrievedChunk]:
        if not chunks:
            return []

        # Preserve the original hybrid fusion scores; the cross-encoder is great at
        # reordering passages, but its raw logits are not well calibrated across
        # different passage types (e.g. giant table chunks vs. prose). We blend
        # reranker order with the original retrieval score so high-quality dense
        # retrieval (e.g. table rows) is not completely demoted by low cross-encoder
        # scores.
        original_by_chunk = {id(c): c.score for c in chunks}

        # Try the dedicated cross-encoder reranker service first.
        try:
            passages = [c.content for c in chunks]
            resp = await self.http.post(
                f"{RERANKER_SERVICE_URL}/rerank",
                json={"query": query, "passages": passages, "return_passages": False},
                timeout=120.0,
            )
            if resp.status_code == 200:
                data = resp.json()
                scored = {r["index"]: r["score"] for r in data["results"]}
                rerank_scores = [scored.get(idx, c.score) for idx, c in enumerate(chunks)]
                min_r, max_r = min(rerank_scores), max(rerank_scores)
                rng_r = max_r - min_r if max_r > min_r else 1.0

                # Blend: 30% reranker, 70% original retrieval score.
                # Cross-encoder logits are not calibrated for long table chunks,
                # so we trust the hybrid retrieval score more than the reranker.
                RERANK_BLEND_ALPHA = float(os.getenv("RERANK_BLEND_ALPHA", "0.3"))
                for idx, c in enumerate(chunks):
                    norm_rerank = (rerank_scores[idx] - min_r) / rng_r
                    original = original_by_chunk[id(c)]
                    c.score = RERANK_BLEND_ALPHA * norm_rerank + (1 - RERANK_BLEND_ALPHA) * original

                rerank_sorted = sorted(chunks, key=lambda c: c.score, reverse=True)
                logger.info(
                    "Cross-encoder rerank: %d chunks, top_score=%.4f, latency_ms=%.2f",
                    len(rerank_sorted), rerank_sorted[0].score if rerank_sorted else 0,
                    data.get("latency_ms", 0),
                )
                return rerank_sorted[:10]
            logger.warning("Reranker service returned %d, falling back to MMR", resp.status_code)
        except Exception as e:
            logger.warning("Reranker service call failed: %s, falling back to MMR", e)

        # Fallback: lightweight MMR-style heuristic when reranker is unavailable.
        query_terms = set(query.lower().split())
        for c in chunks:
            term_matches = sum(1 for t in query_terms if t in c.content.lower())
            if term_matches > 0:
                c.score *= (1.0 + 0.05 * term_matches)
        ranked: list[RetrievedChunk] = []
        remaining = sorted(chunks, key=lambda c: c.score, reverse=True)
        while remaining and len(ranked) < 10:
            best = remaining.pop(0)
            ranked.append(best)
            best_terms = set(best.content.lower().split())
            for c in remaining:
                chunk_terms = set(c.content.lower().split())
                if best_terms:
                    overlap = len(best_terms & chunk_terms) / len(best_terms)
                    if overlap > 0.7:
                        c.score *= 0.85
            remaining.sort(key=lambda c: c.score, reverse=True)
        return ranked[:10]

    def _build_prompt(self, query: str, context_chunks: list[RetrievedChunk]) -> str:
        context_section = "\n".join(
            f"\n--- [Source {i+1}] {c.title} ---\n{c.content}"
            for i, c in enumerate(context_chunks)
        )
        return f"""You are an enterprise AI assistant. Use the provided context to answer the question.
If the context truly contains no relevant information, say: "Based on the available documents, I cannot answer this question."
When the context contains clear facts, give a concise, accurate answer and cite the source with [Source N] markers.

Context:
{context_section}

Question: {query}

Answer:"""

    async def _generate_with_model(
        self, query: str, context_chunks: list[RetrievedChunk],
        model: str, temperature: float, max_tokens: int,
    ) -> str:
        """Generate response using the configured generator adapter."""
        prompt = self._build_prompt(query, context_chunks)
        gen_req = GenerationRequest(
            prompt=prompt,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
        )
        gen_resp = await self.generator.generate(gen_req)
        return gen_resp.text

    async def _generate_stream(
        self, prompt: str, model: str, temperature: float, max_tokens: int,
    ) -> AsyncGenerator[str, None]:
        gen_req = GenerationRequest(
            prompt=prompt,
            model=model,
            temperature=temperature,
            max_tokens=max_tokens,
            stream=True,
        )
        async for token in self.generator.generate_stream(gen_req):
            yield token

    async def _redact(self, text: str) -> str:
        try:
            analyze_resp = await self.http.post(
                f"{PRESIDIO_ANALYZER_URL}/analyze",
                json={"text": text, "language": "en"},
                timeout=15.0,
            )
            if analyze_resp.status_code != 200:
                return text
            entities = analyze_resp.json()
            if not entities:
                return text
            anon_resp = await self.http.post(
                f"{PRESIDIO_ANONYMIZER_URL}/anonymize",
                json={"text": text, "anonymizers": {}, "analyzer_results": entities},
                timeout=15.0,
            )
            return anon_resp.json().get("text", text) if anon_resp.status_code == 200 else text
        except Exception as e:
            logger.warning("PII redaction failed: %s", e)
            return text

    def _extract_citations(self, answer: str, ranked: list[RetrievedChunk]) -> tuple[str, list[Citation]]:
        """Parse [Source N] markers from the generated answer into structured citations.

        Citations are deduplicated by document so the same source file is shown only
        once in the UI, and the answer markers are rewritten to stay consistent with
        the deduplicated citation list.
        """
        if not answer or not ranked:
            return answer, []

        # First pass: discover all cited source indices in the order they appear.
        ordered_indices: list[int] = []
        for match in re.finditer(r"\[Source\s*(\d+)\]", answer):
            idx = int(match.group(1))
            if idx < 1 or idx > len(ranked):
                continue
            if idx not in ordered_indices:
                ordered_indices.append(idx)

        # Build a deduplicated citation list, one entry per unique document.
        seen_doc_ids: set[str] = set()
        deduped_citations: list[Citation] = []
        old_to_new: dict[int, int] = {}
        for idx in ordered_indices:
            chunk = ranked[idx - 1]
            doc_id_str = str(chunk.doc_id)
            if doc_id_str in seen_doc_ids:
                # Map this source index to the existing citation for the same doc.
                for c in deduped_citations:
                    if str(c.doc_id) == doc_id_str:
                        old_to_new[idx] = c.index
                        break
                continue
            seen_doc_ids.add(doc_id_str)
            new_index = len(deduped_citations) + 1
            old_to_new[idx] = new_index
            deduped_citations.append(
                Citation(
                    index=new_index,
                    chunk_id=chunk.chunk_id,
                    doc_id=chunk.doc_id,
                    title=chunk.title,
                    content_snippet=chunk.content[:200] + ("..." if len(chunk.content) > 200 else ""),
                    relevance_score=chunk.score,
                    page_number=chunk.page_number,
                )
            )

        # Rewrite answer markers so [Source N] always refers to the deduped index.
        def _replace_marker(match: re.Match) -> str:
            idx = int(match.group(1))
            new_idx = old_to_new.get(idx, idx)
            return f"[Source {new_idx}]"

        rewritten = re.sub(r"\[Source\s*(\d+)\]", _replace_marker, answer)
        return rewritten, deduped_citations

    def _build_response(
        self,
        query_id,
        answer,
        ranked,
        chunks,
        authorized,
        acl_denied,
        cache_hit,
        guard_report,
        extra,
        citations: list[Citation] | None = None,
    ) -> QueryResponse:
        sources = [
            SourceDocument(
                chunk_id=c.chunk_id, doc_id=c.doc_id, title=c.title,
                content_snippet=c.content[:200] + ("..." if len(c.content) > 200 else ""),
                relevance_score=c.score, page_number=c.page_number,
            )
            for c in ranked[:5]
        ]
        return QueryResponse(
            query_id=query_id,
            answer=answer,
            sources=sources,
            citations=citations or [],
            metadata={
                "retrieval_count": len(chunks),
                "reranked_count": len(ranked),
                "acl_denied_count": acl_denied,
                "cache_hit": cache_hit,
                "guard": guard_report.summary,
                **extra,
            },
        )

    async def close(self):
        await self.http.aclose()
        await self.generator.close()
        await self.acl.close()
        await self.registry_store.close()
        await self.cache.close()
        await self.hybrid_retriever.close()


def get_or_create_ctx(req: QueryRequest) -> RequestContext:
    """Get existing request context or create one from query request."""
    ctx = get_context()
    if ctx is not None:
        return ctx
    return RequestContext(
        request_id=str(uuid.uuid4()),
        user_id=getattr(req, "user_id", "anonymous"),
        tenant_id=str(req.tenant_id),
        pipeline_id=str(req.pipeline_id) if req.pipeline_id else "",
    )
