"""
Embedding microservice — pluggable multi-provider architecture.

Supported providers (config-driven via env vars):
  - OpenAI-compatible API (ZhipuAI, OpenAI, any /v1/embeddings endpoint)
  - Sentence-Transformers local inference (MiniLM, BGE, etc.)

Providers are registered at startup from environment variables.
Add a new provider: implement BaseEmbeddingProvider, register it in startup().
"""

from __future__ import annotations

import logging
import os
import time
from abc import ABC, abstractmethod
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("embedding-service")

# ── Schemas ──────────────────────────────────────────────────────

class EmbedRequest(BaseModel):
    texts: list[str] = Field(..., min_length=1, max_length=256)
    normalize: bool = True
    model: str | None = None  # if None, uses the default provider


class EmbedResponse(BaseModel):
    embeddings: list[list[float]]
    dimensions: int
    model: str
    count: int
    latency_ms: float


class HealthResponse(BaseModel):
    status: str
    default_model: str
    dimensions: int
    providers: list[str]


# ── Provider Interface ───────────────────────────────────────────

class BaseEmbeddingProvider(ABC):
    """A pluggable embedding backend."""

    @abstractmethod
    async def embed(self, texts: list[str]) -> list[list[float]]:
        ...

    @property
    @abstractmethod
    def model_name(self) -> str:
        ...

    @property
    @abstractmethod
    def dimensions(self) -> int:
        ...

    @property
    @abstractmethod
    def provider_name(self) -> str:
        ...


# ── OpenAI-Compatible Provider (ZhipuAI, OpenAI, etc.) ──────────

class OpenAICompatibleProvider(BaseEmbeddingProvider):
    """Any provider with an OpenAI-compatible /embeddings endpoint.

    Env vars:
      EMBED_API_KEY=sk-xxx           (required)
      EMBED_BASE_URL=https://.../v1  (required)
      EMBED_MODEL_NAME=embedding-2   (required)
      EMBED_DIMENSIONS=1024          (optional, auto-detect if 0)
    """

    def __init__(self, api_key: str, base_url: str, model: str, dims: int = 0):
        self._api_key = api_key
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._dims = dims
        self._provider = "openai-compatible"

    @property
    def model_name(self) -> str:
        return self._model

    @property
    def dimensions(self) -> int:
        return self._dims

    @property
    def provider_name(self) -> str:
        return self._provider

    def set_provider_name(self, name: str):
        self._provider = name

    async def embed(self, texts: list[str]) -> list[list[float]]:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{self._base_url}/embeddings",
                headers={
                    "Authorization": f"Bearer {self._api_key}",
                    "Content-Type": "application/json",
                },
                json={"model": self._model, "input": texts},
            )
            if resp.status_code != 200:
                raise HTTPException(
                    502,
                    f"{self._provider} API error {resp.status_code}: {resp.text[:300]}",
                )
            data = resp.json()
            embeddings = [item["embedding"] for item in data["data"]]
            # Auto-detect dimensions on first call
            if self._dims == 0 and embeddings:
                self._dims = len(embeddings[0])
                logger.info("Auto-detected %s dims=%d", self._model, self._dims)
            return embeddings


# ── Sentence-Transformer Provider (local MiniLM / BGE / etc.) ───

class SentenceTransformerProvider(BaseEmbeddingProvider):
    """Local inference via sentence-transformers.

    Env vars:
      LOCAL_EMBEDDING_MODEL=all-MiniLM-L6-v2
      LOCAL_EMBEDDING_DEVICE=cpu|cuda
      LOCAL_EMBEDDING_DIMS=384
    """

    def __init__(self, model_id: str, device: str = "cpu", dims: int = 0):
        self._model_id = model_id
        self._dims = dims
        self._provider = "sentence-transformers"
        self._device = device
        self._model = None  # lazy load

    @property
    def model_name(self) -> str:
        return self._model_id

    @property
    def dimensions(self) -> int:
        return self._dims

    @property
    def provider_name(self) -> str:
        return self._provider

    def _load(self):
        if self._model is not None:
            return
        try:
            from sentence_transformers import SentenceTransformer
        except ImportError:
            raise HTTPException(
                503,
                "sentence-transformers not installed. "
                "Rebuild image with --build-arg INSTALL_LOCAL_EMBEDDING=true",
            )
        logger.info("Loading local model %s on %s...", self._model_id, self._device)
        self._model = SentenceTransformer(self._model_id, device=self._device)
        if self._dims == 0:
            self._dims = self._model.get_sentence_embedding_dimension()
            logger.info("Detected %s dims=%d", self._model_id, self._dims)

    async def embed(self, texts: list[str]) -> list[list[float]]:
        import asyncio
        self._load()
        embeddings = await asyncio.to_thread(
            self._model.encode, texts, normalize_embeddings=True
        )
        return embeddings.tolist()


# ── Provider Registry ────────────────────────────────────────────

class ProviderRegistry:
    _providers: dict[str, BaseEmbeddingProvider] = {}
    _default: str | None = None

    def register(self, provider: BaseEmbeddingProvider, is_default: bool = False):
        self._providers[provider.model_name] = provider
        if is_default or self._default is None:
            self._default = provider.model_name
        logger.info(
            "Registered %s provider: model=%s dims=%d",
            provider.provider_name, provider.model_name, provider.dimensions,
        )

    def get(self, model_name: str | None) -> BaseEmbeddingProvider:
        if model_name and model_name in self._providers:
            return self._providers[model_name]
        if self._default and self._default in self._providers:
            return self._providers[self._default]
        if self._providers:
            return next(iter(self._providers.values()))
        raise HTTPException(503, "No embedding provider configured")

    def list_providers(self) -> list[str]:
        return list(self._providers.keys())


registry = ProviderRegistry()


def _register_openai_compatible(
    prefix: str,
    default_model: str,
    default_url: str,
    provider_name: str,
    is_default: bool,
):
    """Register an OpenAI-compatible provider from env vars with prefix.

    Env: {PREFIX}_API_KEY, {PREFIX}_BASE_URL, {PREFIX}_MODEL, {PREFIX}_DIMS
    """
    api_key = os.getenv(f"{prefix}_API_KEY", "")
    if not api_key:
        return
    base_url = os.getenv(f"{prefix}_BASE_URL", default_url)
    model = os.getenv(f"{prefix}_MODEL", default_model)
    dims = int(os.getenv(f"{prefix}_DIMS", "0"))
    p = OpenAICompatibleProvider(api_key, base_url, model, dims)
    p.set_provider_name(provider_name)
    registry.register(p, is_default=is_default)


def _register_local(prefix: str, default_model: str, is_default: bool):
    """Register a local SentenceTransformer provider from env vars.

    Env: {PREFIX}_MODEL, {PREFIX}_DEVICE, {PREFIX}_DIMS
    """
    model_id = os.getenv(f"{prefix}_MODEL", "")
    if not model_id:
        return
    device = os.getenv(f"{prefix}_DEVICE", "cpu")
    dims = int(os.getenv(f"{prefix}_DIMS", "0"))
    registry.register(
        SentenceTransformerProvider(model_id, device, dims),
        is_default=is_default,
    )


def _register_from_env():
    """Discover and register providers from environment variables.

    Supported patterns:
      ZHIPU_API_KEY=xxx → registers ZhipuAI provider (default if first)
      OPENAI_API_KEY=xxx → registers OpenAI provider
      LOCAL_EMBEDDING_MODEL=all-MiniLM-L6-v2 → registers local ST provider

    ZhipuAI is the default unless LOCAL_EMBEDDING_DEFAULT=true.
    Register order determines fallback priority.
    """
    local_is_default = os.getenv("LOCAL_EMBEDDING_DEFAULT", "").lower() in ("1", "true", "yes")

    # ZhipuAI
    _register_openai_compatible(
        "ZHIPU",
        "embedding-2",
        "https://open.bigmodel.cn/api/paas/v4",
        "zhipuai",
        is_default=not local_is_default,
    )

    # OpenAI / any compatible
    _register_openai_compatible(
        "OPENAI",
        "text-embedding-3-small",
        "https://api.openai.com/v1",
        "openai",
        is_default=False,
    )

    # Local sentence-transformers
    _register_local("LOCAL_EMBEDDING", "", is_default=local_is_default)


# ── FastAPI ──────────────────────────────────────────────────────

@asynccontextmanager
async def lifespan(_app: FastAPI):
    _register_from_env()
    yield

app = FastAPI(title="RAG Embedding Service", version="3.0.0", lifespan=lifespan)


@app.get("/health", response_model=HealthResponse)
async def health():
    try:
        default = registry.get(None)
        return HealthResponse(
            status="healthy",
            default_model=default.model_name,
            dimensions=default.dimensions,
            providers=registry.list_providers(),
        )
    except HTTPException:
        return HealthResponse(
            status="no_providers",
            default_model="",
            dimensions=0,
            providers=[],
        )


@app.post("/embed", response_model=EmbedResponse)
async def embed_single(text: str, normalize: bool = True, model: str | None = None):
    result = await _do_embed([text], model)
    return EmbedResponse(
        embeddings=result["embeddings"],
        dimensions=result["dimensions"],
        model=result["model"],
        count=1,
        latency_ms=result["latency_ms"],
    )


@app.post("/embed/batch", response_model=EmbedResponse)
async def embed_batch(req: EmbedRequest):
    result = await _do_embed(req.texts, req.model)
    return EmbedResponse(
        embeddings=result["embeddings"],
        dimensions=result["dimensions"],
        model=result["model"],
        count=len(req.texts),
        latency_ms=result["latency_ms"],
    )


async def _do_embed(texts: list[str], model_name: str | None = None) -> dict:
    provider = registry.get(model_name)
    batch_size = int(os.getenv("EMBEDDING_BATCH_SIZE", "32"))

    start = time.perf_counter()
    all_embeddings: list[list[float]] = []
    for i in range(0, len(texts), batch_size):
        batch = texts[i : i + batch_size]
        all_embeddings.extend(await provider.embed(batch))

    elapsed_ms = (time.perf_counter() - start) * 1000
    return {
        "embeddings": all_embeddings,
        "dimensions": provider.dimensions,
        "model": provider.model_name,
        "latency_ms": round(elapsed_ms, 2),
    }
