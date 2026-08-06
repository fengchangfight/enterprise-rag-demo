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


def _score_passage(model, query: str, passage: str, max_length: int = 512) -> float:
    """Score a single passage, using sliding windows for long passages.

    Cross-encoders truncate at `max_length` tokens. For long documents like
    tables, the relevant row may fall outside the first window. We split the
    passage into overlapping token windows and return the best score.
    """
    tokenizer = getattr(model, "tokenizer", None)
    if tokenizer is None:
        # Fallback: single prediction if tokenizer is unavailable.
        score = model.predict([[query, passage]], show_progress_bar=False, convert_to_numpy=True)
        try:
            score = score.tolist()
        except AttributeError:
            score = list(score)
        return float(score[0])

    query_tokens = tokenizer.tokenize(query)
    # Reserve tokens for query, special tokens and a small margin.
    max_passage_tokens = max_length - len(query_tokens) - 6
    if max_passage_tokens < 64:
        max_passage_tokens = 64

    passage_tokens = tokenizer.tokenize(passage)
    if len(passage_tokens) <= max_passage_tokens:
        score = model.predict([[query, passage]], show_progress_bar=False, convert_to_numpy=True)
        try:
            score = score.tolist()
        except AttributeError:
            score = list(score)
        return float(score[0])

    # Sliding windows with 50% overlap.
    stride = max_passage_tokens // 2
    windows: list[str] = []
    for i in range(0, len(passage_tokens), stride):
        window_tokens = passage_tokens[i : i + max_passage_tokens]
        window_ids = tokenizer.convert_tokens_to_ids(window_tokens)
        window_text = tokenizer.decode(window_ids, skip_special_tokens=True)
        windows.append(window_text)
        if i + max_passage_tokens >= len(passage_tokens):
            break

    pairs = [[query, w] for w in windows]
    scores = model.predict(pairs, show_progress_bar=False, convert_to_numpy=True)
    try:
        scores = scores.tolist()
    except AttributeError:
        scores = list(scores)
    best = max(float(s) for s in scores)
    logger.debug(
        "Windowed rerank: query=%r windows=%d best=%.4f",
        query[:60], len(windows), best,
    )
    return best


@app.post("/rerank", response_model=RerankResponse)
async def rerank(req: RerankRequest):
    import time

    start = time.perf_counter()
    model = _load_model()

    try:
        raw_scores = [_score_passage(model, req.query, p) for p in req.passages]
    except Exception as exc:
        logger.exception("Reranking failed")
        raise HTTPException(502, f"reranker inference failed: {exc}") from exc

    # MS-MARCO cross-encoders output logits. Convert to probabilities so callers
    # can interpret scores on a stable 0-1 scale and combine them safely.
    def _sigmoid(x: float) -> float:
        return 1.0 / (1.0 + math.exp(-x))

    scores = [_sigmoid(s) for s in raw_scores]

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
