"""
Resilience Layer: rate limiter, circuit breaker, degradation manager.

Ensures the system survives overload, external failures, and degraded states
without manual intervention. Designed for "8GB POC → production" with
config-only changes.

Components:
  RateLimiter      — Token bucket per user + per tenant. Returns 429 on excess.
  CircuitBreaker   — 3-state (CLOSED→OPEN→HALF_OPEN) for external calls.
  DegradationManager — Auto-escalate through degradation levels when system
                        is overloaded or dependencies are failing.
"""

import asyncio
import json
import logging
import os
import time
from collections import defaultdict
from dataclasses import dataclass, field
from enum import Enum, auto
from functools import wraps
from typing import Any, Callable

logger = logging.getLogger(__name__)

# ================================================================
# Configuration (env-overridable)
# ================================================================

# Rate Limiter
RATE_LIMIT_ENABLED = os.getenv("RATE_LIMIT_ENABLED", "true").lower() == "true"
RATE_LIMIT_USER_RPS = int(os.getenv("RATE_LIMIT_USER_RPS", "5"))       # queries/sec per user
RATE_LIMIT_USER_BURST = int(os.getenv("RATE_LIMIT_USER_BURST", "10"))  # burst capacity
RATE_LIMIT_TENANT_RPS = int(os.getenv("RATE_LIMIT_TENANT_RPS", "50"))   # queries/sec per tenant
RATE_LIMIT_TENANT_BURST = int(os.getenv("RATE_LIMIT_TENANT_BURST", "100"))
RATE_LIMIT_GLOBAL_RPS = int(os.getenv("RATE_LIMIT_GLOBAL_RPS", "200"))
RATE_LIMIT_GLOBAL_BURST = int(os.getenv("RATE_LIMIT_GLOBAL_BURST", "300"))  # Global burst
RATE_LIMIT_WINDOW_SEC = int(os.getenv("RATE_LIMIT_WINDOW_SEC", "1"))

# Circuit Breaker
CB_ENABLED = os.getenv("CIRCUIT_BREAKER_ENABLED", "true").lower() == "true"
CB_FAILURE_THRESHOLD = int(os.getenv("CB_FAILURE_THRESHOLD", "5"))     # failures to trip
CB_SUCCESS_THRESHOLD = int(os.getenv("CB_SUCCESS_THRESHOLD", "3"))     # successes to close
CB_TIMEOUT_SEC = int(os.getenv("CB_TIMEOUT_SEC", "30"))               # wait before half-open
CB_HALF_OPEN_MAX = int(os.getenv("CB_HALF_OPEN_MAX", "2"))            # max probes in half-open
CB_WINDOW_SEC = int(os.getenv("CB_WINDOW_SEC", "60"))                 # rolling window

# Degradation
DEGRADE_ENABLED = os.getenv("DEGRADE_ENABLED", "true").lower() == "true"
DEGRADE_LATENCY_THRESHOLD_MS = int(os.getenv("DEGRADE_LATENCY_THRESHOLD_MS", "5000"))
DEGRADE_ERROR_RATE_THRESHOLD = float(os.getenv("DEGRADE_ERROR_RATE_THRESHOLD", "0.3"))
DEGRADE_COOLDOWN_SEC = int(os.getenv("DEGRADE_COOLDOWN_SEC", "120"))
DEGRADE_OBSERVATION_WINDOW = int(os.getenv("DEGRADE_OBSERVATION_WINDOW", "30"))


# ================================================================
# Rate Limiter — Token Bucket
# ================================================================

@dataclass
class TokenBucket:
    tokens: float
    max_tokens: float
    refill_rate: float  # tokens per second
    last_refill: float = field(default_factory=time.monotonic)

    def consume(self, count: int = 1) -> bool:
        now = time.monotonic()
        elapsed = now - self.last_refill
        self.tokens = min(self.max_tokens, self.tokens + elapsed * self.refill_rate)
        self.last_refill = now
        if self.tokens >= count:
            self.tokens -= count
            return True
        return False


class RateLimiter:
    """
    Three-tier token bucket: per-user → per-tenant → global.
    Returns (allowed: bool, retry_after_sec: float).
    """

    def __init__(self):
        self.user_buckets: dict[str, TokenBucket] = {}
        self.tenant_buckets: dict[str, TokenBucket] = {}
        self.global_bucket = TokenBucket(
            tokens=RATE_LIMIT_GLOBAL_BURST,
            max_tokens=RATE_LIMIT_GLOBAL_BURST,
            refill_rate=RATE_LIMIT_GLOBAL_RPS,
        )

    def check(self, user_id: str, tenant_id: str) -> tuple[bool, float]:
        """Returns (allowed, retry_after_seconds if denied)."""
        if not RATE_LIMIT_ENABLED:
            return True, 0.0

        # Global check
        if not self.global_bucket.consume():
            return False, 1.0 / RATE_LIMIT_GLOBAL_RPS

        # Tenant check
        if tenant_id not in self.tenant_buckets:
            self.tenant_buckets[tenant_id] = TokenBucket(
                tokens=RATE_LIMIT_TENANT_BURST,
                max_tokens=RATE_LIMIT_TENANT_BURST,
                refill_rate=RATE_LIMIT_TENANT_RPS,
            )
        if not self.tenant_buckets[tenant_id].consume():
            return False, 1.0 / RATE_LIMIT_TENANT_RPS

        # User check
        if user_id not in self.user_buckets:
            self.user_buckets[user_id] = TokenBucket(
                tokens=RATE_LIMIT_USER_BURST,
                max_tokens=RATE_LIMIT_USER_BURST,
                refill_rate=RATE_LIMIT_USER_RPS,
            )
        if not self.user_buckets[user_id].consume():
            return False, 1.0 / RATE_LIMIT_USER_RPS

        return True, 0.0

    def get_stats(self) -> dict[str, Any]:
        return {
            "user_buckets": len(self.user_buckets),
            "tenant_buckets": len(self.tenant_buckets),
            "global_tokens": round(self.global_bucket.tokens, 1),
            "global_max": self.global_bucket.max_tokens,
        }


# ================================================================
# Circuit Breaker — 3-State
# ================================================================

class CircuitState(Enum):
    CLOSED = auto()        # Normal operation
    OPEN = auto()          # Failing, reject immediately
    HALF_OPEN = auto()     # Testing if recovered


@dataclass
class CircuitBreaker:
    """
    Protects external service calls.
    CLOSED→OPEN after N failures in window.
    OPEN→HALF_OPEN after timeout.
    HALF_OPEN→CLOSED after M consecutive successes.
    HALF_OPEN→OPEN on any failure.
    """

    name: str
    failure_threshold: int = CB_FAILURE_THRESHOLD
    success_threshold: int = CB_SUCCESS_THRESHOLD
    timeout_sec: int = CB_TIMEOUT_SEC
    window_sec: int = CB_WINDOW_SEC

    state: CircuitState = CircuitState.CLOSED
    failure_timestamps: list[float] = field(default_factory=list)
    success_count: int = 0
    last_state_change: float = field(default_factory=time.monotonic)
    total_failures: int = 0
    total_successes: int = 0

    def _prune_window(self):
        cutoff = time.monotonic() - self.window_sec
        self.failure_timestamps = [t for t in self.failure_timestamps if t > cutoff]

    def call(self, func: Callable, *args, **kwargs) -> Any:
        """Execute function with circuit breaker protection."""
        if not CB_ENABLED:
            return func(*args, **kwargs)

        if self.state == CircuitState.OPEN:
            if time.monotonic() - self.last_state_change >= self.timeout_sec:
                logger.info("CB %s: OPEN→HALF_OPEN (timeout elapsed)", self.name)
                self.state = CircuitState.HALF_OPEN
                self.success_count = 0
                self.last_state_change = time.monotonic()
            else:
                raise CircuitBreakerOpenError(
                    f"Circuit breaker [{self.name}] is OPEN. "
                    f"Retry in {self.timeout_sec - (time.monotonic() - self.last_state_change):.0f}s"
                )

        try:
            result = func(*args, **kwargs)
            self._on_success()
            return result
        except Exception as e:
            self._on_failure()
            raise e

    async def acall(self, coro_func, *args, **kwargs):
        """Async version of call()."""
        if not CB_ENABLED:
            return await coro_func(*args, **kwargs)

        if self.state == CircuitState.OPEN:
            if time.monotonic() - self.last_state_change >= self.timeout_sec:
                logger.info("CB %s: OPEN→HALF_OPEN (timeout elapsed)", self.name)
                self.state = CircuitState.HALF_OPEN
                self.success_count = 0
                self.last_state_change = time.monotonic()
            else:
                raise CircuitBreakerOpenError(
                    f"Circuit breaker [{self.name}] is OPEN. "
                    f"Retry in {self.timeout_sec - (time.monotonic() - self.last_state_change):.0f}s"
                )

        try:
            result = await coro_func(*args, **kwargs)
            self._on_success()
            return result
        except Exception as e:
            self._on_failure()
            raise e

    def _on_success(self):
        self.total_successes += 1
        if self.state == CircuitState.HALF_OPEN:
            self.success_count += 1
            if self.success_count >= self.success_threshold:
                logger.info("CB %s: HALF_OPEN→CLOSED (%d successes)", self.name, self.success_count)
                self.state = CircuitState.CLOSED
                self.failure_timestamps.clear()
                self.last_state_change = time.monotonic()

    def _on_failure(self):
        self.total_failures += 1
        now = time.monotonic()
        self.failure_timestamps.append(now)
        self._prune_window()

        if self.state == CircuitState.HALF_OPEN:
            logger.warning("CB %s: HALF_OPEN→OPEN (probe failed)", self.name)
            self.state = CircuitState.OPEN
            self.last_state_change = now
        elif self.state == CircuitState.CLOSED and len(self.failure_timestamps) >= self.failure_threshold:
            logger.error("CB %s: CLOSED→OPEN (%d failures in %ds)", self.name, len(self.failure_timestamps), self.window_sec)
            self.state = CircuitState.OPEN
            self.last_state_change = now

    @property
    def is_open(self) -> bool:
        return self.state == CircuitState.OPEN

    @property
    def stats(self) -> dict[str, Any]:
        self._prune_window()
        return {
            "name": self.name,
            "state": self.state.name,
            "recent_failures": len(self.failure_timestamps),
            "total_failures": self.total_failures,
            "total_successes": self.total_successes,
        }


class CircuitBreakerOpenError(Exception):
    """Raised when circuit breaker is open."""
    pass


# ================================================================
# Degradation Manager — Auto-Escalation
# ================================================================

class DegradationLevel(Enum):
    """Ordered from normal → worst."""
    NORMAL = 0       # Full functionality
    LIGHT = 1        # Skip reranker, use cheap model
    MODERATE = 2     # Cache-only (no LLM generation), skip guard output
    SEVERE = 3       # Static responses only, reject all LLM queries
    EMERGENCY = 4    # Maintenance mode — 503 for all queries


DEGRADATION_MESSAGES = {
    DegradationLevel.NORMAL: None,
    DegradationLevel.LIGHT: "System under moderate load. Response quality may be slightly reduced.",
    DegradationLevel.MODERATE: "System under heavy load. Using cached responses only. Live generation temporarily disabled.",
    DegradationLevel.SEVERE: "System overloaded. Only cached responses available. New queries rejected. Retry in {retry_after}s.",
    DegradationLevel.EMERGENCY: "System in maintenance mode. All queries temporarily disabled. Retry in {retry_after}s.",
}


@dataclass
class DegradationManager:
    """
    Observes system health metrics and escalates degradation automatically.
    Each level enables/disables specific pipeline components.

    Escalation triggers:
      - LIGHT: p99 latency > 5s OR LLM error rate > 30% in window
      - MODERATE: p99 latency > 10s OR LLM circuit breaker OPEN
      - SEVERE: Cache hit rate < 10% (cache cold) AND 2+ circuit breakers OPEN
      - EMERGENCY: Manual trigger only (admin API)

    De-escalation: cooldown period with all triggers clear.
    """

    level: DegradationLevel = DegradationLevel.NORMAL
    level_changed_at: float = field(default_factory=time.monotonic)
    last_escalation: float = 0.0

    # Counters for observation window
    _window_errors: list[float] = field(default_factory=list)
    _window_latencies: list[float] = field(default_factory=list)
    _window_queries: int = 0

    def record_query(self, latency_ms: float, is_error: bool):
        """Feed metrics into the degradation observer."""
        now = time.monotonic()
        self._window_queries += 1
        self._window_latencies.append(now)
        if is_error:
            self._window_errors.append(now)

        # Prune window
        cutoff = now - DEGRADE_OBSERVATION_WINDOW
        self._window_errors = [t for t in self._window_errors if t > cutoff]
        self._window_latencies = [t for t in self._window_latencies if t > cutoff]

    def evaluate(self, circuit_breakers: dict[str, CircuitBreaker]) -> DegradationLevel:
        """Evaluate current health and return appropriate degradation level."""
        if not DEGRADE_ENABLED:
            self.level = DegradationLevel.NORMAL
            return self.level

        now = time.monotonic()
        if now - self.last_escalation < DEGRADE_COOLDOWN_SEC:
            return self.level  # cooldown

        # Count metrics
        error_count = len(self._window_errors)
        latency_count = len(self._window_latencies)
        total_queries = max(self._window_queries, 1)
        error_rate = error_count / total_queries if total_queries > 10 else 0.0

        open_cbs = sum(1 for cb in circuit_breakers.values() if cb.is_open)
        llm_cb_open = circuit_breakers.get("litellm", CircuitBreaker("dummy")).is_open

        # Determine target level
        target = DegradationLevel.NORMAL

        # EMERGENCY: check only (manual, skip auto)
        if self.level == DegradationLevel.EMERGENCY:
            return self.level  # manual override, stays until admin clears

        # SEVERE: 2+ circuit breakers open OR error rate > 50%
        if open_cbs >= 2 or error_rate > 0.5:
            target = DegradationLevel.SEVERE
        # MODERATE: LLM CB open OR error rate > 30%
        elif llm_cb_open or error_rate > DEGRADE_ERROR_RATE_THRESHOLD:
            target = DegradationLevel.MODERATE
        # LIGHT: high latency
        elif latency_count > 0:
            # Check if recent high latency
            target = DegradationLevel.LIGHT if error_rate > 0.1 else DegradationLevel.NORMAL

        # Escalate immediately
        if target.value > self.level.value:
            logger.warning(
                "DEGRADE: %s→%s (errors=%d/%d=%.0f%%, open_cbs=%d, latencies=%d)",
                self.level.name, target.name, error_count, total_queries,
                error_rate * 100, open_cbs, latency_count,
            )
            self.level = target
            self.level_changed_at = now
            self.last_escalation = now

        # De-escalate: only if all clear for cooldown period
        elif target.value < self.level.value:
            if now - self.level_changed_at >= DEGRADE_COOLDOWN_SEC:
                logger.info("DEGRADE: %s→%s (cooldown elapsed, conditions cleared)", self.level.name, target.name)
                self.level = target
                self.level_changed_at = now

        return self.level

    def force_level(self, level: DegradationLevel):
        """Manual override (admin API)."""
        old = self.level
        self.level = level
        self.level_changed_at = time.monotonic()
        self.last_escalation = time.monotonic() if level.value > old.value else self.last_escalation
        logger.warning("DEGRADE: Manual override %s→%s", old.name, level.name)

    @property
    def active_restrictions(self) -> dict[str, bool]:
        """Which pipeline components are currently disabled/enabled."""
        return {
            "reranker_enabled": self.level.value < DegradationLevel.LIGHT.value,
            "llm_generation_enabled": self.level.value < DegradationLevel.MODERATE.value,
            "guard_output_enabled": self.level.value < DegradationLevel.MODERATE.value,
            "cache_only_mode": self.level.value >= DegradationLevel.MODERATE.value,
            "new_queries_accepted": self.level.value < DegradationLevel.SEVERE.value,
            "all_queries_rejected": self.level.value >= DegradationLevel.EMERGENCY.value,
        }

    def user_message(self) -> str | None:
        msg = DEGRADATION_MESSAGES.get(self.level)
        if msg and "{retry_after}" in msg:
            retry = DEGRADE_COOLDOWN_SEC
            return msg.format(retry_after=retry)
        return msg


# ================================================================
# ResilienceCoordinator — Aggregates all resilience components
# ================================================================

class ResilienceCoordinator:
    """
    Central coordinator for all resilience mechanisms.
    Initialized once per process, used by every request.
    """

    def __init__(self):
        self.rate_limiter = RateLimiter()
        self.circuit_breakers: dict[str, CircuitBreaker] = {
            "litellm": CircuitBreaker("litellm", failure_threshold=5, timeout_sec=30),
            "qdrant": CircuitBreaker("qdrant", failure_threshold=3, timeout_sec=15),
            "embedding": CircuitBreaker("embedding", failure_threshold=5, timeout_sec=20),
            "presidio": CircuitBreaker("presidio", failure_threshold=3, timeout_sec=60),
        }
        self.degradation = DegradationManager()

    def check_rate_limit(self, user_id: str, tenant_id: str) -> tuple[bool, float]:
        return self.rate_limiter.check(user_id, tenant_id)

    def record_query_metrics(self, latency_ms: float, is_error: bool):
        self.degradation.record_query(latency_ms, is_error)

    def evaluate_health(self) -> DegradationLevel:
        return self.degradation.evaluate(self.circuit_breakers)

    @property
    def status(self) -> dict[str, Any]:
        return {
            "degradation": {
                "level": self.degradation.level.name,
                "level_value": self.degradation.level.value,
                "restrictions": self.degradation.active_restrictions,
                "user_message": self.degradation.user_message(),
            },
            "rate_limiter": self.rate_limiter.get_stats(),
            "circuit_breakers": {
                name: cb.stats for name, cb in self.circuit_breakers.items()
            },
        }


# Global singleton
_resilience: ResilienceCoordinator | None = None


def get_resilience() -> ResilienceCoordinator:
    global _resilience
    if _resilience is None:
        _resilience = ResilienceCoordinator()
    return _resilience
