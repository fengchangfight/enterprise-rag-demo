"""
Structured logging with correlation IDs.

Every log line includes: trace_id, span_id, request_id, user_id, tenant_id.
Correlation header (X-Correlation-Id) propagated across service boundaries.

Usage:
  from .log_utils import RequestContext, log

  ctx = RequestContext(request_id="abc", user_id="alice", tenant_id="eng")
  log.info("Query started", extra=ctx.dict())
  # → {"level":"INFO","msg":"Query started","request_id":"abc","user_id":"alice",...}

  # All logs in this context automatically get correlation fields
  with ctx:
      log.info("Retrieving chunks")  # automatically has correlation fields
"""

import json
import logging
import os
import time
import uuid
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any

# Context variable: holds current request's correlation context
_current_context: ContextVar["RequestContext | None"] = ContextVar(
    "request_context", default=None
)

LOG_FORMAT = os.getenv("LOG_FORMAT", "json")  # "json" or "text"
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")


@dataclass
class RequestContext:
    """Correlation context for a single request."""
    request_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    trace_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    span_id: str = ""
    user_id: str = "anonymous"
    tenant_id: str = "unknown"
    # POC: populated from the X-User-Groups header; production should source
    # group membership from Keycloak JWT claims.
    user_groups: list[str] = field(default_factory=list)
    pipeline_id: str = ""
    model: str = ""
    ip_address: str = ""
    user_agent: str = ""
    start_time: float = field(default_factory=time.monotonic)

    def dict(self) -> dict[str, Any]:
        return {
            "request_id": self.request_id,
            "trace_id": self.trace_id,
            "span_id": self.span_id,
            "user_id": self.user_id,
            "tenant_id": self.tenant_id,
            "pipeline_id": self.pipeline_id,
            "model": self.model,
        }

    @property
    def elapsed_ms(self) -> float:
        return (time.monotonic() - self.start_time) * 1000

    def __enter__(self):
        _current_context.set(self)
        return self

    def __exit__(self, *args):
        _current_context.set(None)


def get_context() -> RequestContext | None:
    """Get current request correlation context."""
    return _current_context.get()


def get_or_create_context() -> RequestContext:
    """Get current context or create a new one."""
    ctx = get_context()
    if ctx is None:
        ctx = RequestContext()
        _current_context.set(ctx)
    return ctx


class CorrelationFormatter(logging.Formatter):
    """JSON-structured formatter with automatic correlation field injection."""

    def format(self, record: logging.LogRecord) -> str:
        ctx = get_context()

        if LOG_FORMAT == "json":
            log_entry: dict[str, Any] = {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
                "module": record.module,
                "function": record.funcName,
                "line": record.lineno,
            }

            if ctx:
                log_entry.update(ctx.dict())
                log_entry["elapsed_ms"] = round(ctx.elapsed_ms, 2)

            if record.exc_info and record.exc_info[1]:
                log_entry["error"] = str(record.exc_info[1])
                log_entry["error_type"] = type(record.exc_info[1]).__name__

            # Include any extra fields passed via `extra={...}`
            for key in dir(record):
                if key not in {
                    "args", "asctime", "created", "exc_info", "exc_text",
                    "filename", "funcName", "levelname", "levelno", "lineno",
                    "module", "msecs", "message", "msg", "name", "pathname",
                    "process", "processName", "relativeCreated", "stack_info",
                    "thread", "threadName",
                } and not key.startswith("_"):
                    val = getattr(record, key, None)
                    if val is not None and key not in log_entry:
                        try:
                            json.dumps({key: val})
                            log_entry[key] = val
                        except (TypeError, ValueError):
                            log_entry[key] = str(val)

            return json.dumps(log_entry, default=str)
        else:
            # Text format with correlation prefix
            prefix = ""
            if ctx:
                prefix = f"[{ctx.request_id[:8]}] "
            return f"{self.formatTime(record)} {record.levelname} {prefix}{record.getMessage()}"


def setup_logging(level: str = LOG_LEVEL):
    """Configure root logger with correlation-aware formatting."""
    handler = logging.StreamHandler()
    handler.setFormatter(CorrelationFormatter())
    root = logging.getLogger()
    root.handlers.clear()
    root.addHandler(handler)
    root.setLevel(getattr(logging, level.upper(), logging.INFO))

    # Quiet noisy libraries
    for lib in ("httpx", "httpcore", "aiokafka", "qdrant_client", "urllib3", "asyncio"):
        logging.getLogger(lib).setLevel(logging.WARNING)

    logger = logging.getLogger(__name__)
    logger.info("Logging initialized: format=%s level=%s", LOG_FORMAT, level)


def log_query_summary(
    request_id: str,
    user_id: str,
    tenant_id: str,
    query: str,
    answer_snippet: str,
    latency_ms: float,
    cache_hit: bool,
    guard_blocked: bool,
    acl_denied: int,
    model: str,
    degradation_level: str,
    **extra,
):
    """Log a structured summary of a completed query for easy grepping."""
    log_data: dict[str, Any] = {
        "event": "query_completed",
        "request_id": request_id,
        "user_id": user_id,
        "tenant_id": tenant_id,
        "query": query[:200],
        "answer_snippet": answer_snippet[:200],
        "latency_ms": round(latency_ms, 2),
        "cache_hit": cache_hit,
        "guard_blocked": guard_blocked,
        "acl_denied_count": acl_denied,
        "model": model,
        "degradation_level": degradation_level,
        **extra,
    }
    logging.getLogger("query").info(json.dumps(log_data, default=str))
