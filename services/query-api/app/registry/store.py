"""
Pipeline registry store for the query API.

Reads pipeline configurations and derives the set of searchable vector spaces
from the tenant's active ingestion pipelines. Retrieval targets are strictly
limited to (vector_space, embedding_model) combinations that have been defined
in an ingestion pipeline config — this guarantees we only query Qdrant
collections that actually exist.
"""

from __future__ import annotations

import json
import logging
import os
from dataclasses import dataclass
from typing import Any

import asyncpg

logger = logging.getLogger(__name__)

POSTGRES_URL = os.getenv(
    "POSTGRES_URL",
    "postgresql://ragadmin:changeme_rag_2024@localhost:5432/ragpipeline",
)
# asyncpg expects "postgresql://" not "postgresql+asyncpg://"
PG_DSN = POSTGRES_URL.replace("postgresql+asyncpg://", "postgresql://")


@dataclass(frozen=True)
class RetrievalTarget:
    """One searchable (vector_space, embedding_model) pair."""

    vector_space: str
    embedding_model: str
    weight: float = 1.0

    @property
    def collection_suffix(self) -> str:
        """Human-readable identifier used in metadata."""
        return f"{self.vector_space}/{self.embedding_model}"


class PipelineRegistryStore:
    """Async PostgreSQL store for pipeline_registry lookups."""

    def __init__(self, dsn: str | None = None):
        self._dsn = dsn or PG_DSN
        self._pool: asyncpg.Pool | None = None

    async def _ensure_pool(self) -> asyncpg.Pool:
        if self._pool is None:
            self._pool = await asyncpg.create_pool(self._dsn, min_size=1, max_size=5)
        return self._pool

    async def get_pipeline_config(
        self, tenant_id: str, pipeline_id: str | None = None
    ) -> dict[str, Any] | None:
        """Load a query pipeline config by id, or the tenant default if id is None."""
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            if pipeline_id:
                row = await conn.fetchrow(
                    "SELECT pipeline_config FROM pipeline_registry "
                    "WHERE tenant_id = $1 AND id = $2 AND is_active = true",
                    tenant_id, pipeline_id,
                )
            else:
                row = await conn.fetchrow(
                    "SELECT pipeline_config FROM pipeline_registry "
                    "WHERE tenant_id = $1 AND is_default = true AND is_active = true",
                    tenant_id,
                )
            if not row:
                return None
            config = row["pipeline_config"]
            if isinstance(config, str):
                config = json.loads(config)
            return config

    async def get_ingestion_targets(self, tenant_id: str) -> list[RetrievalTarget]:
        """
        Derive all searchable (vector_space, embedding_model) combinations from
        active ingestion pipelines for the tenant.
        """
        pool = await self._ensure_pool()
        async with pool.acquire() as conn:
            rows = await conn.fetch(
                """
                SELECT DISTINCT
                    COALESCE(pipeline_config->>'vector_space', 'general') AS vector_space,
                    pipeline_config->'ingestion'->'embedding'->>'model' AS embedding_model
                FROM pipeline_registry
                WHERE tenant_id = $1
                  AND is_active = true
                  AND pipeline_config->'ingestion'->'embedding'->>'model' IS NOT NULL
                """,
                tenant_id,
            )

        targets: list[RetrievalTarget] = []
        for row in rows:
            vs = row["vector_space"] or "general"
            model = row["embedding_model"]
            if not model:
                continue
            targets.append(RetrievalTarget(vector_space=vs, embedding_model=model))

        # De-duplicate while preserving order.
        seen: set[tuple[str, str]] = set()
        unique: list[RetrievalTarget] = []
        for t in targets:
            key = (t.vector_space, t.embedding_model)
            if key in seen:
                continue
            seen.add(key)
            unique.append(t)

        if not unique:
            logger.warning(
                "No ingestion targets found for tenant %s; falling back to general/zhipu-embedding-2",
                tenant_id,
            )
            unique.append(RetrievalTarget("general", "zhipu-embedding-2"))

        return unique

    async def validate_and_resolve_targets(
        self,
        tenant_id: str,
        configured_targets: list[dict[str, Any]] | None,
    ) -> list[RetrievalTarget]:
        """
        Resolve the final list of retrieval targets.

        - If `configured_targets` is provided, it must be a subset of the
          ingestion-derived targets; unknown targets are skipped with a warning.
        - If not provided, all ingestion-derived targets are used.
        """
        allowed = await self.get_ingestion_targets(tenant_id)
        allowed_set = {(t.vector_space, t.embedding_model) for t in allowed}

        if not configured_targets:
            logger.info(
                "Using %d ingestion-derived retrieval target(s) for tenant %s",
                len(allowed), tenant_id,
            )
            return allowed

        resolved: list[RetrievalTarget] = []
        for raw in configured_targets:
            vs = raw.get("vector_space") or "general"
            model = raw.get("embedding", {}).get("model") or raw.get("embedding_model")
            if not model:
                logger.warning("Skipping retrieval target without model: %s", raw)
                continue
            if (vs, model) not in allowed_set:
                logger.warning(
                    "Retrieval target (%s, %s) is not defined by any ingestion pipeline; skipping",
                    vs, model,
                )
                continue
            weight = float(raw.get("weight", 1.0))
            resolved.append(RetrievalTarget(vector_space=vs, embedding_model=model, weight=weight))

        if not resolved:
            logger.warning(
                "All configured retrieval targets were invalid for tenant %s; falling back to ingestion-derived targets",
                tenant_id,
            )
            return allowed

        return resolved

    async def close(self):
        if self._pool is not None:
            await self._pool.close()
            self._pool = None
