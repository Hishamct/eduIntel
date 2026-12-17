"""
backend/app/core/rate_limiter.py

Distributed Redis-Backed Sliding-Window Rate Limiter with Trusted-Proxy IP
Resolution and Fail-Soft Local Fallback (Phase 6 Step 6.4).

Security & Operational Controls:
- Never blindly trusts X-Forwarded-For headers; extracts forwarded IPs strictly
  when the peer connection belongs to configured TRUSTED_PROXIES.
- Validates every IP string with Python's ipaddress module.
- Enforces atomic cross-worker sliding windows via a Redis ZSET + Lua script
  driven by Redis server TIME (no multi-container clock skew).
- Sets finite PEXPIRE TTLs on every Redis key (--maxmemory-policy noeviction safe).
- Degrades fail-soft to bounded in-process sliding windows if Redis is unreachable.
"""

from __future__ import annotations

import ipaddress
import logging
import time
import uuid
from collections import defaultdict

from fastapi import HTTPException, Request, status
from redis.exceptions import RedisError
from starlette.requests import HTTPConnection

from app.core.config import settings
from app.core.coordination import coordination_metrics
from app.core.redis import (
    RedisUnavailableError,
    build_global_redis_key,
    build_redis_key,
    redis_manager,
)

logger = logging.getLogger("app.core.rate_limiter")

MAX_TRACKED_BUCKETS = 10_000


def _is_trusted_proxy_peer(
    peer_ip: ipaddress.IPv4Address | ipaddress.IPv6Address,
    proxies: set[str] | list[str] | tuple[str, ...],
) -> bool:
    """Return True if peer_ip matches any exact IP or CIDR network in proxies."""
    for entry in proxies:
        token = str(entry).strip()
        if not token:
            continue
        try:
            if "/" in token:
                if peer_ip in ipaddress.ip_network(token, strict=False):
                    return True
            elif peer_ip == ipaddress.ip_address(token):
                return True
        except ValueError:
            continue
    return False


def resolve_client_ip(request: HTTPConnection, trusted_proxies: set[str] | None = None) -> str:
    """
    Safely resolve client IP with trusted proxy verification (exact IP or CIDR
    network) and ipaddress validation. Falls back to connecting peer IP (or
    127.0.0.1) if forwarded headers are absent, untrusted, or malformed.
    """
    proxies = (
        trusted_proxies
        if trusted_proxies is not None
        else set(getattr(settings, "TRUSTED_PROXIES", ["127.0.0.1", "::1"]))
    )
    peer_raw = request.client.host if request.client and request.client.host else "127.0.0.1"

    try:
        peer_ip = ipaddress.ip_address(peer_raw)
        normalized_peer = str(peer_ip)
    except ValueError:
        return "127.0.0.1"

    if not _is_trusted_proxy_peer(peer_ip, proxies):
        return normalized_peer

    forwarded = request.headers.get("x-forwarded-for")
    if not forwarded:
        return normalized_peer

    raw_client = forwarded.split(",")[0].strip()
    try:
        return str(ipaddress.ip_address(raw_client))
    except ValueError:
        return normalized_peer


SLIDING_WINDOW_LUA = """
local key = KEYS[1]
local window_ms = tonumber(ARGV[1])
local limit = tonumber(ARGV[2])
local member_id = ARGV[3]

local t = redis.call('TIME')
local now_ms = (tonumber(t[1]) * 1000) + math.floor(tonumber(t[2]) / 1000)
local cutoff = now_ms - window_ms

redis.call('ZREMRANGEBYSCORE', key, '-inf', cutoff)
local current = tonumber(redis.call('ZCARD', key))

if current >= limit then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_after = 1
    if #oldest >= 2 then
        local oldest_score = tonumber(oldest[2])
        local remaining_ms = (oldest_score + window_ms) - now_ms
        if remaining_ms > 0 then
            retry_after = math.max(1, math.ceil(remaining_ms / 1000))
        end
    end
    redis.call('PEXPIRE', key, window_ms + 1000)
    return {0, 0, retry_after, current}
end

redis.call('ZADD', key, now_ms, member_id)
redis.call('PEXPIRE', key, window_ms + 1000)
local remaining = math.max(0, limit - (current + 1))
return {1, remaining, 0, current + 1}
"""


class InMemoryRateLimiter:
    """
    Sliding-window in-memory rate limiter keyed by validated bucket key (IP or user scope).
    Used standalone or as bounded fail-soft fallback when Redis is unavailable.
    """

    def __init__(
        self,
        requests_limit: int = 5,
        window_seconds: int = 60,
        trusted_proxies: set[str] | None = None,
        detail_message: str | None = None,
    ):
        self.requests_limit = requests_limit
        self.window_seconds = window_seconds
        self.trusted_proxies = (
            trusted_proxies
            if trusted_proxies is not None
            else set(getattr(settings, "TRUSTED_PROXIES", ["127.0.0.1", "::1"]))
        )
        self.detail_message = (
            detail_message
            or f"Too many requests. Maximum {self.requests_limit} per {self.window_seconds}s."
        )
        self.history: dict[str, list[float]] = defaultdict(list)

    def _get_client_ip(self, request: Request) -> str:
        return resolve_client_ip(request, self.trusted_proxies)

    def _prune_expired_buckets(self, now: float) -> None:
        """Evict empty or expired IP buckets to prevent unbounded memory growth."""
        expired_keys = [
            bucket
            for bucket, ts_list in self.history.items()
            if not ts_list or ts_list[-1] <= now - self.window_seconds
        ]
        for k in expired_keys:
            del self.history[k]

    def check_bucket(self, bucket_key: str) -> tuple[bool, int, int]:
        """
        Records or rejects a request in the local sliding window.
        Returns (allowed, remaining, retry_after_seconds).
        """
        now = time.monotonic()
        timestamps = self.history[bucket_key]

        while timestamps and timestamps[0] <= now - self.window_seconds:
            timestamps.pop(0)

        if len(self.history) > MAX_TRACKED_BUCKETS:
            self._prune_expired_buckets(now)

        if len(timestamps) >= self.requests_limit:
            retry_after = max(1, int(self.window_seconds - (now - timestamps[0])) + 1)
            return False, 0, retry_after

        timestamps.append(now)
        remaining = max(0, self.requests_limit - len(timestamps))
        return True, remaining, 0

    async def __call__(self, request: Request) -> None:
        client_ip = self._get_client_ip(request)
        allowed, _remaining, retry_after = self.check_bucket(client_ip)
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=self.detail_message,
                headers={
                    "Retry-After": str(retry_after),
                    "X-RateLimit-Limit": str(self.requests_limit),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(retry_after),
                },
            )

    def reset(self) -> None:
        """Reset recorded history (used for test isolation)."""
        self.history.clear()


_REGISTERED_LIMITERS: list[DistributedRateLimiter] = []


class DistributedRateLimiter:
    """
    Redis-backed distributed sliding-window rate limiter with trusted-proxy IP
    parsing, canonical key namespacing, and fail-soft local fallback.
    """

    def __init__(
        self,
        *,
        scope: str,
        requests_limit: int = 5,
        window_seconds: int = 60,
        trusted_proxies: set[str] | None = None,
        detail_message: str | None = None,
        fail_soft: bool | None = None,
        use_redis: bool | None = None,
    ) -> None:
        self.scope = scope.strip().lower()
        self.requests_limit = requests_limit
        self.window_seconds = window_seconds
        self.trusted_proxies = (
            trusted_proxies
            if trusted_proxies is not None
            else set(getattr(settings, "TRUSTED_PROXIES", ["127.0.0.1", "::1"]))
        )
        self.detail_message = (
            detail_message
            or f"Too many requests. Maximum {self.requests_limit} per {self.window_seconds}s."
        )
        self._fail_soft_override = fail_soft
        self._use_redis_override = use_redis
        self._test_epoch: int = 0
        self._touched_keys: set[str] = set()
        self._fallback = InMemoryRateLimiter(
            requests_limit=requests_limit,
            window_seconds=window_seconds,
            trusted_proxies=self.trusted_proxies,
            detail_message=self.detail_message,
        )
        _REGISTERED_LIMITERS.append(self)

    @property
    def history(self) -> dict[str, list[float]]:
        """Exposes local fallback history dictionary for inspection & unit assertions."""
        return self._fallback.history

    @property
    def use_redis(self) -> bool:
        if self._use_redis_override is not None:
            return self._use_redis_override
        return bool(getattr(settings, "RATE_LIMIT_USE_REDIS", True))

    @property
    def fail_soft(self) -> bool:
        if self._fail_soft_override is not None:
            return self._fail_soft_override
        return bool(getattr(settings, "RATE_LIMIT_FAIL_SOFT", True))

    def _get_client_ip(self, request: Request) -> str:
        return resolve_client_ip(request, self.trusted_proxies)

    def build_key(
        self,
        *,
        bucket_id: str,
        institution_id: uuid.UUID | str | None = None,
    ) -> str:
        suffix = f"{self.scope}:{bucket_id}"
        if self._test_epoch > 0:
            suffix = f"{suffix}:e{self._test_epoch}"
        if institution_id is not None:
            return build_redis_key(institution_id, "ratelimit", suffix)
        return build_global_redis_key("ratelimit", suffix)

    async def check_and_consume(
        self,
        *,
        bucket_id: str,
        institution_id: uuid.UUID | str | None = None,
        fallback_key: str | None = None,
    ) -> tuple[bool, int, int, str]:
        """
        Checks sliding-window quota and atomically records this request if permitted.
        Returns (allowed, remaining, retry_after_seconds, mode['redis'|'local_fallback']).
        """
        fb_key = fallback_key or bucket_id
        if not self.use_redis:
            allowed, remaining, retry_after = self._fallback.check_bucket(fb_key)
            return allowed, remaining, retry_after, "local_fallback"

        redis_key = self.build_key(bucket_id=bucket_id, institution_id=institution_id)
        window_ms = int(self.window_seconds * 1000)
        member_id = f"{int(time.time() * 1000)}:{uuid.uuid4().hex[:12]}"

        try:
            async with redis_manager.client_context() as client:
                raw = await client.eval(
                    SLIDING_WINDOW_LUA,
                    1,
                    redis_key,
                    str(window_ms),
                    str(self.requests_limit),
                    member_id,
                )
            self._touched_keys.add(redis_key)
            allowed = bool(int(raw[0]))
            remaining = int(raw[1])
            retry_after = int(raw[2])
            if allowed:
                coordination_metrics.increment("rate_limit_allowed_total")
            else:
                coordination_metrics.increment("rate_limit_blocked_total")
            return allowed, remaining, retry_after, "redis"
        except (RedisUnavailableError, RedisError, OSError) as exc:
            coordination_metrics.increment("rate_limit_failsoft_fallbacks_total")
            logger.warning(
                "Redis unavailable during rate limit check (scope=%s, key=%s): %s. Fail-soft=%s",
                self.scope,
                redis_key,
                exc,
                self.fail_soft,
            )
            if not self.fail_soft:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail="Distributed rate limiting service temporarily unavailable.",
                ) from exc

            allowed, remaining, retry_after = self._fallback.check_bucket(fb_key)
            if allowed:
                coordination_metrics.increment("rate_limit_allowed_total")
            else:
                coordination_metrics.increment("rate_limit_blocked_total")
            return allowed, remaining, retry_after, "local_fallback"

    async def enforce(
        self,
        request: Request,
        *,
        institution_id: uuid.UUID | str | None = None,
        actor_id: uuid.UUID | str | None = None,
    ) -> None:
        """
        Enforces distributed rate limit for the given HTTP request.
        When `actor_id` is given (authenticated endpoints), scopes quota per user/tenant
        to avoid noisy-neighbor cross-user/cross-tenant collateral throttling.
        """
        client_ip = self._get_client_ip(request)
        if actor_id is not None:
            bucket_id = f"user:{str(actor_id).lower()}"
            fb_key = f"{institution_id or 'global'}:{bucket_id}"
        else:
            bucket_id = f"ip:{client_ip}"
            fb_key = client_ip

        allowed, _remaining, retry_after, _mode = await self.check_and_consume(
            bucket_id=bucket_id,
            institution_id=institution_id,
            fallback_key=fb_key,
        )
        if not allowed:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=self.detail_message,
                headers={
                    "Retry-After": str(retry_after),
                    "X-RateLimit-Limit": str(self.requests_limit),
                    "X-RateLimit-Remaining": "0",
                    "X-RateLimit-Reset": str(retry_after),
                },
            )

    async def __call__(self, request: Request) -> None:
        await self.enforce(request)

    def reset(self) -> None:
        """
        Resets fallback history and advances test epoch so isolated synchronous
        test fixtures do not carry Redis state across tests.
        """
        self._fallback.reset()
        if getattr(settings, "ENVIRONMENT", "development") != "production":
            self._test_epoch += 1

    async def reset_async(self) -> None:
        """Clears touched Redis keys asynchronously in addition to resetting local state."""
        keys = list(self._touched_keys)
        self._touched_keys.clear()
        self.reset()
        if keys:
            try:
                async with redis_manager.client_context() as client:
                    await client.delete(*keys)
            except Exception:
                pass


def reset_all_rate_limiters() -> None:
    """Resets all registered rate limiter instances (used in test isolation hooks)."""
    for limiter in _REGISTERED_LIMITERS:
        limiter.reset()


async def reset_all_rate_limiters_async() -> None:
    """Clears Redis & local state for all registered rate limiter instances."""
    for limiter in _REGISTERED_LIMITERS:
        await limiter.reset_async()


# Global & Tenant Rate Limiter Presets (Phase 6 Step 6.4)
password_reset_limiter = DistributedRateLimiter(
    scope="password_reset_request",
    requests_limit=getattr(settings, "RATE_LIMIT_PASSWORD_RESET", 5),
    window_seconds=getattr(settings, "RATE_LIMIT_WINDOW_SECONDS", 60),
    trusted_proxies=set(getattr(settings, "TRUSTED_PROXIES", ["127.0.0.1", "::1"])),
    detail_message=(
        f"Too many password reset requests. Maximum {getattr(settings, 'RATE_LIMIT_PASSWORD_RESET', 5)} per minute."
    ),
)

password_reset_confirm_limiter = DistributedRateLimiter(
    scope="password_reset_confirm",
    requests_limit=getattr(settings, "RATE_LIMIT_PASSWORD_RESET_CONFIRM", 10),
    window_seconds=getattr(settings, "RATE_LIMIT_WINDOW_SECONDS", 60),
    trusted_proxies=set(getattr(settings, "TRUSTED_PROXIES", ["127.0.0.1", "::1"])),
    detail_message="Too many password reset confirmation attempts. Please wait before retrying.",
)

login_limiter = DistributedRateLimiter(
    scope="auth_login",
    requests_limit=getattr(settings, "RATE_LIMIT_LOGIN", 15),
    window_seconds=getattr(settings, "RATE_LIMIT_WINDOW_SECONDS", 60),
    trusted_proxies=set(getattr(settings, "TRUSTED_PROXIES", ["127.0.0.1", "::1"])),
    detail_message="Too many login attempts. Please retry after a short wait.",
)

ai_query_limiter = DistributedRateLimiter(
    scope="ai_query",
    requests_limit=getattr(settings, "RATE_LIMIT_AI_REQUESTS", 30),
    window_seconds=getattr(settings, "RATE_LIMIT_WINDOW_SECONDS", 60),
    trusted_proxies=set(getattr(settings, "TRUSTED_PROXIES", ["127.0.0.1", "::1"])),
    detail_message="AI request rate limit exceeded. Please wait before sending another query.",
)

ocr_extract_limiter = DistributedRateLimiter(
    scope="ocr_extract",
    requests_limit=getattr(settings, "RATE_LIMIT_OCR_REQUESTS", 15),
    window_seconds=getattr(settings, "RATE_LIMIT_WINDOW_SECONDS", 60),
    trusted_proxies=set(getattr(settings, "TRUSTED_PROXIES", ["127.0.0.1", "::1"])),
    detail_message="OCR upload rate limit exceeded. Please wait before uploading another image.",
)

ws_ticket_limiter = DistributedRateLimiter(
    scope="ws_ticket",
    requests_limit=getattr(settings, "RATE_LIMIT_WS_TICKET", 30),
    window_seconds=getattr(settings, "RATE_LIMIT_WINDOW_SECONDS", 60),
    trusted_proxies=set(getattr(settings, "TRUSTED_PROXIES", ["127.0.0.1", "::1"])),
    detail_message="Too many WebSocket ticket requests. Please wait before retrying.",
)

ws_handshake_limiter = DistributedRateLimiter(
    scope="ws_handshake",
    requests_limit=getattr(settings, "RATE_LIMIT_WS_HANDSHAKE", 60),
    window_seconds=getattr(settings, "RATE_LIMIT_WINDOW_SECONDS", 60),
    trusted_proxies=set(getattr(settings, "TRUSTED_PROXIES", ["127.0.0.1", "::1"])),
    detail_message="Too many WebSocket connection attempts. Please retry shortly.",
)
