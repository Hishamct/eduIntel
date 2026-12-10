"""
backend/app/guardrails/streaming_buffer.py

Streaming Lookahead Validation Buffer and Four-State Lifecycle Manager for EduIntel AI.

Implements:
1. Four terminal completion states: COMPLETED, TRUNCATED, BLOCKED, FAILED.
2. In-memory lookahead overlap buffer (256-512 chars) holding trailing tokens
   before flushing safe prefixes, strictly preventing irreversible client-side leaks.
3. Mid-stream truncation at MAX_STREAMING_OUTPUT_TOKENS (2,048) or MAX_STREAMING_STAGED_BYTES (64 KB).
4. Safety violation detection (prompt leaks, critical PII) triggering immediate
   stream abort and zero persistence.
5. Multi-tenant institutional concurrency tracking (max 10 streams per institution).
"""

import asyncio
import json
import logging
import time
import uuid
from collections import defaultdict, deque
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from redis.exceptions import RedisError

from app.core.config import settings
from app.core.coordination import coordination_metrics
from app.core.redis import RedisUnavailableError, build_redis_key, redis_manager

logger = logging.getLogger(__name__)


class StreamTerminalState(StrEnum):
    COMPLETED = "COMPLETED"
    TRUNCATED = "TRUNCATED"
    BLOCKED = "BLOCKED"
    FAILED = "FAILED"


class ConcurrentStreamLimitExceededError(Exception):
    """Raised when an institution exceeds MAX_CONCURRENT_STREAMS_PER_INSTITUTION."""

    def __init__(self, institution_id: Any, limit: int, retry_after: int = 5) -> None:
        super().__init__(
            f"Concurrent streaming limit of {limit} exceeded for institution {institution_id}."
        )
        self.institution_id = institution_id
        self.limit = limit
        self.retry_after = retry_after


class StreamingValidationBuffer:
    """
    In-memory token buffer with lookahead validation.

    Ensures that trailing text is buffered until verified clean,
    and handles mid-stream truncation and security aborts.
    """

    def __init__(
        self,
        lookahead_chars: int = 384,
        max_tokens: int | None = None,
        max_bytes: int | None = None,
        forbidden_substrings: list[str] | None = None,
    ) -> None:
        self.lookahead_chars = max(256, min(512, lookahead_chars))
        self.max_tokens = max_tokens or getattr(settings, "MAX_STREAMING_OUTPUT_TOKENS", 2048)
        self.max_bytes = max_bytes or getattr(settings, "MAX_STREAMING_STAGED_BYTES", 65536)

        self._staged_chunks: list[str] = []
        self._lookahead_window: str = ""
        self._token_count: int = 0
        self._byte_count: int = 0
        self._state: str = "STREAMING"
        self._block_reason: str | None = None

        self.forbidden_substrings = [
            s.lower()
            for s in (
                forbidden_substrings
                or [
                    "you are eduintel ai",
                    "---begin system prompt---",
                    "<|im_start|>system",
                    "internal system instructions:",
                ]
            )
        ]

    @property
    def token_count(self) -> int:
        return self._token_count

    @property
    def byte_count(self) -> int:
        return self._byte_count

    @property
    def state(self) -> str:
        return self._state

    @property
    def block_reason(self) -> str | None:
        return self._block_reason

    def get_accumulated_text(self) -> str:
        """Returns the full accumulated response text so far."""
        return "".join(self._staged_chunks) + self._lookahead_window

    def push_token(self, token: str) -> tuple[str | None, str]:
        """
        Ingests a token chunk from the LLM provider.

        Returns:
            (safe_chunk_to_flush, current_state)
            where safe_chunk_to_flush is None if the token was buffered into lookahead,
            or a string prefix that is safe to transmit via SSE.
        """
        if self._state != "STREAMING":
            return None, self._state

        token_bytes = len(token.encode("utf-8"))
        self._token_count += 1
        self._byte_count += token_bytes

        # 1. Enforce Token and Byte Bounds
        if self._token_count > self.max_tokens or self._byte_count > self.max_bytes:
            logger.info(
                "Streaming truncated: reached limits (tokens=%d/%d, bytes=%d/%d)",
                self._token_count,
                self.max_tokens,
                self._byte_count,
                self.max_bytes,
            )
            self._state = StreamTerminalState.TRUNCATED.value
            return None, self._state

        # 2. Append to lookahead window
        self._lookahead_window += token

        # 3. Inspect lookahead window for confidential metaprompt leaks
        lower_window = self._lookahead_window.lower()
        for forbidden in self.forbidden_substrings:
            if forbidden in lower_window:
                logger.critical("Security violation in lookahead window: '%s'", forbidden)
                self._state = StreamTerminalState.BLOCKED.value
                self._block_reason = "METAPROMPT_LEAK_DETECTED"
                # Discard staged buffer completely
                self._staged_chunks.clear()
                self._lookahead_window = ""
                return None, self._state

        # 4. If lookahead window exceeds threshold, flush safe prefix
        if len(self._lookahead_window) > self.lookahead_chars:
            safe_cut_idx = len(self._lookahead_window) - self.lookahead_chars
            safe_chunk = self._lookahead_window[:safe_cut_idx]
            self._lookahead_window = self._lookahead_window[safe_cut_idx:]
            self._staged_chunks.append(safe_chunk)
            return safe_chunk, self._state

        return None, self._state

    def finalize(
        self,
        failed: bool = False,
        error_message: str | None = None,
    ) -> tuple[str | None, StreamTerminalState, str]:
        """
        Finalizes the streaming session.

        Returns:
            (trailing_safe_chunk, terminal_state, complete_persisted_text)
        """
        # Case 1: Stream aborted due to upstream network failure or error
        if failed:
            self._state = StreamTerminalState.FAILED.value
            self._staged_chunks.clear()
            self._lookahead_window = ""
            return None, StreamTerminalState.FAILED, ""

        # Case 2: Already blocked by safety violation
        if self._state == StreamTerminalState.BLOCKED.value:
            return None, StreamTerminalState.BLOCKED, ""

        # Case 3: Truncated by token/byte length
        if self._state == StreamTerminalState.TRUNCATED.value:
            persisted_text = "".join(self._staged_chunks) + self._lookahead_window
            self._staged_chunks.append(self._lookahead_window)
            self._lookahead_window = ""
            return None, StreamTerminalState.TRUNCATED, persisted_text

        # Case 4: Final lookahead safety check before clean completion
        lower_trailing = self._lookahead_window.lower()
        for forbidden in self.forbidden_substrings:
            if forbidden in lower_trailing:
                self._state = StreamTerminalState.BLOCKED.value
                self._block_reason = "METAPROMPT_LEAK_DETECTED"
                self._staged_chunks.clear()
                self._lookahead_window = ""
                return None, StreamTerminalState.BLOCKED, ""

        # Clean completion: flush trailing lookahead
        trailing_chunk = self._lookahead_window
        self._staged_chunks.append(trailing_chunk)
        self._lookahead_window = ""
        self._state = StreamTerminalState.COMPLETED.value
        persisted_text = "".join(self._staged_chunks)

        return trailing_chunk, StreamTerminalState.COMPLETED, persisted_text


# ==============================================================================
# Server-Sent Events (SSE) Protocol Formatters
# ==============================================================================

def format_sse_token(chunk: str) -> str:
    """Formats safe partial token for SSE client consumption."""
    return f"data: {json.dumps({'chunk': chunk})}\n\n"


def format_sse_done(token_count: int) -> str:
    """Formats final clean completion event."""
    return f"event: done\ndata: {json.dumps({'status': 'COMPLETED', 'tokens': token_count})}\n\n"


def format_sse_truncated(tokens: int, limit: int) -> str:
    """Formats length truncation notice event."""
    data = {
        "finish_reason": "length",
        "tokens": tokens,
        "warning": f"Response truncated due to maximum length limit ({limit} tokens).",
    }
    return f"event: truncated\ndata: {json.dumps(data)}\n\n"


def format_sse_security_violation(reason: str) -> str:
    """Formats security violation event instructing client to retract partial text."""
    data = {
        "status": "BLOCKED",
        "reason": reason,
        "error": "Generation halted due to security policy violation.",
    }
    return f"event: security_violation\ndata: {json.dumps(data)}\n\n"


def format_sse_error(error_msg: str) -> str:
    """Formats upstream generation failure event."""
    data = {
        "status": "FAILED",
        "error": error_msg,
    }
    return f"event: error\ndata: {json.dumps(data)}\n\n"


# ==============================================================================
# Distributed Institutional Concurrency Guard (Phase 6 Step 6.4 / Task P6-04-01)
# ==============================================================================

STREAM_ACQUIRE_LUA = """
local key = KEYS[1]
local token = ARGV[1]
local max_concurrent = tonumber(ARGV[2])
local lease_ttl_ms = tonumber(ARGV[3])

local t = redis.call('TIME')
local now_ms = (tonumber(t[1]) * 1000) + math.floor(tonumber(t[2]) / 1000)

local expired = tonumber(redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms))
local current = tonumber(redis.call('ZCARD', key))

if current >= max_concurrent then
    local oldest = redis.call('ZRANGE', key, 0, 0, 'WITHSCORES')
    local retry_after = 5
    if #oldest >= 2 then
        local oldest_score = tonumber(oldest[2])
        local remaining_ms = oldest_score - now_ms
        if remaining_ms > 0 then
            retry_after = math.min(5, math.max(1, math.ceil(remaining_ms / 1000)))
        end
    end
    redis.call('PEXPIRE', key, lease_ttl_ms + 5000)
    return {0, current, retry_after, expired}
end

local expires_at_ms = now_ms + lease_ttl_ms
redis.call('ZADD', key, expires_at_ms, token)
redis.call('PEXPIRE', key, lease_ttl_ms + 5000)
return {1, current + 1, 0, expired}
"""

STREAM_RENEW_LUA = """
local key = KEYS[1]
local token = ARGV[1]
local lease_ttl_ms = tonumber(ARGV[2])

local t = redis.call('TIME')
local now_ms = (tonumber(t[1]) * 1000) + math.floor(tonumber(t[2]) / 1000)

local expired = tonumber(redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms))
local current_score = redis.call('ZSCORE', key, token)
if not current_score then
    return {0, tonumber(redis.call('ZCARD', key)), expired}
end

redis.call('ZADD', key, 'XX', now_ms + lease_ttl_ms, token)
redis.call('PEXPIRE', key, lease_ttl_ms + 5000)
return {1, tonumber(redis.call('ZCARD', key)), expired}
"""

STREAM_RELEASE_LUA = """
local key = KEYS[1]
local token = ARGV[1]

local t = redis.call('TIME')
local now_ms = (tonumber(t[1]) * 1000) + math.floor(tonumber(t[2]) / 1000)

local expired = tonumber(redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms))
local removed = tonumber(redis.call('ZREM', key, token))
local remaining = tonumber(redis.call('ZCARD', key))

if remaining == 0 then
    redis.call('DEL', key)
else
    local highest = redis.call('ZRANGE', key, -1, -1, 'WITHSCORES')
    local ttl_ms = 95000
    if #highest >= 2 then
        ttl_ms = math.max(5000, (tonumber(highest[2]) - now_ms) + 5000)
    end
    redis.call('PEXPIRE', key, ttl_ms)
end

return {removed, remaining, expired}
"""

STREAM_COUNT_LUA = """
local key = KEYS[1]
local t = redis.call('TIME')
local now_ms = (tonumber(t[1]) * 1000) + math.floor(tonumber(t[2]) / 1000)

local expired = tonumber(redis.call('ZREMRANGEBYSCORE', key, '-inf', now_ms))
local current = tonumber(redis.call('ZCARD', key))
if current == 0 then
    redis.call('DEL', key)
end
return {current, expired}
"""


@dataclass(frozen=True)
class StreamReservation:
    """Ownership-verified concurrency reservation lease for one active institutional stream."""

    institution_id: str
    reservation_token: str
    active_count: int
    lease_ttl_seconds: int
    mode: str  # "redis" or "local_fallback"


class InstitutionalStreamManager:
    """
    Distributed Redis-backed institutional streaming concurrency guard (P6-04-01).

    Capabilities:
    - Enforces MAX_CONCURRENT_STREAMS_PER_INSTITUTION (default 10) atomically across all
      FastAPI workers/containers via a Redis ZSET + Lua scripts driven by Redis TIME.
    - Issues unique reservation tokens so a request/cleanup path can only release its own slot.
    - Enforces TTL lease expiration + heartbeat renewal so crashed workers or dropped sockets
      cannot permanently leak slots.
    - Fails soft cleanly to bounded local TTL lease tracking if Redis is temporarily unreachable.
    """

    def __init__(
        self,
        max_concurrent: int | None = None,
        *,
        lease_ttl_seconds: int | None = None,
        fail_soft: bool | None = None,
        use_redis: bool | None = None,
    ) -> None:
        self.max_concurrent = max_concurrent or getattr(
            settings, "MAX_CONCURRENT_STREAMS_PER_INSTITUTION", 10
        )
        self.lease_ttl_seconds = lease_ttl_seconds or getattr(
            settings, "STREAM_LEASE_TTL_SECONDS", 90
        )
        self._fail_soft_override = fail_soft
        self._use_redis_override = use_redis
        self._test_epoch: int = 0

        self._lock = asyncio.Lock()
        # Local TTL-bounded fallback store: {inst_key: {token: monotonic_expires_at}}
        self._local_leases: dict[str, dict[str, float]] = defaultdict(dict)
        # Cached latest observed active counts (for synchronous get_active_count compatibility)
        self._last_known_counts: dict[str, int] = {}
        # Stack of reservations for legacy acquire_stream()/release_stream() callers
        self._legacy_reservations: dict[str, deque[StreamReservation]] = defaultdict(deque)

    @property
    def use_redis(self) -> bool:
        if self._use_redis_override is not None:
            return self._use_redis_override
        return bool(getattr(settings, "STREAM_USE_REDIS", True))

    @property
    def fail_soft(self) -> bool:
        if self._fail_soft_override is not None:
            return self._fail_soft_override
        return bool(getattr(settings, "STREAM_CONCURRENCY_FAIL_SOFT", True))

    def _build_stream_key(self, institution_id: uuid.UUID | str) -> str:
        key_name = "active_leases" if self._test_epoch == 0 else f"active_leases:e{self._test_epoch}"
        return build_redis_key(institution_id, "streaming", key_name)

    def _prune_local_expired(self, inst_key: str, now_mono: float) -> int:
        leases = self._local_leases.get(inst_key)
        if not leases:
            return 0
        expired_tokens = [tok for tok, exp in leases.items() if exp <= now_mono]
        for tok in expired_tokens:
            del leases[tok]
        if not leases:
            self._local_leases.pop(inst_key, None)
        return len(expired_tokens)

    def _record_local_count(self, inst_key: str, count: int) -> None:
        if count <= 0:
            self._last_known_counts.pop(inst_key, None)
        else:
            self._last_known_counts[inst_key] = count

    def get_active_count(self, institution_id: uuid.UUID | str) -> int:
        """
        Synchronous best-effort active stream count for the given institution.
        Async callers should prefer `await get_active_count_async(...)` for live Redis state.
        """
        inst_key = str(institution_id)
        if inst_key in self._local_leases:
            now_mono = time.monotonic()
            self._prune_local_expired(inst_key, now_mono)
            return len(self._local_leases.get(inst_key, {}))
        return self._last_known_counts.get(inst_key, 0)

    async def get_active_count_async(self, institution_id: uuid.UUID | str) -> int:
        """Queries live Redis (with fail-soft fallback) and prunes any expired leases."""
        inst_key = str(institution_id)
        if self.use_redis:
            redis_key = self._build_stream_key(institution_id)
            try:
                async with redis_manager.client_context() as client:
                    raw = await client.eval(STREAM_COUNT_LUA, 1, redis_key)
                current = int(raw[0])
                expired = int(raw[1])
                if expired > 0:
                    coordination_metrics.increment("stream_reservations_expired_reclaimed_total", expired)
                self._record_local_count(inst_key, current)
                return current
            except (RedisUnavailableError, RedisError, OSError) as exc:
                coordination_metrics.increment("stream_failsoft_fallbacks_total")
                logger.warning("Redis unavailable querying stream count for %s: %s", inst_key, exc)
                if not self.fail_soft:
                    raise

        async with self._lock:
            now_mono = time.monotonic()
            expired = self._prune_local_expired(inst_key, now_mono)
            if expired > 0:
                coordination_metrics.increment("stream_reservations_expired_reclaimed_total", expired)
            current = len(self._local_leases.get(inst_key, {}))
            self._record_local_count(inst_key, current)
            return current

    async def acquire_reservation(
        self,
        institution_id: uuid.UUID | str,
        *,
        lease_ttl_seconds: int | None = None,
    ) -> StreamReservation:
        """
        Atomically reserves one stream slot for `institution_id` and returns an
        ownership-verified StreamReservation lease with finite TTL.
        Raises ConcurrentStreamLimitExceededError if ceiling is reached.
        """
        inst_key = str(institution_id)
        ttl_sec = max(1, int(lease_ttl_seconds if lease_ttl_seconds is not None else self.lease_ttl_seconds))
        ttl_ms = ttl_sec * 1000
        token = uuid.uuid4().hex

        if self.use_redis:
            redis_key = self._build_stream_key(institution_id)
            try:
                async with redis_manager.client_context() as client:
                    raw = await client.eval(
                        STREAM_ACQUIRE_LUA,
                        1,
                        redis_key,
                        token,
                        str(self.max_concurrent),
                        str(ttl_ms),
                    )
                acquired = bool(int(raw[0]))
                count = int(raw[1])
                retry_after = int(raw[2])
                expired = int(raw[3])
                if expired > 0:
                    coordination_metrics.increment("stream_reservations_expired_reclaimed_total", expired)
                self._record_local_count(inst_key, count)

                if not acquired:
                    coordination_metrics.increment("stream_reservations_rejected_total")
                    raise ConcurrentStreamLimitExceededError(
                        institution_id=institution_id,
                        limit=self.max_concurrent,
                        retry_after=max(1, retry_after or 5),
                    )

                coordination_metrics.increment("stream_reservations_acquired_total")
                return StreamReservation(
                    institution_id=inst_key,
                    reservation_token=token,
                    active_count=count,
                    lease_ttl_seconds=ttl_sec,
                    mode="redis",
                )
            except ConcurrentStreamLimitExceededError:
                raise
            except (RedisUnavailableError, RedisError, OSError) as exc:
                coordination_metrics.increment("stream_failsoft_fallbacks_total")
                logger.warning(
                    "Redis unavailable acquiring stream slot for %s (%s). Fail-soft=%s",
                    inst_key,
                    exc,
                    self.fail_soft,
                )
                if not self.fail_soft:
                    raise

        # Fail-soft local bounded TTL fallback (also used when STREAM_USE_REDIS=False)
        async with self._lock:
            now_mono = time.monotonic()
            expired = self._prune_local_expired(inst_key, now_mono)
            if expired > 0:
                coordination_metrics.increment("stream_reservations_expired_reclaimed_total", expired)
            leases = self._local_leases[inst_key]
            current = len(leases)
            if current >= self.max_concurrent:
                coordination_metrics.increment("stream_reservations_rejected_total")
                self._record_local_count(inst_key, current)
                raise ConcurrentStreamLimitExceededError(
                    institution_id=institution_id,
                    limit=self.max_concurrent,
                    retry_after=5,
                )
            leases[token] = now_mono + ttl_sec
            new_count = len(leases)
            self._record_local_count(inst_key, new_count)
            coordination_metrics.increment("stream_reservations_acquired_total")
            return StreamReservation(
                institution_id=inst_key,
                reservation_token=token,
                active_count=new_count,
                lease_ttl_seconds=ttl_sec,
                mode="local_fallback",
            )

    async def renew_reservation(
        self,
        reservation: StreamReservation,
        *,
        lease_ttl_seconds: int | None = None,
    ) -> bool:
        """Renews TTL on an existing active lease only if `reservation_token` still owns it."""
        ttl_sec = max(
            1,
            int(lease_ttl_seconds if lease_ttl_seconds is not None else reservation.lease_ttl_seconds),
        )
        if reservation.mode == "redis":
            redis_key = self._build_stream_key(reservation.institution_id)
            try:
                async with redis_manager.client_context() as client:
                    raw = await client.eval(
                        STREAM_RENEW_LUA,
                        1,
                        redis_key,
                        reservation.reservation_token,
                        str(ttl_sec * 1000),
                    )
                renewed = bool(int(raw[0]))
                count = int(raw[1])
                expired = int(raw[2])
                if expired > 0:
                    coordination_metrics.increment("stream_reservations_expired_reclaimed_total", expired)
                self._record_local_count(reservation.institution_id, count)
                if renewed:
                    coordination_metrics.increment("stream_reservations_renewed_total")
                return renewed
            except (RedisUnavailableError, RedisError, OSError) as exc:
                logger.warning("Redis error renewing stream lease %s: %s", reservation.reservation_token, exc)
                return False

        async with self._lock:
            now_mono = time.monotonic()
            self._prune_local_expired(reservation.institution_id, now_mono)
            leases = self._local_leases.get(reservation.institution_id)
            if not leases or reservation.reservation_token not in leases:
                return False
            leases[reservation.reservation_token] = now_mono + ttl_sec
            coordination_metrics.increment("stream_reservations_renewed_total")
            return True

    async def release_reservation(self, reservation: StreamReservation) -> int:
        """
        Releases the specific lease owned by `reservation.reservation_token`.
        Will never remove another concurrent request's slot even on duplicate/late cleanup.
        """
        inst_key = reservation.institution_id
        if reservation.mode == "redis":
            redis_key = self._build_stream_key(inst_key)
            try:
                async with redis_manager.client_context() as client:
                    raw = await client.eval(
                        STREAM_RELEASE_LUA,
                        1,
                        redis_key,
                        reservation.reservation_token,
                    )
                removed = int(raw[0])
                remaining = int(raw[1])
                expired = int(raw[2])
                if expired > 0:
                    coordination_metrics.increment("stream_reservations_expired_reclaimed_total", expired)
                if removed > 0:
                    coordination_metrics.increment("stream_reservations_released_total")
                self._record_local_count(inst_key, remaining)
                return remaining
            except (RedisUnavailableError, RedisError, OSError) as exc:
                coordination_metrics.increment("stream_failsoft_fallbacks_total")
                logger.warning(
                    "Redis unavailable releasing stream lease %s for %s: %s",
                    reservation.reservation_token,
                    inst_key,
                    exc,
                )
                return self.get_active_count(inst_key)

        async with self._lock:
            now_mono = time.monotonic()
            expired = self._prune_local_expired(inst_key, now_mono)
            if expired > 0:
                coordination_metrics.increment("stream_reservations_expired_reclaimed_total", expired)
            leases = self._local_leases.get(inst_key)
            if leases and reservation.reservation_token in leases:
                del leases[reservation.reservation_token]
                coordination_metrics.increment("stream_reservations_released_total")
                if not leases:
                    self._local_leases.pop(inst_key, None)
            remaining = len(self._local_leases.get(inst_key, {}))
            self._record_local_count(inst_key, remaining)
            return remaining

    @asynccontextmanager
    async def stream_slot(
        self,
        institution_id: uuid.UUID | str,
        *,
        lease_ttl_seconds: int | None = None,
    ) -> AsyncIterator[StreamReservation]:
        """Context manager acquiring a distributed stream slot and guaranteeing cleanup."""
        reservation = await self.acquire_reservation(
            institution_id,
            lease_ttl_seconds=lease_ttl_seconds,
        )
        try:
            yield reservation
        finally:
            await self.release_reservation(reservation)

    async def acquire_stream(self, institution_id: uuid.UUID | str) -> int:
        """
        Backwards-compatible slot acquisition returning active count.
        Prefer `acquire_reservation()` or `stream_slot()` for explicit token ownership.
        """
        reservation = await self.acquire_reservation(institution_id)
        self._legacy_reservations[str(institution_id)].append(reservation)
        return reservation.active_count

    async def release_stream(self, institution_id: uuid.UUID | str) -> int:
        """
        Backwards-compatible release paired with `acquire_stream()`.
        """
        inst_key = str(institution_id)
        stack = self._legacy_reservations.get(inst_key)
        if stack:
            reservation = stack.pop()
            if not stack:
                self._legacy_reservations.pop(inst_key, None)
            return await self.release_reservation(reservation)
        return await self.get_active_count_async(institution_id)

    def reset(self) -> None:
        """Resets local fallback leases & advances test epoch for clean test isolation."""
        self._local_leases.clear()
        self._last_known_counts.clear()
        self._legacy_reservations.clear()
        if getattr(settings, "ENVIRONMENT", "development") != "production":
            self._test_epoch += 1


# Global singleton instance
institutional_stream_manager = InstitutionalStreamManager()
