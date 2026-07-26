"""
Embedding microservice — ZhipuAI embedding-2 API proxy.

Replaces local all-MiniLM-L6-v2 with cloud API call.
Saves ~600MB RAM, faster (GPU-backed), no local model to download.

Auto-detects vector dimension from first API response.
"""

import os
import time
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

# --- Configuration ---
ZHIPU_API_KEY = os.getenv("ZHIPU_API_KEY", "")
ZHIPU_EMBEDDING_MODEL = os.getenv("ZHIPU_EMBEDDING_MODEL", "embedding-2")
ZHIPU_BASE_URL = os.getenv("ZHIPU_BASE_URL", "https://open.bigmodel.cn/api/paas/v4")
EMBEDDING_BATCH_SIZE = int(os.getenv("EMBEDDING_BATCH_SIZE", "32"))

# Auto-detected on first call
DIMS: int = int(os.getenv("EMBEDDING_DIM", "0"))  # 0 = auto-detect
MODEL_NAME: str = ZHIPU_EMBEDDING_MODEL


# --- Schemas ---
class EmbedRequest(BaseModel):
    texts: list[str] = Field(..., min_length=1, max_length=256)
    normalize: bool = True


class EmbedResponse(BaseModel):
    embeddings: list[list[float]]
    dimensions: int
    model: str
    count: int
    latency_ms: float


class HealthResponse(BaseModel):
    status: str
    model: str
    dimensions: int
    provider: str


# --- FastAPI ---
app = FastAPI(
    title="RAG Embedding Service",
    version="2.0.0",
    description="ZhipuAI embedding-2 API proxy",
)


@app.get("/health", response_model=HealthResponse)
async def health():
    if not ZHIPU_API_KEY:
        raise HTTPException(503, "ZHIPU_API_KEY not configured")
    return HealthResponse(
        status="healthy",
        model=MODEL_NAME,
        dimensions=DIMS if DIMS > 0 else 0,
        provider="zhipuai",
    )


@app.post("/embed", response_model=EmbedResponse)
async def embed_single(text: str, normalize: bool = True):
    """Embed a single text string via ZhipuAI API."""
    result = await _embed_batch([text])
    return EmbedResponse(
        embeddings=result["embeddings"],
        dimensions=result["dimensions"],
        model=result["model"],
        count=1,
        latency_ms=result["latency_ms"],
    )


@app.post("/embed/batch", response_model=EmbedResponse)
async def embed_batch(req: EmbedRequest):
    """Embed a batch of text strings via ZhipuAI API."""
    all_embeddings = []
    total_latency = 0.0

    for i in range(0, len(req.texts), EMBEDDING_BATCH_SIZE):
        batch = req.texts[i : i + EMBEDDING_BATCH_SIZE]
        result = await _embed_batch(batch)
        all_embeddings.extend(result["embeddings"])
        total_latency += result["latency_ms"]

    return EmbedResponse(
        embeddings=all_embeddings,
        dimensions=result["dimensions"],
        model=result["model"],
        count=len(req.texts),
        latency_ms=round(total_latency, 2),
    )


async def _embed_batch(texts: list[str]) -> dict:
    """Call ZhipuAI embedding API. Auto-detects dimension on first call."""
    global DIMS

    if not ZHIPU_API_KEY:
        raise HTTPException(503, "ZHIPU_API_KEY not configured")

    start = time.perf_counter()

    async with httpx.AsyncClient(timeout=30.0) as client:
        resp = await client.post(
            f"{ZHIPU_BASE_URL}/embeddings",
            headers={
                "Authorization": f"Bearer {ZHIPU_API_KEY}",
                "Content-Type": "application/json",
            },
            json={
                "model": ZHIPU_EMBEDDING_MODEL,
                "input": texts,
            },
        )

        if resp.status_code != 200:
            raise HTTPException(
                502,
                f"ZhipuAI API error: {resp.status_code} {resp.text[:300]}",
            )

        data = resp.json()

    elapsed_ms = (time.perf_counter() - start) * 1000

    embeddings = [item["embedding"] for item in data["data"]]

    # Auto-detect dimension
    if DIMS == 0 and embeddings:
        DIMS = len(embeddings[0])

    return {
        "embeddings": embeddings,
        "dimensions": DIMS,
        "model": data.get("model", ZHIPU_EMBEDDING_MODEL),
        "latency_ms": round(elapsed_ms, 2),
    }
