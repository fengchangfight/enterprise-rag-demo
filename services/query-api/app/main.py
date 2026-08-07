"""
RAG Query API — Enterprise Edition.

Full resilience stack:
  - Rate limiter (3-tier token bucket)
  - Circuit breakers (QDrant, LiteLLM, Embedding, Presidio)
  - Degradation manager (auto-escalate)
  - Smart query router (cheap/standard/premium model selection)
  - Semantic cache (Qdrant-backed)
  - ACL enforcement (local acl_tags filtering)
  - Guardrails (input + output)
  - Structured logging with correlation IDs
  - Admin emergency endpoints

API:
  POST /api/v1/query        — sync RAG query
  POST /api/v1/query/stream — streaming SSE RAG query
  GET  /api/v1/admin/status — system health snapshot (key-protected)
  GET  /health              — basic health check
"""

import base64
import json
import logging
import os
import uuid

logger = logging.getLogger(__name__)
from contextlib import asynccontextmanager

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import StreamingResponse
from sse_starlette.sse import EventSourceResponse

from .api.admin_routes import router as admin_router
from .api.chat_routes import router as chat_router
from .api.routes import router
from .log_utils import RequestContext, setup_logging
from .models.schemas import HealthResponse

# --- Initialize structured logging ---
setup_logging()


def _decode_jwt_payload(token: str) -> dict | None:
    """Decode a JWT payload without verifying the signature (POC).

    The upstream gateway (Traefik) passes the Bearer token; signature
    verification is out of scope for this lightweight middleware. We only
    need the claims to populate ACL user groups.
    """
    try:
        parts = token.split(".")
        if len(parts) != 3:
            return None
        payload = parts[1]
        # Base64url decode, add padding if necessary
        padding = 4 - len(payload) % 4
        if padding != 4:
            payload += "=" * padding
        decoded = base64.urlsafe_b64decode(payload)
        return json.loads(decoded)
    except Exception:
        return None


def _expand_groups(groups: list[str] | None) -> list[str]:
    """Expand Keycloak group paths into individual path components.

    Example: ['/acmecorp/Engineering/Platform Engineering/admin']
    -> ['acmecorp', 'engineering', 'platform engineering', 'admin']
    """
    expanded: set[str] = set()
    for g in groups or []:
        for part in g.split("/"):
            part = part.strip()
            if part:
                expanded.add(part.lower())
    return list(expanded)

app = FastAPI(
    title="RAG Query API — Enterprise Edition",
    version="1.0.0",
    description="Enterprise RAG Query Orchestration Service with resilience, routing, and observability",
)

app.include_router(router)
app.include_router(admin_router)
app.include_router(chat_router)

# Configuration
QDRANT_URL = os.getenv("QDRANT_URL", "http://localhost:6334")
LITELLM_URL = os.getenv("LITELLM_URL", "http://localhost:4000")


@app.middleware("http")
async def correlation_middleware(request: Request, call_next):
    """Inject correlation context into every request.

    User groups are derived from the Keycloak JWT `groups` claim when an
    Authorization header is present; they can be overridden or supplemented
    via the X-User-Groups header (comma-separated) for testing.
    """
    token_groups: list[str] = []
    token_tenant: str | None = None
    token_user: str | None = None

    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        claims = _decode_jwt_payload(auth[7:].strip())
        if claims:
            token_groups = _expand_groups(claims.get("groups"))
            token_tenant = claims.get("tenant_id")
            token_user = claims.get("preferred_username")
            logger.debug("decoded jwt user=%s tenant=%s groups=%s", token_user, token_tenant, token_groups)
        else:
            logger.warning("failed to decode jwt payload")

    header_groups = [
        g.strip().lower()
        for g in request.headers.get("X-User-Groups", "").split(",")
        if g.strip()
    ]
    user_groups = list(set(token_groups) | set(header_groups))

    ctx = RequestContext(
        request_id=request.headers.get("X-Request-Id", str(uuid.uuid4())),
        trace_id=request.headers.get("X-Trace-Id", str(uuid.uuid4())),
        user_id=request.headers.get("X-User-Id") or token_user or "anonymous",
        tenant_id=request.headers.get("X-Tenant-Id") or token_tenant or "unknown",
        user_groups=user_groups,
        ip_address=request.client.host if request.client else "",
        user_agent=request.headers.get("User-Agent", ""),
    )
    with ctx:
        response = await call_next(request)
        response.headers["X-Request-Id"] = ctx.request_id
        response.headers["X-Trace-Id"] = ctx.trace_id
        response.headers["X-Elapsed-Ms"] = str(round(ctx.elapsed_ms, 2))
        return response


@app.on_event("startup")
async def startup():
    import logging
    from .api.chat_routes import _ensure_tables
    logger = logging.getLogger(__name__)
    logger.info("Query API starting — Qdrant=%s LiteLLM=%s", QDRANT_URL, LITELLM_URL)
    await _ensure_tables()
    logger.info(
        "Resilience: rate_limit=%s cb=%s degrade=%s routing=%s cache=%s guard=%s",
        os.getenv("RATE_LIMIT_ENABLED", "true"),
        os.getenv("CIRCUIT_BREAKER_ENABLED", "true"),
        os.getenv("DEGRADE_ENABLED", "true"),
        os.getenv("SMART_ROUTING_ENABLED", "true"),
        os.getenv("SEMANTIC_CACHE_ENABLED", "true"),
        os.getenv("GUARD_ENABLED", "true"),
    )


@app.on_event("shutdown")
async def shutdown():
    import logging
    from .api.routes import _pipeline
    logging.getLogger(__name__).info("Query API shutting down")
    if _pipeline is not None:
        await _pipeline.close()
