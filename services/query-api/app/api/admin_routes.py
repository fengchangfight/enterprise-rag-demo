"""
Admin emergency endpoints — control plane for debugging and incident response.

Mount at /api/v1/admin in main.py.
"""

import json
import logging
import os
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, HTTPException, Query

from ..cache.semantic_cache import SemanticCache
from ..resilience.resilience import DegradationLevel, get_resilience
from ..routing.router import QueryRouter
from ..log_utils import RequestContext, log_query_summary

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/v1/admin", tags=["admin"])

ADMIN_KEY = os.getenv("ADMIN_API_KEY", "admin-secret-change-me")


def _auth(api_key: str = Query(..., alias="key")):
    if api_key != ADMIN_KEY:
        raise HTTPException(403, "Invalid admin API key")
    return True


# ── System Status ──


@router.get("/status")
async def system_status(key: str = Query(...)):
    """Full system health snapshot — all resilience components, degradation, stats."""
    _auth(key)
    resilience = get_resilience()
    return {
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "degradation": {
            "level": resilience.degradation.level.name,
            "level_value": resilience.degradation.level.value,
            "restrictions": resilience.degradation.active_restrictions,
            "user_message": resilience.degradation.user_message(),
            "changed_at": datetime.fromtimestamp(
                resilience.degradation.level_changed_at, tz=timezone.utc
            ).isoformat(),
        },
        "circuit_breakers": {
            name: {
                "state": cb.state.name,
                "recent_failures": len(cb.failure_timestamps),
                "total_failures": cb.total_failures,
                "total_successes": cb.total_successes,
            }
            for name, cb in resilience.circuit_breakers.items()
        },
        "rate_limiter": resilience.rate_limiter.get_stats(),
        "env": {
            "rate_limit_enabled": os.getenv("RATE_LIMIT_ENABLED", "true"),
            "circuit_breaker_enabled": os.getenv("CIRCUIT_BREAKER_ENABLED", "true"),
            "degradation_enabled": os.getenv("DEGRADE_ENABLED", "true"),
            "smart_routing_enabled": os.getenv("SMART_ROUTING_ENABLED", "true"),
            "semantic_cache_enabled": os.getenv("SEMANTIC_CACHE_ENABLED", "true"),
            "guard_enabled": os.getenv("GUARD_ENABLED", "true"),
            "acl_enabled": os.getenv("ACL_ENABLED", "true"),
        },
    }


# ── Degradation Override ──


@router.post("/degradation/force")
async def force_degradation(
    level: str = Query(..., description="NORMAL|LIGHT|MODERATE|SEVERE|EMERGENCY"),
    key: str = Query(...),
):
    """Manually set degradation level. Overrides auto-escalation."""
    _auth(key)
    try:
        target = DegradationLevel[level.upper()]
    except KeyError:
        raise HTTPException(400, f"Invalid level. Choices: {[l.name for l in DegradationLevel]}")

    resilience = get_resilience()
    resilience.degradation.force_level(target)

    return {
        "status": "ok",
        "previous_level": "see logs",
        "new_level": target.name,
        "restrictions": resilience.degradation.active_restrictions,
        "warning": "Manual override active. System will NOT auto-recover until reset to NORMAL.",
    }


@router.post("/degradation/reset")
async def reset_degradation(key: str = Query(...)):
    """Reset degradation to NORMAL (re-enable auto-escalation)."""
    _auth(key)
    resilience = get_resilience()
    resilience.degradation.force_level(DegradationLevel.NORMAL)
    return {"status": "ok", "level": "NORMAL", "message": "Auto-escalation re-enabled."}


# ── Circuit Breaker Control ──


@router.post("/circuit-breaker/reset")
async def reset_circuit_breaker(
    name: str = Query(..., description="litellm|qdrant|embedding|presidio"),
    key: str = Query(...),
):
    """Force-reset a circuit breaker to CLOSED state."""
    _auth(key)
    resilience = get_resilience()
    if name not in resilience.circuit_breakers:
        raise HTTPException(400, f"Unknown CB: {name}. Choices: {list(resilience.circuit_breakers.keys())}")

    cb = resilience.circuit_breakers[name]
    from ..resilience.resilience import CircuitState
    cb.state = CircuitState.CLOSED
    cb.failure_timestamps.clear()
    cb.success_count = 0

    return {"status": "ok", "circuit_breaker": name, "new_state": "CLOSED"}


# ── Cache Control ──


@router.post("/cache/invalidate")
async def invalidate_cache(
    tenant_id: str = Query(...),
    query_hash: str | None = None,
    key: str = Query(...),
):
    """Invalidate semantic cache for a tenant (or specific query)."""
    _auth(key)
    # Import here to avoid circular dependency; use the global cache
    from ..cache.semantic_cache import SemanticCache
    from uuid import UUID
    cache = SemanticCache()
    await cache.invalidate(UUID(tenant_id), query_hash)
    scope = f"query_hash={query_hash}" if query_hash else "ALL"
    return {"status": "ok", "tenant_id": tenant_id, "invalidated": scope}


@router.get("/cache/stats")
async def cache_stats(key: str = Query(...)):
    """Get semantic cache hit/miss stats."""
    _auth(key)
    from ..cache.semantic_cache import SemanticCache
    cache = SemanticCache()
    return cache.get_stats()


# ── Feature Flags (Runtime Toggle) ──

# In-memory feature flags (override env vars at runtime)
_feature_flags: dict[str, bool] = {}


@router.get("/features")
async def list_features(key: str = Query(...)):
    """List all feature flags and their current values."""
    _auth(key)
    flags = {
        "RATE_LIMIT_ENABLED": os.getenv("RATE_LIMIT_ENABLED", "true") == "true",
        "CIRCUIT_BREAKER_ENABLED": os.getenv("CIRCUIT_BREAKER_ENABLED", "true") == "true",
        "DEGRADE_ENABLED": os.getenv("DEGRADE_ENABLED", "true") == "true",
        "SMART_ROUTING_ENABLED": os.getenv("SMART_ROUTING_ENABLED", "true") == "true",
        "SEMANTIC_CACHE_ENABLED": os.getenv("SEMANTIC_CACHE_ENABLED", "true") == "true",
        "GUARD_ENABLED": os.getenv("GUARD_ENABLED", "true") == "true",
        "ACL_ENABLED": os.getenv("ACL_ENABLED", "true") == "true",
        "RERANKER_ENABLED": os.getenv("RERANKER_ENABLED", "true") == "true",
    }
    overrides = dict(_feature_flags)
    return {"env_flags": flags, "runtime_overrides": overrides}


@router.post("/features/toggle")
async def toggle_feature(
    flag: str = Query(...),
    enabled: bool = Query(...),
    key: str = Query(...),
):
    """Toggle a feature flag at runtime (no restart needed). Override cleared on restart."""
    _auth(key)
    valid_flags = [
        "RATE_LIMIT_ENABLED", "CIRCUIT_BREAKER_ENABLED", "DEGRADE_ENABLED",
        "SMART_ROUTING_ENABLED", "SEMANTIC_CACHE_ENABLED", "GUARD_ENABLED",
        "ACL_ENABLED", "RERANKER_ENABLED",
    ]
    flag_upper = flag.upper()
    if flag_upper not in valid_flags:
        raise HTTPException(400, f"Unknown flag: {flag}. Valid: {valid_flags}")

    _feature_flags[flag_upper] = enabled

    return {
        "status": "ok",
        "flag": flag_upper,
        "enabled": enabled,
        "note": "Runtime override. Will be lost on restart. Use .env for permanent changes.",
    }


# ── Query Log Search ──


@router.get("/logs/recent")
async def recent_query_logs(
    limit: int = Query(20, le=200),
    user_id: str | None = None,
    tenant_id: str | None = None,
    cache_hit: bool | None = None,
    guard_blocked: bool | None = None,
    min_latency_ms: float | None = None,
    key: str = Query(...),
):
    """
    Search recent query logs with filters.
    Production: query Elasticsearch/Loki. POC: query PostgreSQL.
    """
    _auth(key)
    # POC: return placeholder (production queries PostgreSQL query_log table)
    filters = []
    if user_id:
        filters.append(f"user_id={user_id}")
    if tenant_id:
        filters.append(f"tenant_id={tenant_id}")
    if cache_hit is not None:
        filters.append(f"cache_hit={cache_hit}")
    if guard_blocked is not None:
        filters.append(f"guard_blocked={guard_blocked}")
    if min_latency_ms is not None:
        filters.append(f"latency_ms>={min_latency_ms}")

    return {
        "message": "Query log search endpoint. Production: PostgreSQL/ES backed.",
        "filters_applied": filters,
        "limit": limit,
        "note": "Use admin API key + Jaeger for full trace. This endpoint provides quick filtering.",
    }


# ── Emergency Workaround Endpoints ──


@router.post("/emergency/bypass-reranker")
async def bypass_reranker(key: str = Query(...)):
    """Emergency: disable reranker to reduce latency."""
    _auth(key)
    _feature_flags["RERANKER_ENABLED"] = False
    return {"status": "ok", "reranker": "disabled", "note": "Responses will use raw retrieval scores."}


@router.post("/emergency/cache-only")
async def cache_only_mode(key: str = Query(...)):
    """Emergency: switch to cache-only mode (no LLM generation)."""
    _auth(key)
    resilience = get_resilience()
    resilience.degradation.force_level(DegradationLevel.MODERATE)
    return {"status": "ok", "mode": "cache_only", "llm_generation": "disabled"}


@router.post("/emergency/bypass-guard")
async def bypass_guard(key: str = Query(...)):
    """Emergency: disable output guard (if causing false positives)."""
    _auth(key)
    _feature_flags["GUARD_ENABLED"] = False
    return {"status": "ok", "guard": "disabled", "warning": "Output will NOT be validated for PII or toxicity!"}


@router.post("/emergency/force-model")
async def force_model(
    model: str = Query(..., description="deepseek-small|ollama-chat|deepseek-large"),
    key: str = Query(...),
):
    """Emergency: force all queries to use a specific model (bypass router)."""
    _auth(key)
    _feature_flags["SMART_ROUTING_ENABLED"] = False
    os.environ["ROUTING_MODEL_STANDARD"] = model  # Only this process
    return {"status": "ok", "forced_model": model, "smart_routing": "disabled"}
