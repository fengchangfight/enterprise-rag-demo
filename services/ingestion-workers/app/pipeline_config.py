"""
Ingestion pipeline config loader.

Reads a pipeline_config from pipeline_registry — a named pipeline when
pipeline_name is given, otherwise the tenant's default pipeline — and
extracts the `ingestion` subtree (chunking / embedding / redaction).
Results are cached in-process per (tenant, pipeline) for 60 seconds.
Environment variables take highest precedence over stored config.
"""

import copy
import json
import logging
import os
import time
import uuid

logger = logging.getLogger("pipeline-config")

CACHE_TTL_SECONDS = 60

DEFAULT_INGESTION_CONFIG = {
    "vector_space": "general",
    "chunking": {
        "chunk_size_chars": 2048,
        "chunk_overlap_chars": 512,
    },
    "embedding": {
        "model": "zhipu-embedding-2",
        "batch_size": 32,
    },
    "redaction": {
        "enabled": True,
        "classifications": ["public", "internal"],
        "entities": [
            "PERSON", "EMAIL_ADDRESS", "PHONE_NUMBER", "CREDIT_CARD",
            "US_SSN", "US_PASSPORT", "IBAN_CODE", "IP_ADDRESS", "DATE_OF_BIRTH",
        ],
    },
}

# (tenant_id, pipeline_name or "") -> (loaded_at_monotonic, config)
_cache: dict[tuple[str, str], tuple[float, dict]] = {}


def _apply_env_overrides(config: dict) -> dict:
    """Environment variables override stored config (highest precedence)."""
    if os.getenv("CHUNK_SIZE_CHARS"):
        config["chunking"]["chunk_size_chars"] = int(os.environ["CHUNK_SIZE_CHARS"])
    if os.getenv("CHUNK_OVERLAP_CHARS"):
        config["chunking"]["chunk_overlap_chars"] = int(os.environ["CHUNK_OVERLAP_CHARS"])
    if os.getenv("EMBEDDING_BATCH_SIZE"):
        config["embedding"]["batch_size"] = int(os.environ["EMBEDDING_BATCH_SIZE"])
    redaction_enabled = os.getenv("REDACTION_ENABLED")
    if redaction_enabled is not None:
        config["redaction"]["enabled"] = redaction_enabled.strip().lower() in ("1", "true", "yes", "on")
    return config


def _merge_ingestion_config(config: dict, pipeline_config: dict | None) -> dict:
    """Merge a stored pipeline_config (or snapshot) over config."""
    if not pipeline_config:
        return config
    stored = pipeline_config.get("ingestion") or {}
    if isinstance(pipeline_config.get("vector_space"), str):
        config["vector_space"] = pipeline_config["vector_space"]
    if isinstance(stored.get("vector_space"), str):
        config["vector_space"] = stored["vector_space"]
    for section in ("chunking", "embedding", "redaction"):
        if isinstance(stored.get(section), dict):
            config[section].update(stored[section])
    return config


async def get_ingestion_config(
    pg,
    tenant_id,
    pipeline_name: str | None = None,
    pipeline_snapshot: dict | None = None,
) -> dict:
    """Return the ingestion config for a tenant, merged over defaults.

    If pipeline_snapshot is provided it is used as-is (job-time snapshot).
    Otherwise, when pipeline_name is given, the named pipeline's config is
    loaded from the registry; if it is not found, a warning is logged and the
    tenant's default pipeline is used instead. Falls back to
    DEFAULT_INGESTION_CONFIG when no pipeline is registered or fields are
    missing. Cached for CACHE_TTL_SECONDS.
    """
    cache_name = pipeline_name or ""
    if pipeline_snapshot is not None:
        cache_name = "snapshot:" + (pipeline_snapshot.get("pipeline_name") or cache_name)

    key = (str(tenant_id) if tenant_id else "_default", cache_name)
    now = time.monotonic()
    cached = _cache.get(key)
    if cached and now - cached[0] < CACHE_TTL_SECONDS:
        return cached[1]

    config = copy.deepcopy(DEFAULT_INGESTION_CONFIG)

    if pipeline_snapshot is not None:
        config = _merge_ingestion_config(config, pipeline_snapshot)
        config = _apply_env_overrides(config)
        _cache[key] = (now, config)
        return config

    try:
        tenant_uuid = uuid.UUID(str(tenant_id)) if tenant_id else None
    except (ValueError, AttributeError):
        tenant_uuid = None

    if tenant_uuid is not None:
        try:
            row = None
            if pipeline_name:
                row = await pg.fetchrow(
                    """SELECT pipeline_config FROM pipeline_registry
                       WHERE tenant_id = $1 AND pipeline_name = $2 AND is_active = true""",
                    tenant_uuid, pipeline_name,
                )
                if row is None:
                    logger.warning(
                        "Pipeline %r not found for tenant=%s, falling back to default pipeline",
                        pipeline_name, tenant_id,
                    )
            if row is None:
                row = await pg.fetchrow(
                    """SELECT pipeline_config FROM pipeline_registry
                       WHERE tenant_id = $1 AND is_default = true AND is_active = true""",
                    tenant_uuid,
                )
            pipeline_config = row["pipeline_config"] if row else None
            if isinstance(pipeline_config, str):
                pipeline_config = json.loads(pipeline_config)
            config = _merge_ingestion_config(config, pipeline_config)
        except Exception as e:
            logger.warning("Failed to load pipeline config for tenant=%s pipeline=%r, using defaults: %s", tenant_id, pipeline_name, e)

    config = _apply_env_overrides(config)
    _cache[key] = (now, config)
    return config
