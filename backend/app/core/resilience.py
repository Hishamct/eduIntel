"""
backend/app/core/resilience.py

Phase 6 Step 6.5: External Service Resilience, Error Taxonomy, Jittered Backoff,
and Three-State Circuit Breakers (CLOSED -> OPEN -> HALF_OPEN).

Design Invariants:
1. Never trips circuit breakers on client-side/permanent 4xx errors (400/401/403/422).
2. Distinguishes QUOTA_EXHAUSTED (429 -> instant failover) from TRANSIENT (502/503/504/
   timeouts/network drops -> jittered retry) and PERMANENT (terminal fail-fast).
3. Authoritative thread-safe local state (`threading.RLock`) so synchronous SDK calls
   inside `asyncio.to_thread` never stall on network loops, plus best-effort Redis state
   sync (`build_global_redis_key("circuit", ...)`) with finite TTL and fail-soft safety.
4. Equal-jitter exponential backoff via `random.SystemRandom()` prevents thundering herds
   without Bandit B311 weak-RNG findings.
"""

from __future__ import annotations

import json
import logging
import math
import random
import threading
import time
from collections.abc import Callable
from enum import StrEnum
from typing import Any

from redis.exceptions import RedisError

from app.core.config import settings
from app.core.redis import RedisUnavailableError, build_global_redis_key, redis_manager

logger = logging.getLogger("app.core.resilience")
_SYSTEM_RNG = random.SystemRandom()


# ==============================================================================
# Standardized External Error Taxonomy & Exceptions
# ==============================================================================


class ProviderErrorCategory(StrEnum):
    QUOTA_EXHAUSTED = "quota_exhausted"
    TRANSIENT = "transient"
    PERMANENT = "permanent"


class LLMProviderError(Exception):
    """Base exception for external LLM & embedding provider operations."""


class ProviderTransientError(LLMProviderError):
    """Transient error (502/503/504, timeout, network drop) eligible for retry/failover."""


class ProviderQuotaExhaustedError(LLMProviderError):
    """HTTP 429 or quota exhaustion; triggers immediate failover without retry sleep."""


class ProviderPermanentError(LLMProviderError):
    """Permanent/fatal client error (400/401/403/422); never retried and never trips breaker."""


class ToolDecisionError(LLMProviderError):
    """Malformed tool call, invalid JSON arguments, or schema generation failure (Tier 2)."""


class ToolExecutionError(LLMProviderError):
    """Execution error within an invoked tool (Tier 3; must NOT retry LLM provider)."""


class CircuitBreakerOpenError(ProviderTransientError):
    """
    Raised (< 1ms) when a provider's circuit breaker is OPEN or half-open probe slots
    are saturated. Subclasses ProviderTransientError so fallback registries immediately
    route to backup providers without sending remote requests.
    """

    def __init__(self, provider_name: str, retry_after_seconds: int = 30) -> None:
        self.provider_name = provider_name
        self.retry_after_seconds = max(1, int(retry_after_seconds))
        super().__init__(
            f"Circuit breaker OPEN for '{provider_name}'; short-circuiting call "
            f"(retry probe in ~{self.retry_after_seconds}s)."
        )


def _extract_http_status(exc: Exception) -> int | None:
    for attr in ("status_code", "http_status", "status", "code"):
        val = getattr(exc, attr, None)
        if isinstance(val, int) and 100 <= val <= 599:
            return val
        if isinstance(val, str) and val.isdigit():
            parsed = int(val)
            if 100 <= parsed <= 599:
                return parsed
    resp = getattr(exc, "response", None)
    if resp is not None:
        status_code = getattr(resp, "status_code", None)
        if isinstance(status_code, int) and 100 <= status_code <= 599:
            return status_code
    return None


def is_rate_limit_error(exc: Exception) -> bool:
    """Detects HTTP 429, RESOURCE_EXHAUSTED, or quota/rate-limit rejections."""
    if isinstance(exc, ProviderQuotaExhaustedError):
        return True
    status_code = _extract_http_status(exc)
    if status_code == 429:
        return True
    msg = str(exc).lower()
    return (
        "resource_exhausted" in msg
        or "429" in msg
        or "quota" in msg
        or "rate limit" in msg
        or "rate_limit" in msg
        or "tokens per minute" in msg
        or "requests per minute" in msg
    )


def is_permanent_error(exc: Exception) -> bool:
    """Detects non-retryable client/auth/policy rejections (400/401/403/404/422)."""
    if isinstance(exc, ProviderPermanentError):
        return True
    status_code = _extract_http_status(exc)
    if status_code in (400, 401, 403, 404, 422):
        return True
    msg = str(exc).lower()
    permanent_markers = (
        "400 bad request",
        "401 unauthorized",
        "403 forbidden",
        "invalid_argument",
        "invalidargument",
        "permission_denied",
        "api key not valid",
        "invalid api key",
        "authentication failed",
        "model_not_found",
        "context_length_exceeded",
    )
    return any(marker in msg for marker in permanent_markers)


def is_transient_error(exc: Exception) -> bool:
    """Detects transient server/network errors eligible for jittered retry & failover."""
    if isinstance(exc, (ProviderTransientError, TimeoutError, ConnectionError, OSError)):
        return True
    status_code = _extract_http_status(exc)
    if status_code in (408, 500, 502, 503, 504, 529):
        return True
    msg = str(exc).lower()
    transient_markers = (
        "500",
        "502",
        "503",
        "504",
        "408",
        "bad gateway",
        "gateway timeout",
        "service unavailable",
        "unavailable",
        "overloaded",
        "high demand",
        "connection reset",
        "connection aborted",
        "broken pipe",
        "timed out",
        "timeout",
        "deadline exceeded",
        "temporarily unavailable",
        "network",
    )
    return any(marker in msg for marker in transient_markers)


def classify_external_error(exc: Exception) -> ProviderErrorCategory:
    """Classifies an upstream exception into QUOTA_EXHAUSTED, TRANSIENT, or PERMANENT."""
    if is_rate_limit_error(exc):
        return ProviderErrorCategory.QUOTA_EXHAUSTED
    if is_permanent_error(exc):
        return ProviderErrorCategory.PERMANENT
    if is_transient_error(exc):
        return ProviderErrorCategory.TRANSIENT
    # Unknown SDK errors are NOT auto-classified as permanent so callers can inspect/fail safely,
    # unless explicitly permanent. Returning PERMANENT avoids blind retries on bug/value errors,
    # while SDK transport exceptions match is_transient_error above.
    return ProviderErrorCategory.PERMANENT


# ==============================================================================
# Equal-Jitter Exponential Backoff Helper
# ==============================================================================


def compute_backoff_delay(
    attempt_index: int,
    *,
    backoff_factor: float | None = None,
    max_delay_seconds: float | None = None,
    jitter_enabled: bool | None = None,
) -> float:
    """
    Computes exponential backoff delay capped at `max_delay_seconds`.
    When jitter is enabled, applies equal jitter `[0.5 * base, base]` using CSPRNG.
    """
    factor = float(
        backoff_factor if backoff_factor is not None else getattr(settings, "LLM_RETRY_BACKOFF_FACTOR", 1.5)
    )
    max_delay = float(
        max_delay_seconds if max_delay_seconds is not None else getattr(settings, "LLM_RETRY_MAX_DELAY_SECONDS", 8.0)
    )
    use_jitter = (
        jitter_enabled
        if jitter_enabled is not None
        else bool(getattr(settings, "LLM_RETRY_JITTER_ENABLED", True))
    )

    raw_delay = min(max_delay, max(0.05, factor**attempt_index))
    if not use_jitter:
        return raw_delay
    return round(raw_delay * (0.5 + 0.5 * _SYSTEM_RNG.random()), 4)


# ==============================================================================
# Three-State Circuit Breaker (CLOSED -> OPEN -> HALF_OPEN)
# ==============================================================================


class CircuitState(StrEnum):
    CLOSED = "closed"
    OPEN = "open"
    HALF_OPEN = "half_open"


class ExternalCircuitBreaker:
    """
    Thread-safe, configurable circuit breaker protecting external network dependencies.
    Supports both synchronous provider threads and asynchronous worker pipelines, with
    optional best-effort Redis state synchronization for cross-worker awareness.
    """

    def __init__(
        self,
        name: str,
        *,
        failure_threshold: int | None = None,
        recovery_timeout_seconds: int | None = None,
        half_open_max_calls: int | None = None,
        success_threshold: int | None = None,
        redis_sync: bool | None = None,
    ) -> None:
        self.name = name.strip().lower()
        self._failure_threshold_override = failure_threshold
        self._recovery_timeout_override = recovery_timeout_seconds
        self._half_open_max_calls_override = half_open_max_calls
        self._success_threshold_override = success_threshold
        self._redis_sync_override = redis_sync

        self._lock = threading.RLock()
        self._state: CircuitState = CircuitState.CLOSED
        self._failure_count: int = 0
        self._success_count: int = 0
        self._opened_until_epoch: float = 0.0
        self._half_open_in_flight: int = 0

        self._trips_total: int = 0
        self._short_circuits_total: int = 0
        self._half_open_probes_total: int = 0
        self._last_error_summary: str | None = None

    @property
    def enabled(self) -> bool:
        return bool(getattr(settings, "CIRCUIT_BREAKER_ENABLED", True))

    @property
    def failure_threshold(self) -> int:
        val = (
            self._failure_threshold_override
            if self._failure_threshold_override is not None
            else getattr(settings, "CIRCUIT_BREAKER_FAILURE_THRESHOLD", 5)
        )
        return max(1, int(val))

    @property
    def recovery_timeout_seconds(self) -> int:
        val = (
            self._recovery_timeout_override
            if self._recovery_timeout_override is not None
            else getattr(settings, "CIRCUIT_BREAKER_RECOVERY_TIMEOUT_SECONDS", 30)
        )
        return max(1, int(val))

    @property
    def half_open_max_calls(self) -> int:
        val = (
            self._half_open_max_calls_override
            if self._half_open_max_calls_override is not None
            else getattr(settings, "CIRCUIT_BREAKER_HALF_OPEN_MAX_CALLS", 2)
        )
        return max(1, int(val))

    @property
    def success_threshold(self) -> int:
        val = (
            self._success_threshold_override
            if self._success_threshold_override is not None
            else getattr(settings, "CIRCUIT_BREAKER_SUCCESS_THRESHOLD", 2)
        )
        return max(1, int(val))

    @property
    def redis_sync_enabled(self) -> bool:
        if self._redis_sync_override is not None:
            return self._redis_sync_override
        return bool(getattr(settings, "CIRCUIT_BREAKER_REDIS_SYNC", True))

    def _redis_key(self) -> str:
        return build_global_redis_key("circuit", f"{self.name}:state")

    @property
    def state(self) -> CircuitState:
        with self._lock:
            now = time.time()
            if self._state == CircuitState.OPEN and now >= self._opened_until_epoch:
                self._state = CircuitState.HALF_OPEN
                self._success_count = 0
                self._half_open_in_flight = 0
            return self._state

    def before_call(self) -> bool:
        """
        Checks breaker admission before invoking external service.
        Returns True if caller acquired a HALF_OPEN trial probe slot, else False.
        Raises CircuitBreakerOpenError if OPEN or half-open probes are saturated.
        """
        if not self.enabled:
            return False

        with self._lock:
            now = time.time()
            if self._state == CircuitState.OPEN:
                if now < self._opened_until_epoch:
                    self._short_circuits_total += 1
                    retry_after = max(1, math.ceil(self._opened_until_epoch - now))
                    raise CircuitBreakerOpenError(self.name, retry_after_seconds=retry_after)
                self._state = CircuitState.HALF_OPEN
                self._success_count = 0
                self._half_open_in_flight = 0
                logger.info("[CircuitBreaker:%s] Transitioned OPEN -> HALF_OPEN for probe.", self.name)

            if self._state == CircuitState.HALF_OPEN:
                if self._half_open_in_flight >= self.half_open_max_calls:
                    self._short_circuits_total += 1
                    raise CircuitBreakerOpenError(self.name, retry_after_seconds=2)
                self._half_open_in_flight += 1
                self._half_open_probes_total += 1
                return True

            return False

    def release_probe_slot(self, is_probe: bool) -> None:
        """Releases an in-flight half-open trial counter on unexpected exit."""
        if not is_probe:
            return
        with self._lock:
            if self._half_open_in_flight > 0:
                self._half_open_in_flight -= 1

    def record_success(self, is_probe: bool = False) -> None:
        """Records a healthy upstream response; closes HALF_OPEN circuit once threshold passes."""
        with self._lock:
            self.release_probe_slot(is_probe)
            if self._state == CircuitState.HALF_OPEN:
                self._success_count += 1
                if self._success_count >= self.success_threshold:
                    self._state = CircuitState.CLOSED
                    self._failure_count = 0
                    self._success_count = 0
                    self._opened_until_epoch = 0.0
                    self._last_error_summary = None
                    logger.info("[CircuitBreaker:%s] Probe threshold met; circuit CLOSED.", self.name)
            elif self._state == CircuitState.CLOSED:
                self._failure_count = 0

    def record_failure(
        self,
        category: ProviderErrorCategory,
        error: Exception | None = None,
        *,
        is_probe: bool = False,
    ) -> None:
        """
        Records a provider failure. Permanent 4xx errors NEVER trip the circuit.
        Transient & Quota Exhaustion errors increment failure counters and trip OPEN.
        """
        with self._lock:
            self.release_probe_slot(is_probe)
            if category == ProviderErrorCategory.PERMANENT or not self.enabled:
                return

            now = time.time()
            self._last_error_summary = f"{type(error).__name__}: {str(error)[:120]}" if error else category.value

            if self._state == CircuitState.HALF_OPEN:
                self._state = CircuitState.OPEN
                self._failure_count = self.failure_threshold
                self._success_count = 0
                self._opened_until_epoch = now + self.recovery_timeout_seconds
                self._trips_total += 1
                logger.warning(
                    "[CircuitBreaker:%s] HALF_OPEN probe failed (%s); re-tripped OPEN for %ds.",
                    self.name,
                    category.value,
                    self.recovery_timeout_seconds,
                )
                return

            if self._state == CircuitState.CLOSED:
                self._failure_count += 1
                if self._failure_count >= self.failure_threshold:
                    self._state = CircuitState.OPEN
                    self._opened_until_epoch = now + self.recovery_timeout_seconds
                    self._trips_total += 1
                    logger.warning(
                        "[CircuitBreaker:%s] Failure threshold reached (%d/%d); circuit OPEN for %ds (%s).",
                        self.name,
                        self._failure_count,
                        self.failure_threshold,
                        self.recovery_timeout_seconds,
                        self._last_error_summary,
                    )

    async def sync_from_redis(self) -> None:
        """Best-effort pull of cross-worker OPEN state from Redis (fails soft cleanly)."""
        if not self.enabled or not self.redis_sync_enabled:
            return
        try:
            async with redis_manager.client_context() as client:
                raw = await client.get(self._redis_key())
            if not raw:
                return
            data = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else str(raw))
            remote_state = data.get("state")
            remote_until = float(data.get("opened_until_epoch", 0.0))
            now = time.time()
            with self._lock:
                if remote_state == CircuitState.OPEN.value and remote_until > now:
                    if self._state != CircuitState.OPEN or remote_until > self._opened_until_epoch:
                        self._state = CircuitState.OPEN
                        self._opened_until_epoch = remote_until
                        self._failure_count = max(self._failure_count, int(data.get("failures", self.failure_threshold)))
                elif remote_state == CircuitState.CLOSED.value and self._state == CircuitState.OPEN and now >= self._opened_until_epoch:
                    self._state = CircuitState.CLOSED
                    self._failure_count = 0
        except (RedisUnavailableError, RedisError, OSError, ValueError, TypeError):
            pass

    async def push_to_redis(self) -> None:
        """Best-effort push of current circuit state with bounded TTL (fails soft cleanly)."""
        if not self.enabled or not self.redis_sync_enabled:
            return
        with self._lock:
            payload = {
                "state": self._state.value,
                "opened_until_epoch": self._opened_until_epoch,
                "failures": self._failure_count,
            }
            ttl_sec = max(self.recovery_timeout_seconds * 4, 120)
        try:
            async with redis_manager.client_context() as client:
                if payload["state"] == CircuitState.CLOSED.value and payload["failures"] == 0:
                    await client.delete(self._redis_key())
                else:
                    await client.set(self._redis_key(), json.dumps(payload), ex=ttl_sec)
        except (RedisUnavailableError, RedisError, OSError):
            pass

    async def before_call_async(self) -> bool:
        await self.sync_from_redis()
        return self.before_call()

    async def record_success_async(self, is_probe: bool = False) -> None:
        prev = self._state
        self.record_success(is_probe=is_probe)
        if prev != CircuitState.CLOSED or self._state == CircuitState.CLOSED:
            if prev != self._state:
                await self.push_to_redis()

    async def record_failure_async(
        self,
        category: ProviderErrorCategory,
        error: Exception | None = None,
        *,
        is_probe: bool = False,
    ) -> None:
        prev = self._state
        self.record_failure(category, error, is_probe=is_probe)
        if self._state == CircuitState.OPEN or prev != self._state:
            await self.push_to_redis()

    def execute_sync(
        self,
        fn: Callable[[], Any],
        *,
        max_retries: int = 0,
        backoff_factor: float | None = None,
        jitter_enabled: bool | None = None,
    ) -> Any:
        """
        Executes a synchronous external SDK call guarded by this circuit breaker and
        jittered transient retry backoff. Permanent errors & 429 quota exhaustion
        never sleep; 429 records failure & fails fast, while permanent 4xx never trips
        circuit health.
        """
        is_probe = self.before_call()
        probe_settled = False
        try:
            for attempt in range(max_retries + 1):
                try:
                    result = fn()
                    self.record_success(is_probe=is_probe)
                    probe_settled = True
                    return result
                except Exception as exc:
                    category = classify_external_error(exc)
                    if category == ProviderErrorCategory.QUOTA_EXHAUSTED:
                        self.record_failure(category, exc, is_probe=is_probe)
                        probe_settled = True
                        raise ProviderQuotaExhaustedError(
                            f"{self.name} quota exhausted: {exc}"
                        ) from exc
                    if category == ProviderErrorCategory.PERMANENT:
                        raise ProviderPermanentError(
                            f"{self.name} permanent error: {exc}"
                        ) from exc

                    # TRANSIENT
                    if attempt < max_retries:
                        delay = compute_backoff_delay(
                            attempt,
                            backoff_factor=backoff_factor,
                            jitter_enabled=jitter_enabled,
                        )
                        logger.warning(
                            "[%s] Transient error on attempt %d/%d. Retrying in %.2fs: %s",
                            self.name,
                            attempt + 1,
                            max_retries,
                            delay,
                            exc,
                        )
                        time.sleep(delay)
                        continue

                    self.record_failure(category, exc, is_probe=is_probe)
                    probe_settled = True
                    raise ProviderTransientError(
                        f"{self.name} transient error after {max_retries} retries: {exc}"
                    ) from exc
        finally:
            if not probe_settled:
                self.release_probe_slot(is_probe)

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            now = time.time()
            current = self.state
            remaining = max(0, math.ceil(self._opened_until_epoch - now)) if current == CircuitState.OPEN else 0
            return {
                "name": self.name,
                "state": current.value,
                "failure_count": self._failure_count,
                "trips_total": self._trips_total,
                "short_circuits_total": self._short_circuits_total,
                "half_open_probes_total": self._half_open_probes_total,
                "retry_after_seconds": remaining,
            }

    def reset(self) -> None:
        with self._lock:
            self._state = CircuitState.CLOSED
            self._failure_count = 0
            self._success_count = 0
            self._opened_until_epoch = 0.0
            self._half_open_in_flight = 0
            self._trips_total = 0
            self._short_circuits_total = 0
            self._half_open_probes_total = 0
            self._last_error_summary = None


_CIRCUIT_REGISTRY: dict[str, ExternalCircuitBreaker] = {
    "gemini_llm": ExternalCircuitBreaker("gemini_llm"),
    "groq_llm": ExternalCircuitBreaker("groq_llm"),
    "gemini_embeddings": ExternalCircuitBreaker("gemini_embeddings"),
    "smtp_delivery": ExternalCircuitBreaker("smtp_delivery"),
}


def get_circuit_breaker(name: str) -> ExternalCircuitBreaker:
    key = name.strip().lower()
    if key not in _CIRCUIT_REGISTRY:
        _CIRCUIT_REGISTRY[key] = ExternalCircuitBreaker(key)
    return _CIRCUIT_REGISTRY[key]


def get_all_circuit_snapshots() -> dict[str, dict[str, Any]]:
    return {name: breaker.snapshot() for name, breaker in _CIRCUIT_REGISTRY.items()}


def reset_all_circuit_breakers() -> None:
    for breaker in _CIRCUIT_REGISTRY.values():
        breaker.reset()


async def clear_circuit_redis_states() -> None:
    """Best-effort cleanup of synced circuit keys in Redis when a live client is active."""
    if not redis_manager.is_reachable or not _CIRCUIT_REGISTRY:
        return
    try:
        async with redis_manager.client_context() as client:
            await client.delete(*(breaker._redis_key() for breaker in _CIRCUIT_REGISTRY.values()))
    except (RedisUnavailableError, RedisError, OSError):
        pass
