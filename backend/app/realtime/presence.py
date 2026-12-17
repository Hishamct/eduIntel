"""
backend/app/realtime/presence.py

Phase 9 Step 9.3: TTL-Bounded Redis ZSET Presence Roster & Cluster-Wide Tab Caps.

Design Invariants:
- Compatible with Redis `--maxmemory-policy noeviction`: every key gets `PEXPIRE`.
- Uses Redis server `TIME` inside single-shard Lua scripts (immune to multi-pod clock drift).
- Self-heals crashed worker entries deterministically via score expiration (`now_ms + ttl_ms`)
  and heartbeat renewal (`renew_connections`).
- Degrades fail-soft cleanly if Redis is unreachable.
"""

from __future__ import annotations

import logging
from collections.abc import Iterable
from typing import Any

from redis.exceptions import RedisError

from app.core.config import settings
from app.core.redis import RedisUnavailableError, build_redis_key, redis_manager

logger = logging.getLogger("app.realtime.presence")

PRESENCE_REGISTER_LUA = """
local user_key = KEYS[1]
local inst_key = KEYS[2]
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local ttl_ms = tonumber(ARGV[1])
local expire_at = now_ms + ttl_ms
local conn_member = ARGV[2]
local user_member = ARGV[3]
local max_per_user = tonumber(ARGV[4])
local key_ttl_ms = ttl_ms + 5000

redis.call('ZREMRANGEBYSCORE', user_key, '-inf', now_ms)
redis.call('ZREMRANGEBYSCORE', inst_key, '-inf', now_ms)

redis.call('ZADD', user_key, expire_at, conn_member)
redis.call('ZADD', inst_key, expire_at, user_member)

local evicted = {}
local count = redis.call('ZCARD', user_key)
if count > max_per_user then
    local excess = count - max_per_user
    local popped = redis.call('ZPOPMIN', user_key, excess)
    for i = 1, #popped, 2 do
        table.insert(evicted, popped[i])
    end
end

redis.call('PEXPIRE', user_key, key_ttl_ms)
redis.call('PEXPIRE', inst_key, key_ttl_ms)
return evicted
"""

PRESENCE_RENEW_LUA = """
local user_key = KEYS[1]
local inst_key = KEYS[2]
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local ttl_ms = tonumber(ARGV[1])
local expire_at = now_ms + ttl_ms
local conn_member = ARGV[2]
local user_member = ARGV[3]
local key_ttl_ms = ttl_ms + 5000

redis.call('ZREMRANGEBYSCORE', user_key, '-inf', now_ms)
redis.call('ZREMRANGEBYSCORE', inst_key, '-inf', now_ms)
redis.call('ZADD', user_key, expire_at, conn_member)
redis.call('ZADD', inst_key, expire_at, user_member)
redis.call('PEXPIRE', user_key, key_ttl_ms)
redis.call('PEXPIRE', inst_key, key_ttl_ms)
return 1
"""

PRESENCE_REMOVE_LUA = """
local user_key = KEYS[1]
local inst_key = KEYS[2]
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local conn_member = ARGV[1]
local user_member = ARGV[2]

redis.call('ZREM', user_key, conn_member)
redis.call('ZREMRANGEBYSCORE', user_key, '-inf', now_ms)
local remaining = redis.call('ZCARD', user_key)
if remaining == 0 then
    redis.call('DEL', user_key)
    redis.call('ZREM', inst_key, user_member)
end
return remaining
"""

PRESENCE_QUERY_INST_LUA = """
local inst_key = KEYS[1]
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
redis.call('ZREMRANGEBYSCORE', inst_key, '-inf', now_ms)
return redis.call('ZRANGE', inst_key, 0, -1)
"""

ROOM_JOIN_LUA = """
local conns_key = KEYS[1]
local meta_key = KEYS[2]
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local ttl_ms = tonumber(ARGV[1])
local expire_at = now_ms + ttl_ms
local conn_member = ARGV[2]
local meta_value = ARGV[3]
local key_ttl_ms = ttl_ms + 5000

local expired = redis.call('ZRANGEBYSCORE', conns_key, '-inf', now_ms)
for _, m in ipairs(expired) do
    redis.call('HDEL', meta_key, m)
end
redis.call('ZREMRANGEBYSCORE', conns_key, '-inf', now_ms)

redis.call('ZADD', conns_key, expire_at, conn_member)
redis.call('HSET', meta_key, conn_member, meta_value)
redis.call('PEXPIRE', conns_key, key_ttl_ms)
redis.call('PEXPIRE', meta_key, key_ttl_ms)

local active = redis.call('ZRANGE', conns_key, 0, -1)
local result = {}
for _, m in ipairs(active) do
    local val = redis.call('HGET', meta_key, m)
    if val then
        table.insert(result, val)
    end
end
return result
"""

ROOM_RENEW_LUA = """
local conns_key = KEYS[1]
local meta_key = KEYS[2]
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local ttl_ms = tonumber(ARGV[1])
local expire_at = now_ms + ttl_ms
local conn_member = ARGV[2]
local meta_value = ARGV[3]
local key_ttl_ms = ttl_ms + 5000

local expired = redis.call('ZRANGEBYSCORE', conns_key, '-inf', now_ms)
for _, m in ipairs(expired) do
    redis.call('HDEL', meta_key, m)
end
redis.call('ZREMRANGEBYSCORE', conns_key, '-inf', now_ms)

redis.call('ZADD', conns_key, expire_at, conn_member)
redis.call('HSET', meta_key, conn_member, meta_value)
redis.call('PEXPIRE', conns_key, key_ttl_ms)
redis.call('PEXPIRE', meta_key, key_ttl_ms)
return 1
"""

ROOM_LEAVE_LUA = """
local conns_key = KEYS[1]
local meta_key = KEYS[2]
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)
local ttl_ms = tonumber(ARGV[1])
local conn_member = ARGV[2]
local key_ttl_ms = ttl_ms + 5000

redis.call('ZREM', conns_key, conn_member)
redis.call('HDEL', meta_key, conn_member)

local expired = redis.call('ZRANGEBYSCORE', conns_key, '-inf', now_ms)
for _, m in ipairs(expired) do
    redis.call('HDEL', meta_key, m)
end
redis.call('ZREMRANGEBYSCORE', conns_key, '-inf', now_ms)

local active = redis.call('ZRANGE', conns_key, 0, -1)
if #active == 0 then
    redis.call('DEL', conns_key, meta_key)
    return {}
end

redis.call('PEXPIRE', conns_key, key_ttl_ms)
redis.call('PEXPIRE', meta_key, key_ttl_ms)

local result = {}
for _, m in ipairs(active) do
    local val = redis.call('HGET', meta_key, m)
    if val then
        table.insert(result, val)
    end
end
return result
"""

ROOM_QUERY_LUA = """
local conns_key = KEYS[1]
local meta_key = KEYS[2]
local t = redis.call('TIME')
local now_ms = tonumber(t[1]) * 1000 + math.floor(tonumber(t[2]) / 1000)

local expired = redis.call('ZRANGEBYSCORE', conns_key, '-inf', now_ms)
for _, m in ipairs(expired) do
    redis.call('HDEL', meta_key, m)
end
redis.call('ZREMRANGEBYSCORE', conns_key, '-inf', now_ms)

local active = redis.call('ZRANGE', conns_key, 0, -1)
local result = {}
for _, m in ipairs(active) do
    local val = redis.call('HGET', meta_key, m)
    if val then
        table.insert(result, val)
    end
end
return result
"""


def encode_presence_member(worker_id: str, connection_id: str) -> str:
    return f"{worker_id}:{connection_id}"


def decode_presence_member(raw_member: str | bytes) -> tuple[str, str] | None:
    text = raw_member.decode("utf-8", errors="ignore") if isinstance(raw_member, bytes) else str(raw_member)
    if ":" not in text:
        return None
    worker_id, conn_id = text.split(":", 1)
    if not worker_id or not conn_id:
        return None
    return worker_id, conn_id


_RENEW_PIPELINE_CHUNK_SIZE = 100


async def _execute_pipelined_eval_batch(
    client: Any,
    eval_calls: list[tuple[str, int, tuple[str, ...]]],
    *,
    chunk_size: int = _RENEW_PIPELINE_CHUNK_SIZE,
) -> int:
    """
    Executes bounded Redis Lua `eval` batches over a non-transactional pipeline so
    1,000+ heartbeat lease renewals complete in ~10–15 RTTs instead of 1,000+ serial RTTs.
    """
    if not eval_calls:
        return 0
    pipeline_factory = getattr(client, "pipeline", None)
    if not callable(pipeline_factory):
        for script, numkeys, args in eval_calls:
            await client.eval(script, numkeys, *args)
        return len(eval_calls)

    executed = 0
    for start in range(0, len(eval_calls), max(1, chunk_size)):
        chunk = eval_calls[start : start + max(1, chunk_size)]
        async with pipeline_factory(transaction=False) as pipe:
            for script, numkeys, args in chunk:
                pipe.eval(script, numkeys, *args)
            await pipe.execute()
        executed += len(chunk)
    return executed


class RedisPresenceTracker:
    """Cluster-wide ephemeral WebSocket presence and connection-count tracker."""

    def __init__(self, *, ttl_seconds: int | None = None, env: str | None = None) -> None:
        self._ttl_seconds_override = ttl_seconds
        self._env_override = env

    @property
    def ttl_ms(self) -> int:
        secs = (
            self._ttl_seconds_override
            if self._ttl_seconds_override is not None
            else int(getattr(settings, "WS_PRESENCE_TTL_SECONDS", 60))
        )
        return max(1000, secs * 1000)

    def user_key(self, institution_id: str, user_id: str) -> str:
        return build_redis_key(institution_id, "ws_presence", f"user:{user_id}", env=self._env_override)

    def institution_key(self, institution_id: str) -> str:
        return build_redis_key(institution_id, "ws_presence", "online_users", env=self._env_override)

    async def register_connection(
        self,
        *,
        institution_id: str | None,
        user_id: str | None,
        worker_id: str,
        connection_id: str,
        max_per_user: int,
    ) -> list[tuple[str, str]]:
        """
        Records connection in Redis ZSETs with finite TTL and returns any
        evicted `(worker_id, connection_id)` pairs exceeding `max_per_user`.
        Degrades fail-soft (empty eviction list) if Redis is unavailable.
        """
        if not institution_id or not user_id:
            return []

        member = encode_presence_member(worker_id, connection_id)
        try:
            async with redis_manager.client_context() as client:
                raw_evicted = await client.eval(
                    PRESENCE_REGISTER_LUA,
                    2,
                    self.user_key(institution_id, user_id),
                    self.institution_key(institution_id),
                    str(self.ttl_ms),
                    member,
                    str(user_id),
                    str(max_per_user),
                )
            evicted: list[tuple[str, str]] = []
            for item in raw_evicted or ():
                parsed = decode_presence_member(item)
                if parsed is not None:
                    evicted.append(parsed)
            return evicted
        except (RedisUnavailableError, RedisError, OSError) as exc:
            logger.debug("Fail-soft skipping Redis presence register: %s", exc)
            return []

    async def renew_connections(
        self,
        entries: Iterable[tuple[str, str, str, str]],
    ) -> int:
        """
        Renews `(institution_id, user_id, worker_id, connection_id)` leases
        during heartbeat sweeps via chunked Redis pipelines. Returns count renewed.
        """
        ttl_str = str(self.ttl_ms)
        eval_calls = [
            (
                PRESENCE_RENEW_LUA,
                2,
                (
                    self.user_key(inst_id, user_id),
                    self.institution_key(inst_id),
                    ttl_str,
                    encode_presence_member(worker_id, conn_id),
                    str(user_id),
                ),
            )
            for inst_id, user_id, worker_id, conn_id in entries
            if inst_id and user_id
        ]
        if not eval_calls:
            return 0
        try:
            async with redis_manager.client_context() as client:
                return await _execute_pipelined_eval_batch(client, eval_calls)
        except (RedisUnavailableError, RedisError, OSError) as exc:
            logger.debug("Fail-soft skipping Redis presence renew: %s", exc)
            return 0

    async def remove_connection(
        self,
        *,
        institution_id: str | None,
        user_id: str | None,
        worker_id: str,
        connection_id: str,
    ) -> None:
        if not institution_id or not user_id:
            return
        try:
            async with redis_manager.client_context() as client:
                await client.eval(
                    PRESENCE_REMOVE_LUA,
                    2,
                    self.user_key(institution_id, user_id),
                    self.institution_key(institution_id),
                    encode_presence_member(worker_id, connection_id),
                    str(user_id),
                )
        except (RedisUnavailableError, RedisError, OSError) as exc:
            logger.debug("Fail-soft skipping Redis presence remove: %s", exc)

    async def get_online_users(self, institution_id: str) -> list[str] | None:
        """
        Returns deduplicated online user IDs across all API workers for `institution_id`,
        or `None` when Redis is unavailable so callers can fail-soft to local state.
        """
        try:
            async with redis_manager.client_context() as client:
                raw_members = await client.eval(
                    PRESENCE_QUERY_INST_LUA,
                    1,
                    self.institution_key(institution_id),
                )
            return sorted(
                {
                    m.decode("utf-8", errors="ignore") if isinstance(m, bytes) else str(m)
                    for m in (raw_members or ())
                }
            )
        except (RedisUnavailableError, RedisError, OSError) as exc:
            logger.debug("Fail-soft Redis get_online_users fallback: %s", exc)
            return None


def _decode_room_members(raw_values: Iterable[str | bytes] | None) -> list[dict[str, str]]:
    """Deduplicates raw `{user_id}|{role}` entries deterministically across multi-tab sockets."""
    by_user: dict[str, str] = {}
    for raw in raw_values or ():
        text = raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else str(raw)
        if "|" not in text:
            continue
        uid, role = text.split("|", 1)
        uid_clean = uid.strip()
        if uid_clean:
            by_user[uid_clean] = role.strip() or "student"
    return [{"user_id": uid, "role": by_user[uid]} for uid in sorted(by_user)]


class RedisRoomRosterTracker:
    """Cluster-wide TTL-bounded classroom room roster backed by Redis ZSET + Hash."""

    def __init__(self, *, ttl_seconds: int | None = None, env: str | None = None) -> None:
        self._ttl_seconds_override = ttl_seconds
        self._env_override = env

    @property
    def ttl_ms(self) -> int:
        secs = (
            self._ttl_seconds_override
            if self._ttl_seconds_override is not None
            else int(getattr(settings, "WS_PRESENCE_TTL_SECONDS", 60))
        )
        return max(1000, secs * 1000)

    def conns_key(self, institution_id: str, room_id: str) -> str:
        return build_redis_key(institution_id, "ws_room", f"conns:{room_id}", env=self._env_override)

    def meta_key(self, institution_id: str, room_id: str) -> str:
        return build_redis_key(institution_id, "ws_room", f"meta:{room_id}", env=self._env_override)

    async def join_room(
        self,
        *,
        institution_id: str,
        room_id: str,
        worker_id: str,
        connection_id: str,
        user_id: str,
        role: str,
    ) -> list[dict[str, str]] | None:
        try:
            async with redis_manager.client_context() as client:
                raw_members = await client.eval(
                    ROOM_JOIN_LUA,
                    2,
                    self.conns_key(institution_id, room_id),
                    self.meta_key(institution_id, room_id),
                    str(self.ttl_ms),
                    encode_presence_member(worker_id, connection_id),
                    f"{user_id}|{role}",
                )
            return _decode_room_members(raw_members)
        except (RedisUnavailableError, RedisError, OSError) as exc:
            logger.debug("Fail-soft skipping Redis room join: %s", exc)
            return None

    async def renew_rooms(
        self,
        entries: Iterable[tuple[str, str, str, str, str, str]],
    ) -> int:
        ttl_str = str(self.ttl_ms)
        eval_calls = [
            (
                ROOM_RENEW_LUA,
                2,
                (
                    self.conns_key(inst_id, room_id),
                    self.meta_key(inst_id, room_id),
                    ttl_str,
                    encode_presence_member(worker_id, conn_id),
                    f"{user_id}|{role}",
                ),
            )
            for inst_id, room_id, worker_id, conn_id, user_id, role in entries
            if inst_id and room_id
        ]
        if not eval_calls:
            return 0
        try:
            async with redis_manager.client_context() as client:
                return await _execute_pipelined_eval_batch(client, eval_calls)
        except (RedisUnavailableError, RedisError, OSError) as exc:
            logger.debug("Fail-soft skipping Redis room renew: %s", exc)
            return 0

    async def leave_room(
        self,
        *,
        institution_id: str,
        room_id: str,
        worker_id: str,
        connection_id: str,
    ) -> list[dict[str, str]] | None:
        try:
            async with redis_manager.client_context() as client:
                raw_members = await client.eval(
                    ROOM_LEAVE_LUA,
                    2,
                    self.conns_key(institution_id, room_id),
                    self.meta_key(institution_id, room_id),
                    str(self.ttl_ms),
                    encode_presence_member(worker_id, connection_id),
                )
            return _decode_room_members(raw_members)
        except (RedisUnavailableError, RedisError, OSError) as exc:
            logger.debug("Fail-soft skipping Redis room leave: %s", exc)
            return None

    async def get_room_roster(
        self,
        institution_id: str,
        room_id: str,
    ) -> list[dict[str, str]] | None:
        try:
            async with redis_manager.client_context() as client:
                raw_members = await client.eval(
                    ROOM_QUERY_LUA,
                    2,
                    self.conns_key(institution_id, room_id),
                    self.meta_key(institution_id, room_id),
                )
            return _decode_room_members(raw_members)
        except (RedisUnavailableError, RedisError, OSError) as exc:
            logger.debug("Fail-soft skipping Redis room roster query: %s", exc)
            return None
