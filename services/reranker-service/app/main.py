"""
Reranker microservice — cross-encoder based passage reranking for RAG.

Exposes:
  POST /rerank   — score a list of passages for a query
  GET  /health   — service health + model info

The model is loaded lazily on the first request and cached for the lifetime
of the worker. Default model is the small but effective MS-MARCO MiniLM.
"""

from __future__ import annotations

import logging
import math
import os
from dataclasses import dataclass
from typing import Any

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("reranker-service")

DEFAULT_MODEL = os.getenv("RERANKER_MODEL", "cross-encoder/ms-marco-MiniLM-L-6-v2")
MODEL_CACHE_DIR = os.getenv("RERANKER_CACHE_DIR", "/app/models")
MAX_BATCH = int(os.getenv("RERANKER_MAX_BATCH", "128"))

# ------------------------------------------------------------------
# Lazy model cache (one per worker process)
# ------------------------------------------------------------------

_model_name: str | None = None
_cross_encoder: Any | None = None


def _load_model() -> Any:
    """Lazy-load the cross-encoder model."""
    global _cross_encoder, _model_name
    if _cross_encoder is None:
        _model_name = DEFAULT_MODEL
        logger.info("Loading cross-encoder model: %s", _model_name)
        try:
            from sentence_transformers import CrossEncoder
        except ImportError as exc:  # pragma: no cover
            logger.exception("sentence-transformers is not installed")
            raise HTTPException(500, "reranker model library not installed") from exc

        # trust_remote_code=false for security; cache_dir keeps downloads persistent
        # Prefer a local snapshot under MODEL_CACHE_DIR to avoid network calls.
        local_snapshot = os.path.join(MODEL_CACHE_DIR, _model_name.replace("/", "_"))
        model_path = local_snapshot if os.path.isdir(local_snapshot) else _model_name
        logger.info("Using reranker model path: %s", model_path)
        _cross_encoder = CrossEncoder(
            model_path,
            trust_remote_code=False,
            max_length=512,
            device="cpu",
            cache_dir=MODEL_CACHE_DIR,
        )
        logger.info("Cross-encoder loaded: %s", _model_name)
    return _cross_encoder


# ------------------------------------------------------------------
# Schemas
# ------------------------------------------------------------------

class RerankRequest(BaseModel):
    query: str = Field(..., min_length=1)
    passages: list[str] = Field(..., min_length=1, max_length=MAX_BATCH)
    return_passages: bool = False


class RerankResult(BaseModel):
    index: int
    score: float
    passage: str | None = None


class RerankResponse(BaseModel):
    model: str
    results: list[RerankResult]
    latency_ms: float


class HealthResponse(BaseModel):
    status: str
    model: str
    loaded: bool


# ------------------------------------------------------------------
# FastAPI
# ------------------------------------------------------------------

app = FastAPI(title="RAG Reranker Service", version="1.0.0")


@app.get("/health", response_model=HealthResponse)
async def health():
    return HealthResponse(
        status="healthy",
        model=DEFAULT_MODEL,
        loaded=_cross_encoder is not None,
    )


@app.post("/rerank", response_model=RerankResponse)
async def rerank(req: RerankRequest):
    import time

    start = time.perf_counter()
    model = _load_model()

    pairs = [[req.query, p] for p in req.passages]
    try:
        scores = model.predict(pairs, show_progress_bar=False, convert_to_numpy=True)
    except Exception as exc:
        logger.exception("Reranking failed")
        raise HTTPException(502, f"reranker inference failed: {exc}") from exc

    # scores may be a numpy array or list
    try:
        scores = scores.tolist()
    except AttributeError:
        scores = list(scores)

    # MS-MARCO cross-encoders output logits. Convert to probabilities so callers
    # can interpret scores on a stable 0-1 scale and combine them safely.
    def _sigmoid(x: float) -> float:
        return 1.0 / (1.0 + math.exp(-x))

    scores = [_sigmoid(s) for s in scores]

    indexed = sorted(
        enumerate(scores),
        key=lambda x: x[1],
        reverse=True,
    )
    results = [
        RerankResult(
            index=idx,
            score=float(score),
            passage=req.passages[idx] if req.return_passages else None,
        )
        for idx, score in indexed
    ]

    latency_ms = (time.perf_counter() - start) * 1000
    logger.info(
        "Reranked %d passages in %.2f ms (model=%s)",
        len(req.passages), latency_ms, DEFAULT_MODEL,
    )
    return RerankResponse(model=DEFAULT_MODEL, results=results, latency_ms=latency_ms)


if __name__ == "__main__":
    import uvicorn

    port = int(os.getenv("PORT", "8500"))
    uvicorn.run(app, host="0.0.0.0", port=port)
