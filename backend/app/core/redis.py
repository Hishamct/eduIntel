"""
backend/app/core/redis.py

Centralized Asynchronous Redis Client Lifecycle, Connection Pooling, Health Probes,
and Operational Fail-Soft Coordination for EduIntel (Phase 6 Step 6.1).

Architectural Invariants:
1. PostgreSQL is the sole durable source of truth. Redis is strictly operational and ephemeral.
2. Centralized, bounded connection pooling using redis.asyncio (zero thread/loop fragmentation).
3. Fail-soft infrastructure: Redis unavailability on startup or during runtime must never
   unnecessarily crash unrelated application requests.
4. Auto-recovery without restart: When Redis becomes available after an outage or startup failure,
   the client manager recovers automatically on subsequent operations without restarting FastAPI.
5. Zero credential leakage: Passwords, auth tokens, hostnames, and raw connection strings are
   strictly sanitized and never exposed in logs or health probe responses.
6. Canonical namespacing:
   - Tenant: eduintel:{env}:{institution_id}:{domain}:{key}
   - Global: eduintel:{env}:global:{domain}:{key}
"""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import urlparse

import redis.asyncio as aioredis
from redis.asyncio.connection import ConnectionPool
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from app.core.config import settings

logger = logging.getLogger("app.core.redis")


def mask_redis_url(url: str | None) -> str:
    """
    Sanitizes a Redis connection URL by masking sensitive password credentials.
    Example: 'redis://:supersecret@localhost:6379/0' -> 'redis://:***@localhost:6379/0'
             'rediss://user:pass@host:6379/1' -> 'rediss://user:***@host:6379/1'
    """
    if not url:
        return "unconfigured"
    try:
        parsed = urlparse(url)
        if parsed.password:
            user = parsed.username or ""
            auth = f"{user}:***@" if user else ":***@"
            host = parsed.hostname or ""
            if parsed.port:
                host = f"{host}:{parsed.port}"
            masked_netloc = f"{auth}{host}"
            return parsed._replace(netloc=masked_netloc).geturl()
        return url
    except Exception:
        return "redis://***"


def build_redis_key(
    institution_id: uuid.UUID | str,
    domain: str,
    key: str,
    *,
    env: str | None = None,
) -> str:
    """
    Enforces the canonical Phase 06 multi-tenant Redis key namespacing convention:
    Pattern: eduintel:{environment}:{institution_id}:{domain}:{key}

    Ensures zero cross-tenant key collisions and strict environment isolation.
    Rejects 'global' as institution_id (use build_global_redis_key for global keys).
    """
    environment = (env or getattr(settings, "ENVIRONMENT", "development")).strip().lower()
    inst_str = str(institution_id).strip().lower()
    dom_str = domain.strip().lower()
    key_str = key.strip()

    if not inst_str or not dom_str or not key_str:
        raise ValueError("institution_id, domain, and key must all be non-empty strings")

    if inst_str == "global":
        raise ValueError(
            "Reserved institution_id 'global' is not permitted. Use build_global_redis_key() for platform-wide keys."
        )

    return f"eduintel:{environment}:{inst_str}:{dom_str}:{key_str}"


def build_global_redis_key(
    domain: str,
    key: str,
    *,
    env: str | None = None,
) -> str:
    """
    Enforces explicit platform-wide global Redis key namespacing:
    Pattern: eduintel:{environment}:global:{domain}:{key}

    Used strictly for cross-tenant, platform-wide operations (e.g. system maintenance locks).
    Never creates silently unscoped keys.
    """
    environment = (env or getattr(settings, "ENVIRONMENT", "development")).strip().lower()
    dom_str = domain.strip().lower()
    key_str = key.strip()

    if not dom_str or not key_str:
        raise ValueError("domain and key must all be non-empty strings")

    return f"eduintel:{environment}:global:{dom_str}:{key_str}"


class RedisUnavailableError(Exception):
    """Raised when an operation strictly requiring Redis is attempted while Redis is unreachable."""

    def __init__(self, message: str = "Redis operational service is unreachable.", detail: str | None = None) -> None:
        super().__init__(message)
        self.detail = detail


class RedisManager:
    """
    Manages the singleton asynchronous Redis client and connection pool lifecycle.
    Integrated directly into FastAPI lifespan startup and shutdown hooks.
    Supports seamless automatic recovery without application restart if Redis becomes available.
    """

    def __init__(self) -> None:
        self._pool: ConnectionPool | None = None
        self._client: aioredis.Redis | None = None
        self._is_reachable: bool = False
        self._last_error: str | None = None
        self._last_check_timestamp: float = 0.0
        self._init_lock = asyncio.Lock()
        self._bound_loop: asyncio.AbstractEventLoop | None = None
        self._lock_loop: asyncio.AbstractEventLoop | None = None
        self._closed_loop: asyncio.AbstractEventLoop | None = None
        self._is_closed: bool = False
        self._recovery_cooldown_seconds: float = 1.0

    def _ensure_loop_affinity(self) -> None:
        """
        Resets stale pool/client handles and asyncio.Lock if called from a different
        or closed asyncio event loop (e.g., function-scoped async test loops or worker forks).
        """
        try:
            running_loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        lock_loop = self._lock_loop or getattr(self._init_lock, "_loop", None)
        if (
            self._bound_loop is not None
            and (self._bound_loop is not running_loop or self._bound_loop.is_closed())
        ) or (
            lock_loop is not None
            and (lock_loop is not running_loop or lock_loop.is_closed())
        ):
            self._pool = None
            self._client = None
            self._is_reachable = False
            self._last_error = None
            self._last_check_timestamp = 0.0
            self._init_lock = asyncio.Lock()
            self._bound_loop = None
            self._lock_loop = running_loop
        elif self._lock_loop is None:
            self._lock_loop = running_loop
        if self._is_closed and self._closed_loop is not None and (
            self._closed_loop is not running_loop or self._closed_loop.is_closed()
        ):
            self._is_closed = False
            self._closed_loop = None

    @property
    def is_reachable(self) -> bool:
        """Returns True if the last connectivity check succeeded."""
        return self._is_reachable

    @property
    def last_error(self) -> str | None:
        return self._last_error

    @property
    def client(self) -> aioredis.Redis | None:
        """Direct access to the underlying redis.asyncio.Redis client."""
        return self._client

    async def initialize(self) -> None:
        """
        Initializes the shared asynchronous Redis connection pool and verifies
        liveness with an initial bounded ping.
        Implements fail-soft startup: logs a warning if Redis is down without crashing.
        """
        self._ensure_loop_affinity()
        async with self._init_lock:
            if self._client is not None and self._pool is not None and not self._is_closed:
                if self._is_reachable:
                    return
                await self._run_ping_probe(log_recovery=True)
                return

            redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")
            masked_url = mask_redis_url(redis_url)
            self._is_closed = False

            try:
                max_conns = getattr(settings, "REDIS_MAX_CONNECTIONS", 20)
                socket_timeout = getattr(settings, "REDIS_SOCKET_TIMEOUT_SECONDS", 2.0)
                connect_timeout = getattr(settings, "REDIS_CONNECT_TIMEOUT_SECONDS", 2.0)
                health_check = getattr(settings, "REDIS_HEALTH_CHECK_INTERVAL_SECONDS", 30)
                retry_timeout = getattr(settings, "REDIS_RETRY_ON_TIMEOUT", True)

                self._pool = ConnectionPool.from_url(
                    redis_url,
                    max_connections=max_conns,
                    socket_timeout=socket_timeout,
                    socket_connect_timeout=connect_timeout,
                    health_check_interval=health_check,
                    retry_on_timeout=retry_timeout,
                    decode_responses=False,
                )
                self._client = aioredis.Redis(connection_pool=self._pool)
                try:
                    self._bound_loop = asyncio.get_running_loop()
                except RuntimeError:
                    self._bound_loop = None

                await self._run_ping_probe(log_initial=True)
            except Exception as exc:
                self._is_reachable = False
                self._last_error = f"{type(exc).__name__}: {exc}"
                self._last_check_timestamp = time.monotonic()
                logger.warning(
                    "Unexpected error during Redis pool allocation (%s): %s",
                    masked_url,
                    exc,
                )

    async def _run_ping_probe(self, *, log_initial: bool = False, log_recovery: bool = False) -> bool:
        """Runs a bounded ping check against the active client."""
        if self._client is None:
            return False

        connect_timeout = getattr(settings, "REDIS_CONNECT_TIMEOUT_SECONDS", 2.0)
        redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")
        masked_url = mask_redis_url(redis_url)
        was_reachable = self._is_reachable

        start = time.monotonic()
        try:
            async with asyncio.timeout(connect_timeout):
                await self._client.ping()
            latency_ms = round((time.monotonic() - start) * 1000, 2)
            self._is_reachable = True
            self._last_error = None
            self._last_check_timestamp = time.monotonic()

            if log_initial or (not was_reachable and log_recovery):
                max_conns = getattr(settings, "REDIS_MAX_CONNECTIONS", 20)
                logger.info(
                    "Redis connection pool active and verified (%s, latency=%.2fms, max_conns=%d)",
                    masked_url,
                    latency_ms,
                    max_conns,
                )
            return True
        except (RedisConnectionError, RedisTimeoutError, TimeoutError, OSError) as exc:
            self._is_reachable = False
            self._last_error = f"{type(exc).__name__}: {exc}"
            self._last_check_timestamp = time.monotonic()
            if log_initial:
                logger.warning(
                    "Redis is currently unavailable at %s (%s). Application running in fail-soft degraded mode.",
                    masked_url,
                    type(exc).__name__,
                )
            elif was_reachable:
                logger.warning(
                    "Redis connection lost to %s (%s). Entering degraded mode.",
                    masked_url,
                    type(exc).__name__,
                )
            return False
        except Exception as exc:
            self._is_reachable = False
            self._last_error = f"Unexpected {type(exc).__name__}: {exc}"
            self._last_check_timestamp = time.monotonic()
            logger.error("Unexpected error during Redis ping probe: %s", exc)
            return False

    async def _probe_recovery(self) -> bool:
        """
        Attempts a bounded liveness probe to recover from degraded state.
        Throttled to avoid overwhelming logs or connection attempts during persistent outages.
        """
        self._ensure_loop_affinity()
        now = time.monotonic()
        if (now - self._last_check_timestamp) < self._recovery_cooldown_seconds:
            return False

        async with self._init_lock:
            if self._is_reachable:
                return True
            now = time.monotonic()
            if (now - self._last_check_timestamp) < self._recovery_cooldown_seconds:
                return False

            if self._client is None or self._pool is None:
                await self.initialize()
                return self._is_reachable

            return await self._run_ping_probe(log_recovery=True)

    def record_failure(self, exc: Exception | str) -> None:
        """Marks Redis as unreachable following a runtime command failure."""
        was_reachable = self._is_reachable
        self._is_reachable = False
        self._last_error = str(exc)
        self._last_check_timestamp = time.monotonic()
        if was_reachable:
            redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")
            logger.warning(
                "Redis operational failure recorded: %s (host: %s)",
                exc,
                mask_redis_url(redis_url),
            )

    async def close(self) -> None:
        """
        Gracefully closes active Redis connections and releases the connection pool.
        Invoked during FastAPI lifespan shutdown.
        Safe to call multiple times or if initialization never succeeded.
        """
        self._ensure_loop_affinity()
        async with self._init_lock:
            self._is_closed = True
            self._is_reachable = False
            self._bound_loop = None
            try:
                self._closed_loop = asyncio.get_running_loop()
            except RuntimeError:
                self._closed_loop = None
            if self._client is not None:
                try:
                    if hasattr(self._client, "aclose"):
                        await self._client.aclose()
                    else:
                        await self._client.close()
                except Exception as exc:
                    logger.warning("Error closing Redis client: %s", exc)
                self._client = None

            if self._pool is not None:
                try:
                    await self._pool.disconnect()
                except Exception as exc:
                    logger.warning("Error disconnecting Redis pool: %s", exc)
                self._pool = None

            logger.info("Redis connection pool shut down cleanly.")

    async def check_health(self) -> dict[str, Any]:
        """
        Bounded health inspection probe for /health/redis.
        Executes a bounded PING, computes round-trip latency, and extracts safe pool statistics.
        NEVER exposes credentials, connection URLs, hostnames, or ports.
        """
        self._ensure_loop_affinity()
        timeout_seconds = getattr(settings, "REDIS_SOCKET_TIMEOUT_SECONDS", 2.0)
        is_configured = bool(getattr(settings, "REDIS_URL", None))

        if self._client is None or self._is_closed:
            return {
                "status": "unhealthy",
                "reachable": False,
                "latency_ms": None,
                "configured": is_configured,
                "pool": None,
                "error": "Redis client is not initialized or has been closed.",
            }

        start = time.monotonic()
        try:
            async with asyncio.timeout(timeout_seconds):
                await self._client.ping()
            latency_ms = round((time.monotonic() - start) * 1000, 2)
            self._is_reachable = True
            self._last_error = None
            self._last_check_timestamp = time.monotonic()

            pool_info = None
            if self._pool is not None:
                pool_info = {
                    "max_connections": getattr(self._pool, "max_connections", 20),
                    "in_use": len(getattr(self._pool, "_in_use_connections", set())),
                    "available": len(getattr(self._pool, "_available_connections", [])),
                }

            return {
                "status": "healthy",
                "reachable": True,
                "latency_ms": latency_ms,
                "configured": True,
                "pool": pool_info,
                "error": None,
            }
        except (RedisConnectionError, RedisTimeoutError, TimeoutError, OSError) as exc:
            self._is_reachable = False
            self._last_error = f"{type(exc).__name__}"
            self._last_check_timestamp = time.monotonic()
            logger.warning("Redis health check probe failed: %s", type(exc).__name__)
            return {
                "status": "unhealthy",
                "reachable": False,
                "latency_ms": None,
                "configured": True,
                "pool": None,
                "error": f"Redis connectivity check failed: {type(exc).__name__}",
            }
        except Exception as exc:
            self._is_reachable = False
            self._last_error = f"Unexpected: {type(exc).__name__}"
            logger.error("Unexpected failure during Redis health probe: %s", exc, exc_info=True)
            return {
                "status": "unhealthy",
                "reachable": False,
                "latency_ms": None,
                "configured": True,
                "pool": None,
                "error": "Unexpected Redis health check failure",
            }

    async def get_client(self) -> aioredis.Redis:
        """
        Returns the active redis.asyncio.Redis client, initializing or probing recovery if necessary.
        Raises RedisUnavailableError if client cannot be established or is currently unreachable.
        """
        self._ensure_loop_affinity()
        if self._is_closed:
            raise RedisUnavailableError("Redis manager has been closed.")

        if self._client is None or self._pool is None:
            await self.initialize()

        if not self._is_reachable:
            await self._probe_recovery()

        if self._client is None or not self._is_reachable:
            raise RedisUnavailableError(
                "Redis client is unavailable.",
                detail=self._last_error or "Pool could not be allocated or liveness probe failed.",
            )
        return self._client

    @asynccontextmanager
    async def client_context(self) -> AsyncIterator[aioredis.Redis]:
        """
        Context manager that yields the active Redis client and automatically
        intercepts runtime socket/connection errors to transition the manager's
        reachability state without requiring manual record_failure() invocation.

        Usage:
            async with redis_manager.client_context() as client:
                await client.set("key", "value")
        """
        client = await self.get_client()
        try:
            yield client
        except (RedisConnectionError, RedisTimeoutError, TimeoutError, OSError) as exc:
            self.record_failure(exc)
            raise


# Global singleton instance
redis_manager = RedisManager()


async def get_redis() -> aioredis.Redis:
    """FastAPI dependency yielding the shared asynchronous Redis client."""
    return await redis_manager.get_client()
