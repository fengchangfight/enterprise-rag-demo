"""
Query API routes.
"""

import asyncio
import json
import logging
import time
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, HTTPException
from sse_starlette.sse import EventSourceResponse

from ..models.schemas import (
    HealthResponse,
    QueryRequest,
    QueryResponse,
    SourceDocument,
)
from ..orchestration.pipeline import RAGPipeline

logger = logging.getLogger(__name__)
router = APIRouter()

# Global pipeline instance (initialized lazily)
_pipeline: RAGPipeline | None = None


def get_pipeline() -> RAGPipeline:
    global _pipeline
    if _pipeline is None:
        _pipeline = RAGPipeline()
    return _pipeline


@router.get("/health", response_model=HealthResponse)
async def health():
    return HealthResponse()


@router.get("/api/v1/health/ready")
async def ready():
    pipeline = get_pipeline()
    ok = await pipeline.check_ready()
    if not ok:
        raise HTTPException(503, "Not all dependencies are ready")
    return {"status": "ready"}


@router.post("/api/v1/query", response_model=QueryResponse)
async def query(req: QueryRequest):
    """Sync RAG query. Returns full response."""
    pipeline = get_pipeline()
    start = time.perf_counter()

    try:
        result = await pipeline.execute(req)
    except Exception as e:
        logger.exception("Query failed")
        raise HTTPException(500, f"Query pipeline failed: {e}")

    latency_ms = (time.perf_counter() - start) * 1000
    result.metadata["latency_ms"] = round(latency_ms, 2)

    return result


@router.post("/api/v1/query/stream")
async def query_stream(req: QueryRequest):
    """Streaming RAG query via SSE."""
    pipeline = get_pipeline()

    async def event_generator():
        start = time.perf_counter()
        query_id = str(uuid.uuid4())

        yield {"event": "start", "data": json.dumps({
            "query_id": query_id,
            "pipeline": "default",
        })}

        try:
            # Retrieve
            retrieve_start = time.perf_counter()
            chunks = await pipeline.retrieve(req)
            retrieve_ms = (time.perf_counter() - retrieve_start) * 1000
            yield {"event": "retrieval", "data": json.dumps({
                "count": len(chunks),
                "latency_ms": round(retrieve_ms, 2),
            })}

            # Rerank
            rerank_start = time.perf_counter()
            ranked = await pipeline.rerank(req.query, chunks)
            rerank_ms = (time.perf_counter() - rerank_start) * 1000
            top_score = ranked[0].score if ranked else 0
            yield {"event": "rerank", "data": json.dumps({
                "count": len(ranked),
                "top_score": round(top_score, 4),
                "latency_ms": round(rerank_ms, 2),
            })}

            # Generate (stream tokens)
            context_chunks = [c.content for c in ranked[:5]]
            token_idx = 0
            async for token in pipeline.generate_stream(req.query, context_chunks):
                yield {"event": "token", "data": json.dumps({
                    "token": token,
                    "index": token_idx,
                })}
                token_idx += 1

            # Sources
            for src in ranked[:5]:
                yield {"event": "source", "data": json.dumps({
                    "title": src.title,
                    "chunk_id": str(src.chunk_id),
                    "score": round(src.score, 4),
                })}

            total_ms = (time.perf_counter() - start) * 1000
            yield {"event": "done", "data": json.dumps({
                "query_id": query_id,
                "total_tokens": token_idx,
                "latency_ms": round(total_ms, 2),
            })}

        except Exception as e:
            logger.exception("Streaming query failed")
            yield {"event": "error", "data": json.dumps({
                "code": "pipeline_error",
                "message": str(e),
            })}

    return EventSourceResponse(event_generator())
