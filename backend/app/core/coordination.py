"""
backend/app/core/coordination.py

Shared Distributed Coordination Primitives & Telemetry Counters (Phase 6 Step 6.4).

Architectural Rules:
1. PostgreSQL remains the authoritative durable source of truth. Redis is strictly
   used for ephemeral, operational coordination (TTL-bounded leases, sliding windows).
2. Every Redis key written MUST carry an explicit finite TTL (compatible with
   Redis `--maxmemory-policy noeviction`) and use `build_redis_key` / `build_global_redis_key`.
3. Single-shard atomic Lua scripts only — no multi-master Redlock complexity unless
   an explicit distributed lock requirement across independent clusters is proven.
4. Telemetry counters are kept lightweight and label-free here, ready for direct
   export into Phase 7 Prometheus/Grafana without introducing competing stacks.
"""

from __future__ import annotations

import logging
import threading
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass

from redis.exceptions import RedisError

from app.core.redis import (
    RedisUnavailableError,
    build_global_redis_key,
    build_redis_key,
    redis_manager,
)

logger = logging.getLogger("app.core.coordination")


class CoordinationMetrics:
    """Thread-safe aggregate counter store for Redis-backed coordination events."""

    _INITIAL_KEYS: tuple[str, ...] = (
        "stream_reservations_acquired_total",
        "stream_reservations_renewed_total",
        "stream_reservations_rejected_total",
        "stream_reservations_released_total",
        "stream_reservations_expired_reclaimed_total",
        "stream_failsoft_fallbacks_total",
        "rate_limit_allowed_total",
        "rate_limit_blocked_total",
        "rate_limit_failsoft_fallbacks_total",
        "coordination_locks_acquired_total",
        "coordination_locks_released_total",
        "coordination_locks_contention_total",
    )

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._counts: dict[str, int] = dict.fromkeys(self._INITIAL_KEYS, 0)

    def increment(self, metric_name: str, amount: int = 1) -> int:
        if amount <= 0:
            return self.get(metric_name)
        with self._lock:
            self._counts[metric_name] = self._counts.get(metric_name, 0) + amount
            return self._counts[metric_name]

    def get(self, metric_name: str) -> int:
        with self._lock:
            return self._counts.get(metric_name, 0)

    def snapshot(self) -> dict[str, int]:
        with self._lock:
            return dict(self._counts)

    def reset(self) -> None:
        with self._lock:
            for key in self._counts:
                self._counts[key] = 0


coordination_metrics = CoordinationMetrics()


LOCK_RENEW_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('PEXPIRE', KEYS[1], tonumber(ARGV[2]))
end
return 0
"""

LOCK_RELEASE_LUA = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    return redis.call('DEL', KEYS[1])
end
return 0
"""


@dataclass(frozen=True)
class CoordinationLease:
    """Represents a single-instance fenced coordination lease stored in Redis."""

    key: str
    token: str
    ttl_ms: int
    mode: str  # "redis" or "failsoft"


class CoordinationLockError(Exception):
    """Raised when fail-closed coordination acquisition fails or Redis is unreachable."""


class DistributedCoordinationLock:
    """
    Lightweight, ownership-fenced single-instance Redis lease (SET NX PX + Lua release).
    Strictly bounded by finite TTL; avoids Redlock quorum complexity.
    """

    def __init__(
        self,
        name: str,
        *,
        domain: str = "coord",
        ttl_seconds: int = 30,
        institution_id: uuid.UUID | str | None = None,
        fail_soft: bool = True,
    ) -> None:
        if not name or not name.strip():
            raise ValueError("Lock name must be non-empty")
        if ttl_seconds < 1:
            raise ValueError("ttl_seconds must be >= 1")
        self.name = name.strip()
        self.domain = domain.strip()
        self.ttl_ms = int(ttl_seconds * 1000)
        self.institution_id = institution_id
        self.fail_soft = fail_soft

    def build_key(self) -> str:
        if self.institution_id is not None:
            return build_redis_key(self.institution_id, self.domain, self.name)
        return build_global_redis_key(self.domain, self.name)

    async def try_acquire(self) -> CoordinationLease | None:
        token = uuid.uuid4().hex
        redis_key = self.build_key()
        try:
            async with redis_manager.client_context() as client:
                acquired = await client.set(redis_key, token, nx=True, px=self.ttl_ms)
                if acquired:
                    coordination_metrics.increment("coordination_locks_acquired_total")
                    return CoordinationLease(key=redis_key, token=token, ttl_ms=self.ttl_ms, mode="redis")
                coordination_metrics.increment("coordination_locks_contention_total")
                return None
        except (RedisUnavailableError, RedisError, OSError) as exc:
            logger.warning("Redis unavailable while acquiring coordination lock '%s': %s", redis_key, exc)
            if self.fail_soft:
                return CoordinationLease(key=redis_key, token=token, ttl_ms=self.ttl_ms, mode="failsoft")
            raise CoordinationLockError(f"Coordination lock '{self.name}' failed while Redis is unavailable") from exc

    async def renew(self, lease: CoordinationLease, *, ttl_seconds: int | None = None) -> bool:
        if lease.mode != "redis":
            return True
        ttl_ms = int((ttl_seconds * 1000) if ttl_seconds is not None else lease.ttl_ms)
        try:
            async with redis_manager.client_context() as client:
                res = await client.eval(LOCK_RENEW_LUA, 1, lease.key, lease.token, str(ttl_ms))
                return bool(int(res or 0))
        except (RedisUnavailableError, RedisError, OSError) as exc:
            logger.warning("Redis error renewing coordination lock '%s': %s", lease.key, exc)
            return False

    async def release(self, lease: CoordinationLease) -> bool:
        if lease.mode != "redis":
            return True
        try:
            async with redis_manager.client_context() as client:
                res = await client.eval(LOCK_RELEASE_LUA, 1, lease.key, lease.token)
                if int(res or 0) > 0:
                    coordination_metrics.increment("coordination_locks_released_total")
                    return True
                return False
        except (RedisUnavailableError, RedisError, OSError) as exc:
            logger.warning("Redis error releasing coordination lock '%s': %s", lease.key, exc)
            return False

    @asynccontextmanager
    async def acquire_context(self) -> AsyncIterator[CoordinationLease | None]:
        lease = await self.try_acquire()
        try:
            yield lease
        finally:
            if lease is not None:
                await self.release(lease)
