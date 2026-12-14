"""
backend/app/realtime/pubsub.py

Phase 9 Step 9.3: Tenant-Isolated Redis Pub/Sub Fan-Out & Standalone Cross-Process Publisher.

Design Invariants:
- Dedicated non-timeout Redis subscriber connection (`socket_timeout=None`) isolated from
  `redis_manager`'s short-timeout command pool so long-lived `PSUBSCRIBE` listeners never
  time out or exhaust command pool connections.
- Bounded pattern subscription (`eduintel:{env}:*:ws:events`) avoids per-user SUBSCRIBE churn.
- Validates received channel tenant segment against payload `target_institution_id` fail-closed.
- Propagates W3C OpenTelemetry trace context + `correlation_id` across worker boundaries.
- Fail-soft if Redis is unreachable: local fast-path still runs and listener auto-recovers.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable
from typing import Any, Literal
from uuid import uuid4

import redis.asyncio as aioredis
from pydantic import BaseModel, ConfigDict, Field, ValidationError
from redis.exceptions import RedisError

from app.core.config import settings
from app.core.redis import (
    RedisUnavailableError,
    build_global_redis_key,
    build_redis_key,
    mask_redis_url,
    redis_manager,
)
from app.observability.metrics import (
    record_ws_pubsub_message,
    record_ws_pubsub_reconnect,
    set_ws_pubsub_connected,
)
from app.observability.otel import inject_trace_context
from app.realtime.schemas import WSEnvelope

logger = logging.getLogger("app.realtime.pubsub")

PubSubHandler = Callable[["PubSubDispatchMessage"], Awaitable[None]]


def build_tenant_ws_channel(institution_id: str, *, env: str | None = None) -> str:
    return build_redis_key(institution_id, "ws", "events", env=env)


def build_global_ws_channel(*, env: str | None = None) -> str:
    return build_global_redis_key("ws", "events", env=env)


def build_ws_subscription_pattern(*, env: str | None = None) -> str:
    environment = (env or getattr(settings, "ENVIRONMENT", "development")).strip().lower()
    return f"eduintel:{environment}:*:ws:events"


def _extract_channel_scope_id(channel: str, *, env: str | None = None) -> str | None:
    environment = (env or getattr(settings, "ENVIRONMENT", "development")).strip().lower()
    parts = channel.split(":")
    if len(parts) != 5 or parts[0] != "eduintel" or parts[1] != environment:
        return None
    if parts[3] != "ws" or parts[4] != "events":
        return None
    return parts[2].strip().lower() or None


class PubSubDispatchMessage(BaseModel):
    """Canonical cross-worker WebSocket dispatch frame transmitted over Redis Pub/Sub."""

    model_config = ConfigDict(extra="forbid")

    scope: Literal["user", "institution", "room", "broadcast", "control"]
    origin_worker_id: str
    target_institution_id: str | None = None
    target_user_id: str | None = None
    target_room: str | None = None
    target_connection_id: str | None = None
    control_action: Literal["revoke_user", "revoke_institution", "evict_connection"] | None = None
    close_code: int | None = None
    reason: str | None = None
    envelope: dict[str, Any] | None = None
    telemetry: dict[str, str] = Field(default_factory=dict)

    def to_json_text(self) -> str:
        return self.model_dump_json()


def verify_channel_message(channel: str, message: PubSubDispatchMessage) -> bool:
    """
    Fail-closed validation ensuring tenant-scoped channels cannot inject events
    targeting another institution and global channels cannot smuggle tenant scopes.
    """
    channel_scope_id = _extract_channel_scope_id(channel)
    if channel_scope_id is None:
        return False

    if channel_scope_id == "global":
        return message.scope in {"broadcast", "control"}

    if message.target_institution_id is None:
        return False
    return message.target_institution_id.strip().lower() == channel_scope_id


async def publish_dispatch_message(channel: str, message: PubSubDispatchMessage) -> bool:
    """
    Publishes a `PubSubDispatchMessage` using `redis_manager.client_context()`.
    Usable safely from both FastAPI API workers and standalone ARQ/outbox processes.
    Returns True when delivered to Redis, False when degraded/unavailable.
    """
    if not verify_channel_message(channel, message):
        record_ws_pubsub_message("error", message.scope)
        logger.warning(
            "Blocked mismatched Pub/Sub publish channel=%s scope=%s target_inst=%s",
            channel,
            message.scope,
            message.target_institution_id,
        )
        return False

    try:
        async with redis_manager.client_context() as client:
            await client.publish(channel, message.to_json_text())
        record_ws_pubsub_message("published", message.scope)
        return True
    except (RedisUnavailableError, RedisError, OSError) as exc:
        record_ws_pubsub_message("error", message.scope)
        logger.warning("Fail-soft Redis Pub/Sub publish error on channel=%s: %s", channel, exc)
        return False


async def publish_user_event(
    *,
    user_id: str,
    institution_id: str | None,
    envelope: WSEnvelope,
    origin_worker_id: str = "standalone-worker",
) -> bool:
    """Standalone helper (ARQ / Outbox safe) to push an envelope to a user across workers."""
    channel = (
        build_tenant_ws_channel(institution_id)
        if institution_id
        else build_global_ws_channel()
    )
    msg = PubSubDispatchMessage(
        scope="user" if institution_id else "broadcast",
        origin_worker_id=origin_worker_id,
        target_institution_id=institution_id,
        target_user_id=user_id,
        envelope=envelope.model_dump(mode="json"),
        telemetry=inject_trace_context(correlation_id=envelope.correlation_id),
    )
    return await publish_dispatch_message(channel, msg)


async def publish_institution_event(
    *,
    institution_id: str,
    envelope: WSEnvelope,
    origin_worker_id: str = "standalone-worker",
) -> bool:
    """Standalone helper (ARQ / Outbox safe) to push an envelope to a tenant across workers."""
    msg = PubSubDispatchMessage(
        scope="institution",
        origin_worker_id=origin_worker_id,
        target_institution_id=institution_id,
        envelope=envelope.model_dump(mode="json"),
        telemetry=inject_trace_context(correlation_id=envelope.correlation_id),
    )
    return await publish_dispatch_message(build_tenant_ws_channel(institution_id), msg)


async def publish_room_event(
    *,
    institution_id: str,
    room_id: str,
    envelope: WSEnvelope,
    origin_worker_id: str = "standalone-worker",
) -> bool:
    """Standalone helper to push an envelope to all sockets joined to a tenant-scoped room."""
    msg = PubSubDispatchMessage(
        scope="room",
        origin_worker_id=origin_worker_id,
        target_institution_id=institution_id,
        target_room=room_id,
        envelope=envelope.model_dump(mode="json"),
        telemetry=inject_trace_context(correlation_id=envelope.correlation_id),
    )
    return await publish_dispatch_message(build_tenant_ws_channel(institution_id), msg)


class RedisPubSubRelay:
    """
    Manages one API worker's Pub/Sub subscription lifecycle and echo-free publishing.
    """

    def __init__(self, *, worker_id: str | None = None) -> None:
        self.worker_id: str = worker_id or uuid4().hex
        self._handler: PubSubHandler | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopping: bool = False
        self._connected: bool = False
        self._ready_event: asyncio.Event | None = None
        self._sub_client: aioredis.Redis | None = None
        self._pubsub: Any = None

    @property
    def is_connected(self) -> bool:
        return self._connected

    def start(self, handler: PubSubHandler) -> None:
        self._handler = handler
        self._stopping = False
        self._ready_event = asyncio.Event()
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(
                self._subscriber_loop(),
                name=f"ws-pubsub-{self.worker_id[:8]}",
            )

    async def wait_until_connected(self, timeout: float = 2.0) -> bool:
        if self._connected:
            return True
        if self._ready_event is None:
            return False
        try:
            await asyncio.wait_for(self._ready_event.wait(), timeout=timeout)
            return self._connected
        except TimeoutError:
            return self._connected

    async def publish(self, channel: str, message: PubSubDispatchMessage) -> bool:
        return await publish_dispatch_message(channel, message)

    async def _close_subscriber_handles(self) -> None:
        self._connected = False
        set_ws_pubsub_connected(False)
        if self._pubsub is not None:
            with contextlib.suppress(Exception):
                await self._pubsub.punsubscribe()
            with contextlib.suppress(Exception):
                await self._pubsub.aclose()
            self._pubsub = None
        if self._sub_client is not None:
            with contextlib.suppress(Exception):
                if hasattr(self._sub_client, "aclose"):
                    await self._sub_client.aclose()
                else:
                    await self._sub_client.close()
            self._sub_client = None

    async def _handle_raw_pubsub_item(self, raw_item: dict[str, Any]) -> None:
        if raw_item.get("type") not in {"pmessage", "message"}:
            return
        raw_channel = raw_item.get("channel")
        channel = (
            raw_channel.decode("utf-8", errors="ignore")
            if isinstance(raw_channel, bytes)
            else str(raw_channel or "")
        )
        raw_data = raw_item.get("data")
        if isinstance(raw_data, bytes):
            raw_data = raw_data.decode("utf-8", errors="ignore")
        if not isinstance(raw_data, str) or not raw_data.strip():
            return

        try:
            msg = PubSubDispatchMessage.model_validate_json(raw_data)
        except (ValidationError, ValueError):
            record_ws_pubsub_message("error", "control")
            logger.warning("Dropped invalid WebSocket Pub/Sub payload on channel=%s", channel)
            return

        if not verify_channel_message(channel, msg):
            record_ws_pubsub_message("error", msg.scope)
            logger.warning(
                "Rejected mismatched tenant Pub/Sub message channel=%s scope=%s",
                channel,
                msg.scope,
            )
            return

        if msg.origin_worker_id == self.worker_id:
            record_ws_pubsub_message("dropped_echo", msg.scope)
            return

        record_ws_pubsub_message("received", msg.scope)
        if self._handler is not None:
            await self._handler(msg)

    async def _subscriber_loop(self) -> None:
        backoff = 0.25
        max_backoff = float(getattr(settings, "WS_PUBSUB_RECONNECT_MAX_SECONDS", 5.0))
        pattern = build_ws_subscription_pattern()

        try:
            while not self._stopping:
                redis_url = getattr(settings, "REDIS_URL", "redis://localhost:6379/0")
                connect_timeout = getattr(settings, "REDIS_CONNECT_TIMEOUT_SECONDS", 2.0)
                health_interval = getattr(settings, "REDIS_HEALTH_CHECK_INTERVAL_SECONDS", 30)

                try:
                    sub_client = aioredis.Redis.from_url(
                        redis_url,
                        socket_timeout=None,
                        socket_connect_timeout=connect_timeout,
                        health_check_interval=health_interval,
                        decode_responses=False,
                    )
                    self._sub_client = sub_client
                    pubsub = sub_client.pubsub()
                    self._pubsub = pubsub
                    await pubsub.psubscribe(pattern)

                    self._connected = True
                    set_ws_pubsub_connected(True)
                    backoff = 0.25
                    if self._ready_event is not None:
                        self._ready_event.set()
                    logger.info(
                        "WebSocket Pub/Sub subscriber active worker=%s pattern=%s",
                        self.worker_id[:8],
                        pattern,
                    )

                    while not self._stopping:
                        raw_item = await pubsub.get_message(
                            ignore_subscribe_messages=True,
                            timeout=0.5,
                        )
                        if raw_item is not None:
                            await self._handle_raw_pubsub_item(raw_item)
                except asyncio.CancelledError:
                    raise
                except (RedisError, OSError, TimeoutError) as exc:
                    if self._stopping:
                        break
                    record_ws_pubsub_reconnect()
                    logger.warning(
                        "WebSocket Pub/Sub disconnected (%s: %s). Reconnecting in %.2fs.",
                        mask_redis_url(redis_url),
                        type(exc).__name__,
                        backoff,
                    )
                except Exception as exc:
                    if self._stopping:
                        break
                    record_ws_pubsub_reconnect()
                    logger.exception("Unexpected error in WebSocket Pub/Sub subscriber: %s", exc)
                finally:
                    await self._close_subscriber_handles()

                if not self._stopping:
                    await asyncio.sleep(backoff)
                    backoff = min(max_backoff, backoff * 2.0)
        finally:
            await self._close_subscriber_handles()

    async def stop(self) -> None:
        self._stopping = True
        if self._task is not None:
            if not self._task.done():
                self._task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await self._task
            self._task = None
        await self._close_subscriber_handles()
